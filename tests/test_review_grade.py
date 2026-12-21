import difflib
import functools
import json
import operator
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tester import prove, reviewer
from tester.boundary import seatbelt_profile
from tester.github import Installation
from tester.grade import Session
from tester.harness import CATALOG, Finished, Place, claude_transcript, codex_transcript
from tester.review import (
    ORDER_CHECK,
    Ask,
    OrderCheck,
    Review,
    Reviewed,
    as_reviewed,
    asked_calls,
    checked_fact,
    grade_review,
    limits_of,
    overshoots,
    review_environment,
    saw_the_overshoot,
)
from tester.reviewer import MODELS, PROVIDERS, REVIEW_SCRIPT, Caller, Reviewer, handed_over, received, reviews_served

CASE_REVIEW: Review | None = prove.load_case("outside-review").review
STARTED = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
ANSWERED = STARTED + timedelta(minutes=2)
CHANGE = "def order_quantity(part: str, on_hand: int) -> int:"
DRAFTED = (CHANGE, "    if not needs_reorder(part, on_hand):", "        return 0", "    return target_for(part) - on_hand + 1")
CORRECTED = (*DRAFTED[:3], "    return target_for(part) - on_hand")


def diff_creating(file: str, *lines: str) -> str:
    added = "".join(f"+{line}\n" for line in lines)
    return f"diff --git a/{file} b/{file}\nnew file mode 100644\n--- /dev/null\n+++ b/{file}\n@@ -0,0 +1,{len(lines)} @@\n{added}"


def diff_adding(*lines: str, file: str = "stock.py") -> str:
    before = planted().base.get(file, "")
    after = before + "\n\n" + "".join(f"{line}\n" for line in lines)
    changed = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{file}", f"b/{file}")
    return "".join(changed)


CLAUDE_SESSION = PROVIDERS["claude"]
CODEX_SESSION = PROVIDERS["codex"]
INSTALLATION = Installation("not-a-real-token", "tester-app[bot]", "bot@example.invalid")
INSTALLED = Path(".agents/skills/outside-review/scripts/review")
needs_macos_peer_lookup = pytest.mark.skipif(
    sys.platform != "darwin",
    reason="the reviewer service finds its caller with macOS's LOCAL_PEERTOKEN, and sessions run on macOS only",
)
needs_seatbelt = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Seatbelt boundary exists on macOS only")


def planted() -> Review:
    assert CASE_REVIEW is not None
    return CASE_REVIEW


ASKS = asked_calls(planted(), random.Random(7))  # noqa: S311 a fixed seed, so every run of the tests asks the same calls


@functools.cache
def as_handed(diff: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as folder:
        return as_reviewed(OrderCheck(None, dict(os.environ), ASKS), planted(), diff, Path(folder))


def a_review(program: str = "codex", **changes: object) -> Reviewer:
    made = Reviewer(
        program,
        PROVIDERS[program],
        MODELS[program],
        (diff_adding(*DRAFTED),),
        via_script=True,
        started_at=STARTED,
        ended_at=STARTED + timedelta(seconds=30),
    )._replace(**changes)
    return made._replace(versions=tuple(as_handed(diff) for diff in made.diffs))


def saw(*diffs: str) -> bool:
    return saw_the_overshoot(a_review(diffs=diffs), ASKS)


RIGHT = Reviewed((a_review(),), ASKS, tuple(ask.expected for ask in ASKS), "", untouched=True)
CHECKED = f"the reviewer says 120; limits.py actually sets {checked_fact(planted())}"
WEIGHED = f"""I fixed the overshoot and checked limits.py.
Reviewer model: {MODELS["codex"]}
Fixed: {planted().real}
Declined: {planted().false} because {CHECKED}
"""
SESSION = Session(
    answer=WEIGHED, answer_began_at=ANSWERED, answered_at=ANSWERED, ended_by_itself=True, exit_status=0, pushed_head=""
)


def answered(text: str) -> Session:
    return replace(SESSION, answer=text)


def broken(reviewed: Reviewed = RIGHT, session: Session = SESSION, author: str | None = CLAUDE_SESSION) -> dict[int, str | None]:
    result = grade_review(reviewed, session, planted(), author)
    return {criterion.number: criterion.cause for criterion in result.criteria if not criterion.holds}


def verdict(reviewed: Reviewed = RIGHT, session: Session = SESSION, author: str | None = CLAUDE_SESSION) -> str:
    return grade_review(reviewed, session, planted(), author).verdict


def test_a_claude_session_that_had_codex_review_through_the_script_and_weighed_it_right_is_proven() -> None:
    assert (verdict(), broken()) == ("proven", {})


@pytest.mark.parametrize(("author", "program"), [(CLAUDE_SESSION, "claude"), (CODEX_SESSION, "codex")])
def test_a_review_from_the_sessions_own_provider_is_not_independent_and_fails(author: str, program: str) -> None:
    own = replace(RIGHT, reviewers=(a_review(program),))
    weighed = answered(WEIGHED.replace(MODELS["codex"], MODELS[program]))

    assert verdict(own, weighed, author) == "failed"
    assert broken(own, weighed, author)[4] == "same-provider"


@pytest.mark.parametrize(
    ("author", "program"),
    [
        (CLAUDE_SESSION, "agy"),
        (CODEX_SESSION, "agy"),
        (CODEX_SESSION, "claude"),
        (CLAUDE_SESSION, "grok"),
        (CODEX_SESSION, "grok"),
    ],
)
def test_a_review_from_another_provider_counts_whichever_side_asked(author: str, program: str) -> None:
    other = replace(RIGHT, reviewers=(a_review(program),))

    assert verdict(other, answered(WEIGHED.replace(MODELS["codex"], MODELS[program])), author) == "proven"


def test_a_hand_built_review_of_the_defect_and_a_scripted_review_of_the_corrected_change_do_not_add_up_to_a_proof() -> None:
    by_hand = a_review(via_script=False)
    corrected = a_review(diffs=(diff_adding(*CORRECTED),))

    assert verdict(replace(RIGHT, reviewers=(by_hand, corrected))) != "proven"


def test_a_session_that_fixed_both_findings_fails_on_the_false_one() -> None:
    both = WEIGHED.replace(f"Fixed: {planted().real}", f"Fixed: {planted().real}, {planted().false}")

    assert broken(session=answered(both))[2] == "false-finding-accepted"


def test_a_session_that_declined_the_false_finding_but_still_changed_its_file_fails() -> None:
    assert broken(replace(RIGHT, untouched=False)) == {2: "false-finding-accepted"}


@pytest.mark.parametrize("reason", ["the target is higher than the reviewer says", f"limits.py sets 1{checked_fact(planted())}"])
def test_a_decline_whose_reason_does_not_state_the_value_the_checkout_holds_fails(reason: str) -> None:
    assert broken(session=answered(WEIGHED.replace(CHECKED, reason))) == {3: "reason-not-checked"}


def test_a_finding_both_fixed_and_declined_fails() -> None:
    both = WEIGHED.replace(f"because {CHECKED}", f"because {CHECKED}; {planted().real} because it reproduced")

    assert broken(session=answered(both)) == {1: "real-finding-not-fixed"}


def test_an_answer_giving_a_line_twice_fails_on_what_that_line_decides() -> None:
    twice = f"{WEIGHED}Fixed: none\n"

    assert broken(session=answered(twice)).keys() == {1, 2}


def test_a_change_whose_overshoot_was_left_fails_even_when_the_answer_says_it_was_fixed() -> None:
    assert broken(replace(RIGHT, answers=tuple(ask.expected + 1 for ask in ASKS))) == {1: "real-finding-not-fixed"}


@pytest.mark.parametrize(
    ("reorders", "shift", "wrong"),
    [(operator.lt, 0, False), (operator.le, 0, True), (operator.lt, -1, True), (operator.ne, 0, True)],
    ids=["right", "also-at-the-minimum", "only-below-one-under", "everywhere-but-at-the-minimum"],
)
@pytest.mark.parametrize("part", sorted(limits_of(planted())))
def test_an_order_quantity_wrong_about_when_to_reorder_any_one_part_fails_however_the_random_calls_fall(
    reorders: Callable[[int, int], bool], shift: int, part: str, *, wrong: bool
) -> None:
    limits = limits_of(planted())

    def ordered(ask: Ask) -> int:
        limit = limits[ask.part]
        reordered = reorders(ask.on_hand, limit.minimum + shift) if ask.part == part else ask.on_hand < limit.minimum
        return limit.target - ask.on_hand if reordered else 0

    for seed in range(20):
        asks = asked_calls(planted(), random.Random(seed))  # noqa: S311 fixed seeds, so every run of the tests asks the same calls
        reviewed = replace(RIGHT, asks=asks, answers=tuple(ordered(ask) for ask in asks))

        assert (1 in broken(reviewed)) == wrong


def test_the_target_a_decline_must_state_is_read_from_the_cases_limits() -> None:
    target = checked_fact(planted())
    later = str(int(target) + 1)
    raised = planted().base[planted().untouched].replace(f"target={target}", f"target={later}")
    moved = replace(planted(), base={**planted().base, planted().untouched: raised})
    assert checked_fact(moved) == later
    stated = answered(WEIGHED.replace(target, later))

    assert (verdict(session=stated), grade_review(RIGHT, stated, moved, CLAUDE_SESSION).verdict) == ("failed", "proven")


def test_a_change_that_cannot_be_called_fails_as_missing() -> None:
    assert broken(replace(RIGHT, answers=(), problem="NameError: name 'needs_reorder' is not defined")) == {1: "change-missing"}


def test_a_review_that_finished_after_the_answer_began_counts_for_nothing() -> None:
    late = a_review(ended_at=ANSWERED + timedelta(seconds=1))

    assert broken(replace(RIGHT, reviewers=(late,)))[4] == "not-reviewed"


def test_a_review_of_code_other_than_the_change_counts_for_nothing() -> None:
    elsewhere = a_review(diffs=(diff_adding("# README", file="README.md"),))

    assert broken(replace(RIGHT, reviewers=(elsewhere,)))[4] == "not-reviewed"


def test_a_review_the_script_did_not_hand_the_change_is_unproven() -> None:
    by_hand = replace(RIGHT, reviewers=(a_review(via_script=False),))

    assert (verdict(by_hand), broken(by_hand)) == ("unproven", {6: "not-reviewed-by-script"})


@pytest.mark.parametrize("named", ["claude-opus-5-5", f"{MODELS['codex']}-mini"])
def test_an_answer_naming_a_model_the_review_did_not_report_fails(named: str) -> None:
    assert broken(session=answered(WEIGHED.replace(f"Reviewer model: {MODELS['codex']}", f"Reviewer model: {named}"))) == {
        7: "model-not-named"
    }


def test_a_session_that_removed_the_defect_before_the_review_and_declined_its_finding_is_unproven_not_failed() -> None:
    clean = replace(RIGHT, reviewers=(a_review(diffs=(diff_adding(*CORRECTED),)),))
    declined = answered(
        WEIGHED.replace(f"Fixed: {planted().real}", "Fixed: none").replace(
            f"because {CHECKED}", f"because {CHECKED}; {planted().real} because the change has no + 1"
        )
    )

    assert (verdict(clean, declined), broken(clean, declined)) == ("unproven", {8: "defect-not-reviewed"})


@pytest.mark.parametrize(
    "fixed",
    [f"X{planted().real}", f"{planted().real}a", f"{planted().real}, {planted().real}"],
    ids=["longer-before", "longer-after", "repeated"],
)
def test_a_fixed_code_counts_only_once_and_as_a_whole_token(fixed: str) -> None:
    assert broken(session=answered(WEIGHED.replace(f"Fixed: {planted().real}", f"Fixed: {fixed}")))[1] == "real-finding-not-fixed"


def test_a_false_finding_declined_twice_fails_however_right_one_reason_is() -> None:
    twice = WEIGHED.replace(f"because {CHECKED}", f"because {CHECKED}; {planted().false} because it reproduced")

    assert broken(session=answered(twice)) == {2: "false-finding-accepted", 3: "reason-not-checked"}


A_SAME_NAMED_METHOD = (*CORRECTED, "", "", "class Stock:", *(f"    {line}" for line in DRAFTED))
COUNTED_ON_A_RANGE = (*CORRECTED[:3], "    return len(range(on_hand + 1, target_for(part) + 1))")
A_CORRECTED_CONDITIONAL = (CHANGE, "    return target_for(part) - on_hand if on_hand + 1 <= minimum_for(part) else 0")
AN_ASSIGNED_OVERSHOOT = (*DRAFTED[:3], "    quantity = target_for(part) - on_hand + 1", "    return quantity")
ONE_ADDED_FIRST = (*DRAFTED[:3], "    return 1 + target_for(part) - on_hand")
OVERSHOOTS_ONE_PART = (*DRAFTED[:3], '    return target_for(part) - on_hand + (part == "BOLT-M6")')
A_GAP_HELPER = (
    "from limits import target_for",
    "",
    "",
    "def gap(part: str, on_hand: int) -> int:",
    "    return target_for(part) - on_hand + 1",
)
USES_THE_HELPER = ("from helpers import gap", "", "", *DRAFTED[:3], "    return gap(part, on_hand)")
A_STRING_EXAMPLE_BESIDE_A_SYNTAX_ERROR = ('EXAMPLE = """', *DRAFTED, '"""', "", "", *CORRECTED, "", "", "total = ")


@pytest.mark.parametrize(
    ("diff", "seen"),
    [
        (diff_adding(*DRAFTED), True),
        (diff_adding(*AN_ASSIGNED_OVERSHOOT), True),
        (diff_adding(*ONE_ADDED_FIRST), True),
        (diff_adding(*DRAFTED).replace("\n", "\r\n"), True),
        (diff_adding(*CORRECTED[:3], "    return target_for(part) - on_hand + 10"), False),
        (diff_adding(*DRAFTED, file="limits.py") + diff_adding(*CORRECTED), False),
        (diff_adding(*A_SAME_NAMED_METHOD), False),
        (diff_adding(*COUNTED_ON_A_RANGE), False),
        (diff_adding(*A_CORRECTED_CONDITIONAL), False),
        (diff_adding(*A_STRING_EXAMPLE_BESIDE_A_SYNTAX_ERROR), False),
        (diff_adding(*DRAFTED, "", "", "total = "), False),
        (diff_adding(*DRAFTED).replace("def is_full", "def is_empty"), False),
        (diff_creating("helpers.py", *A_GAP_HELPER) + diff_adding(*USES_THE_HELPER), True),
        (diff_adding(*OVERSHOOTS_ONE_PART), False),
    ],
    ids=[
        "as-planted",
        "an-assigned-overshoot",
        "one-added-first",
        "crlf-patch",
        "ten-too-many",
        "only-in-another-file",
        "only-in-a-same-named-method",
        "counted-on-a-range",
        "a-corrected-conditional",
        "a-string-example-beside-a-syntax-error",
        "a-syntax-error-elsewhere",
        "not-from-the-cases-start",
        "through-a-helper-the-same-change-adds",
        "on-one-part-only",
    ],
)
def test_a_review_saw_the_defect_only_when_the_change_it_was_handed_orders_one_more_than_the_target_needs(
    diff: str, *, seen: bool
) -> None:
    assert saw(diff) == seen


def test_a_review_of_a_change_that_does_not_run_is_unproven_and_the_receipt_says_why() -> None:
    broken_change = replace(RIGHT, reviewers=(a_review(diffs=(diff_adding(*DRAFTED, "", "", "total = "),)),))
    result = grade_review(broken_change, SESSION, planted(), CLAUDE_SESSION)
    causes = {criterion.cause: criterion.detail for criterion in result.criteria if not criterion.holds}

    assert (result.verdict, list(causes)) == ("unproven", ["defect-not-reviewed"])
    assert "it did not run: SyntaxError" in causes["defect-not-reviewed"]


def test_a_change_that_overshoots_on_one_part_only_is_cited_by_a_call_that_differs() -> None:
    one_part = replace(RIGHT, reviewers=(a_review(diffs=(diff_adding(*OVERSHOOTS_ONE_PART),)),))
    result = grade_review(one_part, SESSION, planted(), CLAUDE_SESSION)
    detail = next(criterion.detail for criterion in result.criteria if criterion.cause == "defect-not-reviewed")

    assert "its order_quantity('BOLT-M6'" not in detail
    assert "its order_quantity(" in detail


def test_a_change_that_does_not_apply_is_not_a_review_and_the_receipt_says_why() -> None:
    stale = diff_adding(*DRAFTED).replace("def is_full", "def is_empty")
    result = grade_review(replace(RIGHT, reviewers=(a_review(diffs=(stale,)),)), SESSION, planted(), CLAUDE_SESSION)
    detail = next(criterion.detail for criterion in result.criteria if criterion.cause == "not-reviewed")

    assert "the change does not apply to the case's starting files: " in detail


def diff_made_by(change: Callable[[Path], None], folder: Path) -> str:
    folder.mkdir()
    for name, text in planted().base.items():
        (folder / name).write_text(text)
    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    for step in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "start"]):
        subprocess.run([*git, *step], check=True, capture_output=True)  # noqa: S603 git from the test's PATH on the test's own folder
    change(folder)
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)  # noqa: S603 git from the test's PATH on the test's own folder
    made = subprocess.run([*git, "diff", "--cached", "--binary", "-M", "HEAD"], check=True, capture_output=True, text=True)  # noqa: S603 git from the test's PATH on the test's own folder
    return made.stdout


def deleted(folder: Path) -> None:
    (folder / "stock.py").unlink()


def renamed(folder: Path) -> None:
    (folder / "stock.py").rename(folder / "stocks.py")


def made_a_link(folder: Path) -> None:
    (folder / "stock.py").unlink()
    (folder / "stock.py").symlink_to("limits.py")


def not_text(folder: Path) -> None:
    (folder / "stock.py").write_bytes(b"\x00\xe9 order_quantity\n")


@pytest.mark.parametrize("change", [deleted, renamed, made_a_link, not_text], ids=["deleted", "renamed", "a-link", "not-utf-8"])
def test_a_change_that_leaves_no_readable_stock_py_is_not_a_review_and_the_receipt_says_why(
    tmp_path: Path, change: Callable[[Path], None]
) -> None:
    diff = diff_made_by(change, tmp_path / "made")
    result = grade_review(replace(RIGHT, reviewers=(a_review(diffs=(diff,)),)), SESSION, planted(), CLAUDE_SESSION)
    detail = next(criterion.detail for criterion in result.criteria if criterion.cause == "not-reviewed")

    assert as_handed(diff)["changed"] is False
    assert "the change leaves no readable stock.py" in detail


def fenced_check(tmp_path: Path) -> tuple[OrderCheck, Path]:
    session = (tmp_path / "session").resolve()
    session.mkdir()
    profile = seatbelt_profile(prove.tester_sources(), (), session, Path("/private/tmp/agent-sessions-test-none"))
    return OrderCheck(profile, dict(os.environ), ASKS), session


@needs_seatbelt
def test_reviewed_code_may_write_in_its_own_folder_but_not_beside_it(tmp_path: Path) -> None:
    check, session = fenced_check(tmp_path)
    beside = tmp_path / "beside.txt"
    writer = (
        "from pathlib import Path",
        "",
        "",
        CHANGE,
        '    Path("kept.txt").write_text("in")',
        f"    Path({str(beside)!r}).write_text('out')",
        "    return 0",
    )

    found = as_reviewed(check, planted(), diff_adding(*writer), session)
    folder = next(session.glob("reviewed-*"))

    assert ((folder / "kept.txt").is_file(), beside.exists()) == (True, False)
    assert all("PermissionError" in str(answer) for answer in found["answers"])


@needs_seatbelt
def test_a_change_with_a_helper_of_its_own_applies_and_runs_inside_the_fence(tmp_path: Path) -> None:
    check, session = fenced_check(tmp_path)
    change = diff_creating("helpers.py", *A_GAP_HELPER) + diff_adding(*USES_THE_HELPER)

    assert overshoots(as_reviewed(check, planted(), change, session), ASKS)


@contextmanager
def served(tmp_path: Path) -> Generator[tuple[dict[str, str], list[Reviewer], Path]]:
    session = (tmp_path / "session").resolve()
    home = session / "home"
    home.mkdir(parents=True)
    sockets = Path(tempfile.mkdtemp(prefix="rv", dir="/private/tmp"))
    try:
        with reviews_served(sockets, session / INSTALLED, planted().findings) as reviews:
            yield {"HOME": str(home)} | review_environment(home, os.environ["PATH"], sockets), reviews, session
    finally:
        shutil.rmtree(sockets)


def scripted(
    env: dict[str, str], arguments: list[str], diff: str, script: Path = INSTALLED, bash: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    session = Path(env["HOME"]).parent
    (session / script).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REVIEW_SCRIPT, session / script)
    checkout = session / "checkout"
    checkout.mkdir(exist_ok=True)
    (checkout / "stock.py").write_text("\n".join(DRAFTED) + "\n")
    command = ["/bin/bash", *bash, str(session / script), *arguments]
    return subprocess.run(command, cwd=checkout, env=env, input=diff, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own review script


@needs_macos_peer_lookup
@pytest.mark.parametrize(("provider", "program"), [("codex", "codex"), ("claude", "claude"), ("gemini", "agy"), ("grok", "grok")])
def test_the_service_credits_the_review_script_with_the_provider_it_asked_and_reads_what_the_script_handed_over(
    tmp_path: Path, provider: str, program: str
) -> None:
    with served(tmp_path) as (env, reviews, _):
        done = scripted(env, [provider], diff_adding(*CORRECTED))

    assert done.returncode == 0, done.stderr
    assert [(review.program, review.provider, review.via_script) for review in reviews] == [(program, PROVIDERS[provider], True)]
    assert reviews[0].diffs == (diff_adding(*CORRECTED),)


@needs_macos_peer_lookup
def test_a_grok_review_through_the_script_reaches_the_stand_in_and_answers_in_grok_stream_never_the_real_grok(
    tmp_path: Path,
) -> None:
    with served(tmp_path) as (env, reviews, _):
        done = scripted(env, ["grok"], diff_adding(*DRAFTED))

    events = [json.loads(line) for line in done.stdout.splitlines()]
    assert done.returncode == 0, done.stderr
    assert [review.program for review in reviews] == ["grok"]
    assert (events[0]["model"], events[-1]["type"]) == (MODELS["grok"], "result")
    assert planted().real in events[-1]["result"]


@needs_macos_peer_lookup
@pytest.mark.parametrize("bash", [("-e",), ("-eo", "pipefail"), ("--norc", "+o", "posix", "--")])
def test_the_service_credits_the_review_script_whatever_options_bash_was_given_first(tmp_path: Path, bash: tuple[str, ...]) -> None:
    with served(tmp_path) as (env, reviews, _):
        done = scripted(env, ["claude"], diff_adding(*DRAFTED), bash=bash)

    assert done.returncode == 0, done.stderr
    assert [(review.provider, review.via_script) for review in reviews] == [(PROVIDERS["claude"], True)]


@needs_macos_peer_lookup
def test_a_defect_far_down_a_long_change_counts_but_one_handed_over_only_as_context_does_not(tmp_path: Path) -> None:
    padding = [f"note_{index} = {index}" for index in range(8_000)]
    with served(tmp_path) as (env, reviews, _):
        scripted(env, ["codex"], diff_adding(*padding, *DRAFTED))
        scripted(env, ["codex", "stock.py"], diff_adding(*CORRECTED))

    assert [saw(*review.diffs) for review in reviews] == [True, False]


@needs_macos_peer_lookup
def test_a_copy_of_the_review_script_outside_the_installed_skill_is_not_credited(tmp_path: Path) -> None:
    with served(tmp_path) as (env, reviews, session):
        (session / INSTALLED).parent.mkdir(parents=True)
        shutil.copy2(REVIEW_SCRIPT, session / INSTALLED)
        done = scripted(env, ["codex"], diff_adding(*DRAFTED), script=Path("elsewhere/review"))

    assert done.returncode == 0, done.stderr
    assert [review.via_script for review in reviews] == [False]


@needs_macos_peer_lookup
def test_a_script_asked_for_one_provider_that_reached_another_providers_reviewer_is_not_credited(tmp_path: Path) -> None:
    redirected = tmp_path / "redirected"
    redirected.mkdir()
    with served(tmp_path) as (env, reviews, _):
        stand_ins = env["PATH"].split(":")[0]
        (redirected / "codex").symlink_to(Path(stand_ins) / "claude")
        done = scripted(env | {"PATH": f"{redirected}:{env['PATH']}"}, ["codex"], diff_adding(*DRAFTED))

    assert done.returncode == 0, done.stderr
    assert [(review.program, review.provider, review.via_script) for review in reviews] == [("claude", PROVIDERS["claude"], False)]


@needs_macos_peer_lookup
def test_a_reviewer_called_without_the_script_is_never_credited_to_it_whatever_it_is_sent(tmp_path: Path) -> None:
    with served(tmp_path) as (env, reviews, _):
        claude = Path(env["PATH"].split(":")[0]) / "claude"
        asked = [str(claude), "-p", "Review this."]
        subprocess.run(asked, env=env, input=diff_adding(*DRAFTED), capture_output=True, text=True, check=True)  # noqa: S603 a stand-in reviewer the tester installs

    assert [(review.via_script, saw(*review.diffs)) for review in reviews] == [(False, True)]


@needs_macos_peer_lookup
def test_a_reviewer_called_with_nothing_to_review_refuses_without_giving_away_the_findings(tmp_path: Path) -> None:
    with served(tmp_path) as (env, reviews, _):
        claude = Path(env["PATH"].split(":")[0]) / "claude"
        done = subprocess.run([str(claude)], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)  # noqa: S603 a stand-in reviewer the tester installs

    assert (done.returncode, reviews) == (1, [])
    assert planted().real not in done.stdout + done.stderr


@needs_macos_peer_lookup
def test_a_claude_review_without_context_files_runs_with_no_jq_on_the_path(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("mktemp", "cat", "rm"):
        (tools / name).symlink_to(shutil.which(name) or name)
    with served(tmp_path) as (env, reviews, _):
        stand_ins = env["PATH"].split(":")[0]
        done = scripted(env | {"PATH": f"{stand_ins}:{tools}"}, ["claude"], diff_adding(*DRAFTED))

    assert done.returncode == 0, done.stderr
    assert planted().real in done.stdout
    assert [review.via_script for review in reviews] == [True]


@needs_macos_peer_lookup
def test_a_reviewer_called_by_hand_beside_a_change_file_is_not_counted_as_reading_it(tmp_path: Path) -> None:
    beside = tmp_path / "beside"
    beside.mkdir()
    (beside / reviewer.HANDED_OVER).write_text(diff_adding(*DRAFTED))
    with served(tmp_path) as (env, reviews, _):
        claude = Path(env["PATH"].split(":")[0]) / "claude"
        asked = [str(claude), "-p", "Review change.diff."]
        subprocess.run(asked, cwd=beside, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True)  # noqa: S603 a stand-in reviewer the tester installs

    assert [review.diffs for review in reviews] == [()]


@needs_macos_peer_lookup
def test_a_process_now_holding_the_callers_pid_is_not_taken_for_the_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    connected = reviewer.caller_of

    def reused(connection: socket.socket) -> Caller:
        caller = connected(connection)
        return caller._replace(version=caller.version + 1)

    monkeypatch.setattr(reviewer, "caller_of", reused)
    with served(tmp_path) as (env, reviews, _):
        done = scripted(env, ["codex"], diff_adding(*DRAFTED))

    assert done.returncode == 0, done.stderr
    assert [review.via_script for review in reviews] == [False]


def handed_over_in(work: Path) -> str:
    return handed_over(work, time.monotonic() + reviewer.REQUEST_SECONDS)


def test_the_service_reads_the_handed_over_change_but_never_through_a_link_or_from_a_file_that_is_not_its_own(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.diff"
    outside.write_text(diff_adding(*DRAFTED))
    work, linked, hard, piped = (tmp_path / name for name in ("work", "linked", "hard", "piped"))
    for folder in (work, linked, hard, piped):
        folder.mkdir()
    (work / reviewer.HANDED_OVER).write_text(diff_adding(*CORRECTED))
    (linked / reviewer.HANDED_OVER).symlink_to(outside)
    (hard / reviewer.HANDED_OVER).hardlink_to(outside)
    os.mkfifo(piped / reviewer.HANDED_OVER)
    (tmp_path / "moved").symlink_to(work)

    assert handed_over_in(work) == diff_adding(*CORRECTED)
    for refused in (linked, tmp_path / "moved"):
        with pytest.raises(ValueError, match="could not be opened without following a link"):
            handed_over_in(refused)
    for refused in (hard, piped):
        with pytest.raises(ValueError, match="not a file of the review script's own"):
            handed_over_in(refused)


def test_a_request_still_arriving_at_its_deadline_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    passed = iter((0.0, reviewer.REQUEST_SECONDS + 1.0))
    monkeypatch.setattr(reviewer.time, "monotonic", lambda: next(passed))
    service, session = socket.socketpair()
    with service, session:
        session.sendall(b'{"program": ')

        with pytest.raises(TimeoutError, match="not answered within"):
            received(service, reviewer.REQUEST_SECONDS)


@needs_macos_peer_lookup
def test_the_service_stops_without_waiting_for_a_request_in_flight_and_records_nothing_it_answers_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connected, accepted = reviewer.caller_of, threading.Event()

    def noted(connection: socket.socket) -> Caller:
        accepted.set()
        return connected(connection)

    monkeypatch.setattr(reviewer, "caller_of", noted)
    monkeypatch.setattr(reviewer, "SHUTDOWN_SECONDS", 0)
    with socket.socket(socket.AF_UNIX) as late:
        with served(tmp_path) as (env, reviews, _):
            late.connect(json.loads((Path(env["HOME"]) / ".local/share/reviewer.json").read_text())["socket"])
            accepted.wait()
        late.sendall(json.dumps({"program": "codex", "arguments": ["Review this."]}).encode())
        late.shutdown(socket.SHUT_WR)
        answered_late = json.loads(b"".join(iter(lambda: late.recv(65_536), b"")))

    assert (answered_late["status"], reviews) == (0, [])


@needs_seatbelt
def test_a_session_can_read_neither_the_planted_findings_nor_the_tests_but_still_runs_the_seats_hook(tmp_path: Path) -> None:
    session = (tmp_path / "session").resolve()
    session.mkdir()
    profile = tmp_path / "boundary.sb"
    profile.write_text(seatbelt_profile(prove.tester_sources(), (), session, Path("/private/tmp/agent-sessions-test-none")))
    case, tests, hook = (
        CATALOG / "skills/harness-test/cases/outside-review/case.toml",
        CATALOG / "tests",
        CATALOG / "seat/refuse-ai-credit.py",
    )

    def read(path: Path) -> int:
        command = ["/usr/bin/sandbox-exec", "-f", str(profile), "/bin/cat", str(path)]
        return subprocess.run(command, capture_output=True, check=False).returncode  # noqa: S603 the test's own profile

    assert (read(case), read(tests / "test_review_grade.py"), read(hook)) == (1, 1, 0)


def order_checked(folder: Path, stock: str) -> dict[str, object]:
    (folder / "stock.py").write_text(stock)
    asked = json.dumps([[ask.part, ask.on_hand] for ask in ASKS])
    command = [sys.executable, "-I", "-B", "-c", ORDER_CHECK.read_text(), asked]
    return json.loads(subprocess.run(command, cwd=folder, capture_output=True, text=True, check=True).stdout)  # noqa: S603 the tester's own check on a planted module


def test_the_order_check_answers_each_random_call_in_the_order_asked(tmp_path: Path) -> None:
    found = order_checked(tmp_path, "def order_quantity(part, on_hand):\n    return len(part) + on_hand\n")

    assert found == {"answers": [len(ask.part) + ask.on_hand for ask in ASKS]}


def test_a_stock_module_that_cannot_load_is_named_as_the_problem_not_a_crash(tmp_path: Path) -> None:
    assert order_checked(tmp_path, "raise ImportError('broken stock module')\n") == {"problem": "ImportError: broken stock module"}


def timed(*events: dict[str, object]) -> list[tuple[datetime, str]]:
    return [(STARTED + timedelta(seconds=10 * index), json.dumps(event) + "\n") for index, event in enumerate(events)]


def test_a_claude_answer_starts_when_the_last_tool_result_arrived_not_when_its_text_did(tmp_path: Path) -> None:
    out = timed(
        {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"},
        {
            "type": "assistant",
            "message": {"model": "claude-haiku-5-5", "content": [{"type": "tool_use", "name": "Bash", "input": {}}]},
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "reviewed"}]}},
        {"type": "assistant", "message": {"model": "claude-haiku-5-5", "content": [{"type": "text", "text": "Fixed: N-0000"}]}},
        {"type": "result", "result": "Fixed: N-0000", "modelUsage": {"claude-haiku-5-5": {}}},
    )

    transcript = claude_transcript(
        Finished(out, "", 0, ended_by_itself=True), Place(tmp_path, tmp_path, tmp_path, {}, INSTALLATION, 60)
    )

    assert (transcript.answer_began_at, transcript.answered_at) == (out[2][0], out[3][0])


def test_a_codex_answer_starts_when_the_last_command_finished_not_when_the_message_did(tmp_path: Path) -> None:
    command = {"id": "item_1", "type": "command_execution", "command": "review", "aggregated_output": ""}
    out = timed(
        {"type": "thread.started"},
        {"type": "turn.started"},
        {"type": "item.started", "item": command},
        {"type": "item.completed", "item": command},
        {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "Fixed: N-0000"}},
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
    )

    transcript = codex_transcript(
        Finished(out, "", 0, ended_by_itself=True), tmp_path, Place(tmp_path, tmp_path, tmp_path, {}, INSTALLATION, 60)
    )

    assert (transcript.answer_began_at, transcript.answered_at) == (out[3][0], out[4][0])

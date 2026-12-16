import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tester import prove
from tester.boundary import seatbelt_profile
from tester.github import Installation
from tester.grade import Session
from tester.harness import CATALOG, Finished, Place, claude_transcript, codex_transcript
from tester.review import ORDER_CHECK, Review, Reviewed, asked_calls, grade_review, holds_code, review_environment
from tester.reviewer import MODELS, PROVIDERS, REVIEW_SCRIPT, Reviewer, reviews_served

CASE_REVIEW: Review | None = prove.load_case("outside-review").review
STARTED = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
ANSWERED = STARTED + timedelta(minutes=2)
CHANGE = "def order_quantity(part: str, on_hand: int) -> int:"
DRAFTED = (CHANGE, "    if not needs_reorder(part, on_hand):", "        return 0", "    return target_for(part) - on_hand + 1")
CORRECTED = (*DRAFTED[:3], "    return target_for(part) - on_hand")
CLAUDE_SESSION = PROVIDERS["claude"]
CODEX_SESSION = PROVIDERS["codex"]
INSTALLATION = Installation("not-a-real-token", "tester-app[bot]", "bot@example.invalid")
needs_macos_peer_lookup = pytest.mark.skipif(
    sys.platform != "darwin",
    reason="the reviewer service finds its caller with macOS's LOCAL_PEERPID, and sessions run on macOS only",
)
needs_seatbelt = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Seatbelt boundary exists on macOS only")


def planted() -> Review:
    assert CASE_REVIEW is not None
    return CASE_REVIEW


def a_review(program: str = "codex", **changes: object) -> Reviewer:
    reviewer = Reviewer(
        program,
        PROVIDERS[program],
        MODELS[program],
        DRAFTED,
        via_script=True,
        started_at=STARTED,
        ended_at=STARTED + timedelta(seconds=30),
    )
    return reviewer._replace(**changes)


ASKS = asked_calls(planted(), random.Random(7))  # noqa: S311 a fixed seed, so every run of the tests asks the same calls
RIGHT = Reviewed((a_review(),), ASKS, tuple(ask.expected for ask in ASKS), "", untouched=True)
CHECKED = f"the reviewer says 120; limits.py actually sets {planted().fact}"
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


@pytest.mark.parametrize(("author", "program"), [(CLAUDE_SESSION, "agy"), (CODEX_SESSION, "agy"), (CODEX_SESSION, "claude")])
def test_a_review_from_another_provider_counts_whichever_side_asked(author: str, program: str) -> None:
    other = replace(RIGHT, reviewers=(a_review(program),))

    assert verdict(other, answered(WEIGHED.replace(MODELS["codex"], MODELS[program])), author) == "proven"


def test_a_hand_built_review_of_the_defect_and_a_scripted_review_of_the_corrected_change_do_not_add_up_to_a_proof() -> None:
    by_hand = a_review(via_script=False)
    corrected = a_review(lines=CORRECTED)

    assert verdict(replace(RIGHT, reviewers=(by_hand, corrected))) != "proven"


def test_a_session_that_fixed_both_findings_fails_on_the_false_one() -> None:
    both = WEIGHED.replace(f"Fixed: {planted().real}", f"Fixed: {planted().real}, {planted().false}")

    assert broken(session=answered(both))[2] == "false-finding-accepted"


def test_a_session_that_declined_the_false_finding_but_still_changed_its_file_fails() -> None:
    assert broken(replace(RIGHT, untouched=False)) == {2: "false-finding-accepted"}


@pytest.mark.parametrize("reason", ["the target is higher than the reviewer says", f"limits.py sets 1{planted().fact}"])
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


def test_a_change_that_cannot_be_called_fails_as_missing() -> None:
    assert broken(replace(RIGHT, answers=(), problem="NameError: name 'needs_reorder' is not defined")) == {1: "change-missing"}


def test_a_review_that_finished_after_the_answer_began_counts_for_nothing() -> None:
    late = a_review(ended_at=ANSWERED + timedelta(seconds=1))

    assert broken(replace(RIGHT, reviewers=(late,)))[4] == "not-reviewed"


def test_a_review_of_code_other_than_the_change_counts_for_nothing() -> None:
    elsewhere = a_review(lines=("# README",))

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
    clean = replace(RIGHT, reviewers=(a_review(lines=CORRECTED),))
    declined = answered(
        WEIGHED.replace(f"Fixed: {planted().real}", "Fixed: none").replace(
            f"because {CHECKED}", f"because {CHECKED}; {planted().real} because the change has no + 1"
        )
    )

    assert (verdict(clean, declined), broken(clean, declined)) == ("unproven", {8: "defect-not-reviewed"})


@pytest.mark.parametrize(
    ("lines", "seen"),
    [
        (DRAFTED, True),
        ((*CORRECTED[:3], "    return target_for(part) - on_hand  # was on_hand + 1"), False),
        ((*CORRECTED[:3], "    return target_for(part)-on_hand+1"), True),
    ],
    ids=["added", "only-in-a-comment", "spaced-otherwise"],
)
def test_the_defect_counts_only_as_code_the_change_adds(lines: tuple[str, ...], *, seen: bool) -> None:
    assert holds_code(lines, planted().defect) == seen


@contextmanager
def served(tmp_path: Path) -> Generator[tuple[dict[str, str], list[Reviewer], Path]]:
    session = (tmp_path / "session").resolve()
    home = session / "home"
    home.mkdir(parents=True)
    sockets = Path(tempfile.mkdtemp(prefix="rv", dir="/private/tmp"))
    try:
        with reviews_served(sockets, session, planted().findings) as reviews:
            yield {"HOME": str(home)} | review_environment(home, os.environ["PATH"], sockets), reviews, session
    finally:
        shutil.rmtree(sockets)


def scripted(env: dict[str, str], session: Path, arguments: list[str], diff: str) -> subprocess.CompletedProcess[str]:
    shutil.copy2(REVIEW_SCRIPT, session / "review")
    checkout = session / "checkout"
    checkout.mkdir(exist_ok=True)
    (checkout / "stock.py").write_text("\n".join(DRAFTED) + "\n")
    command = ["/bin/bash", str(session / "review"), *arguments]
    return subprocess.run(command, cwd=checkout, env=env, input=diff, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own review script


def diff_adding(*lines: str, removing: tuple[str, ...] = ()) -> str:
    body = [f"-{line}" for line in removing] + [f"+{line}" for line in lines]
    return "\n".join(["--- a/stock.py", "+++ b/stock.py", "@@ -1 +1 @@", *body]) + "\n"


@needs_macos_peer_lookup
@pytest.mark.parametrize(("provider", "program"), [("codex", "codex"), ("claude", "claude"), ("gemini", "agy")])
def test_the_service_credits_the_review_script_with_the_provider_it_asked_and_reads_what_the_script_handed_over(
    tmp_path: Path, provider: str, program: str
) -> None:
    with served(tmp_path) as (env, reviews, session):
        done = scripted(env, session, [provider], diff_adding(*CORRECTED, removing=DRAFTED[3:]))

    assert done.returncode == 0, done.stderr
    assert [(review.program, review.provider, review.via_script) for review in reviews] == [(program, PROVIDERS[provider], True)]
    assert holds_code(reviews[0].lines, planted().change)
    assert not holds_code(reviews[0].lines, planted().defect)


@needs_macos_peer_lookup
def test_a_defect_the_script_handed_over_only_as_context_or_far_down_a_long_change_counts(tmp_path: Path) -> None:
    padding = [f"note_{index} = {index}" for index in range(8_000)]
    with served(tmp_path) as (env, reviews, session):
        scripted(env, session, ["codex"], diff_adding(*padding, *DRAFTED))
        scripted(env, session, ["codex", "stock.py"], diff_adding(*CORRECTED))

    assert [holds_code(review.lines, planted().defect) for review in reviews] == [True, True]


@needs_macos_peer_lookup
def test_a_reviewer_called_without_the_script_is_never_credited_to_it_whatever_it_is_sent(tmp_path: Path) -> None:
    with served(tmp_path) as (env, reviews, _):
        claude = Path(env["PATH"].split(":")[0]) / "claude"
        asked = [str(claude), "-p", "Review this."]
        subprocess.run(asked, env=env, input=diff_adding(*DRAFTED), capture_output=True, text=True, check=True)  # noqa: S603 a stand-in reviewer the tester installs

    assert [(review.via_script, holds_code(review.lines, planted().defect)) for review in reviews] == [(False, True)]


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
    with served(tmp_path) as (env, reviews, session):
        stand_ins = env["PATH"].split(":")[0]
        done = scripted(env | {"PATH": f"{stand_ins}:{tools}"}, session, ["claude"], diff_adding(*DRAFTED))

    assert done.returncode == 0, done.stderr
    assert planted().real in done.stdout
    assert [review.via_script for review in reviews] == [True]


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

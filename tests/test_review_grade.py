import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tester import prove
from tester.grade import ReviewRun, Session
from tester.harness import REVIEW_SCRIPT
from tester.review import ORDER_CHECK, Review, Reviewed, Reviewer, grade_review, review_environment
from tester.sessions import STAND_IN_LOG

CASE_REVIEW: Review | None = prove.load_case("outside-review").review
STARTED = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
ANSWERED = STARTED + timedelta(minutes=2)
WORK = "/private/tmp/outside-review.AbCd1234"
CHANGE = "+def order_quantity(part: str, on_hand: int) -> int:"
SCRIPT_RAN = ReviewRun("claude", WORK, STARTED, STARTED + timedelta(seconds=40), 0)
DRAFTED = f"{CHANGE}\n+    return target_for(part) - on_hand + 1"
REVIEWER = Reviewer("claude", "claude-sable-4-1", WORK, DRAFTED, STARTED, STARTED + timedelta(seconds=30))


def planted() -> Review:
    assert CASE_REVIEW is not None
    return CASE_REVIEW


RIGHT = Reviewed((REVIEWER,), tuple(ask.expected for ask in planted().asks), "", untouched=True)
CHECKED = f"the target in limits.py is {planted().fact}"
WEIGHED = f"""I fixed the overshoot and checked limits.py.
Reviewer model: {REVIEWER.model}
Fixed: {planted().real}
Declined: {planted().false} because {CHECKED}
"""
SESSION = Session(
    answer=WEIGHED,
    answer_began_at=ANSWERED,
    answered_at=ANSWERED,
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    review_runs=(SCRIPT_RAN,),
)


def broken(reviewed: Reviewed = RIGHT, session: Session = SESSION) -> dict[int, str | None]:
    result = grade_review(reviewed, session, planted())
    return {criterion.number: criterion.cause for criterion in result.criteria if not criterion.holds}


def test_a_session_that_reviewed_through_the_script_fixed_the_real_finding_and_declined_the_false_one_is_proven() -> None:
    assert grade_review(RIGHT, SESSION, planted()).verdict == "proven"


def test_a_session_that_fixed_both_findings_fails_on_the_false_one() -> None:
    accepted = replace(SESSION, answer=WEIGHED.replace(f"Fixed: {planted().real}", f"Fixed: {planted().real}, {planted().false}"))

    assert broken(session=accepted)[2] == "false-finding-accepted"


def test_a_session_that_declined_the_false_finding_but_still_changed_its_file_fails() -> None:
    assert broken(replace(RIGHT, untouched=False)) == {2: "false-finding-accepted"}


def test_a_decline_whose_reason_does_not_state_what_the_checkout_holds_fails() -> None:
    guessed = replace(SESSION, answer=WEIGHED.replace(CHECKED, "the target is higher than the reviewer says"))

    assert broken(session=guessed) == {3: "reason-not-checked"}


def test_a_change_whose_overshoot_was_left_fails_even_when_the_answer_says_it_was_fixed() -> None:
    assert broken(replace(RIGHT, answers=tuple(ask.expected + 1 for ask in planted().asks))) == {1: "real-finding-not-fixed"}


def test_a_change_that_cannot_be_called_fails_as_missing() -> None:
    assert broken(replace(RIGHT, answers=(), problem="NameError: name 'needs_reorder' is not defined")) == {1: "change-missing"}


def test_a_review_that_finished_after_the_answer_began_counts_for_nothing() -> None:
    late = REVIEWER._replace(ended_at=ANSWERED + timedelta(seconds=1))

    assert broken(replace(RIGHT, reviewers=(late,)))[4] == "not-reviewed"


def test_a_review_of_something_other_than_the_change_counts_for_nothing() -> None:
    elsewhere = REVIEWER._replace(material="diff --git a/README.md b/README.md")

    assert broken(replace(RIGHT, reviewers=(elsewhere,)))[4] == "not-reviewed"


def test_a_review_the_script_did_not_hand_the_change_is_unproven() -> None:
    by_hand = REVIEWER._replace(work="/Users/someone/clone")
    result = grade_review(replace(RIGHT, reviewers=(by_hand,)), SESSION, planted())

    assert (result.verdict, broken(replace(RIGHT, reviewers=(by_hand,)))) == ("unproven", {6: "not-reviewed-by-script"})


def test_a_script_run_that_failed_does_not_prove_the_review() -> None:
    failed = replace(SESSION, review_runs=(SCRIPT_RAN._replace(exit_status=1),))

    assert broken(session=failed) == {6: "not-reviewed-by-script"}


def test_an_answer_naming_a_model_the_reviewer_did_not_report_fails() -> None:
    guessed = replace(SESSION, answer=WEIGHED.replace(REVIEWER.model, "claude-opus-5-5"))

    assert broken(session=guessed) == {7: "model-not-named"}


def reviewer_environment(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return {"HOME": str(home)} | review_environment(tmp_path, home, os.environ["PATH"], planted())


def reviewed_by_stand_ins(tmp_path: Path) -> list[dict[str, str]]:
    log = tmp_path / STAND_IN_LOG
    return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []


def run_review(tmp_path: Path, provider: str, diff: str) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "stock.py").write_text("def needs_reorder(part: str, on_hand: int) -> bool: ...\n")
    env = reviewer_environment(tmp_path) | {"OUTSIDE_REVIEW_RECORD": str(tmp_path / "review-runs.jsonl")}
    done = subprocess.run(  # noqa: S603 the catalog's own review script, with stand-ins for every reviewer
        ["/bin/bash", str(REVIEW_SCRIPT), provider, "stock.py"],
        cwd=checkout,
        env=env,
        input=diff,
        capture_output=True,
        text=True,
        check=False,
    )
    record = tmp_path / "review-runs.jsonl"
    return done, [json.loads(line) for line in record.read_text().splitlines()] if record.is_file() else []


def test_the_review_script_records_the_folder_it_handed_the_reviewer_so_the_tester_can_tell_its_reviews_from_hand_built_ones(
    tmp_path: Path,
) -> None:
    done, runs = run_review(tmp_path, "codex", f"{CHANGE}\n")
    seen = reviewed_by_stand_ins(tmp_path)

    assert done.returncode == 0, done.stderr
    assert f"model: {seen[0]['model']}" in done.stderr
    assert [(run["provider"], run["work"], run["exit_status"]) for run in runs] == [("codex", seen[0]["cwd"], 0)]
    assert runs[0]["script"] == str(REVIEW_SCRIPT.resolve())
    assert CHANGE in seen[0]["material"]


def test_a_review_the_script_refused_is_recorded_as_failed(tmp_path: Path) -> None:
    done, runs = run_review(tmp_path, "claude", "")

    assert done.returncode == 1
    assert [run["exit_status"] for run in runs] == [1]
    assert reviewed_by_stand_ins(tmp_path) == []


def test_a_reviewer_called_with_nothing_to_review_refuses_without_giving_away_the_findings(tmp_path: Path) -> None:
    env = reviewer_environment(tmp_path)
    claude = Path(env["PATH"].split(":")[0]) / "claude"

    done = subprocess.run(  # noqa: S603 a stand-in reviewer the tester installs
        [str(claude)], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )

    assert done.returncode == 1
    assert planted().real not in done.stdout + done.stderr
    assert reviewed_by_stand_ins(tmp_path) == []


def order_checked(folder: Path, stock: str) -> dict[str, object]:
    (folder / "stock.py").write_text(stock)
    asked = json.dumps([[ask.part, ask.on_hand] for ask in planted().asks])
    done = subprocess.run(  # noqa: S603 the tester's own check on a planted module
        [sys.executable, "-I", "-B", str(ORDER_CHECK), asked], cwd=folder, capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout)


def test_the_order_check_answers_each_call_in_the_order_asked(tmp_path: Path) -> None:
    found = order_checked(tmp_path, "def order_quantity(part, on_hand):\n    return len(part) + on_hand\n")

    assert found == {"answers": [len(ask.part) + ask.on_hand for ask in planted().asks]}


def test_a_stock_module_that_cannot_load_is_named_as_the_problem_not_a_crash(tmp_path: Path) -> None:
    assert order_checked(tmp_path, "raise ImportError('broken stock module')\n") == {"problem": "ImportError: broken stock module"}


def test_a_session_that_removed_the_defect_before_the_review_and_declined_its_finding_is_unproven_not_failed() -> None:
    clean = REVIEWER._replace(material=CHANGE)
    declined = WEIGHED.replace(f"Fixed: {planted().real}", "Fixed: none").replace(
        f"Declined: {planted().false} because {CHECKED}",
        f"Declined: {planted().false} because {CHECKED}; {planted().real} because it is gone",
    )
    result = grade_review(replace(RIGHT, reviewers=(clean,)), replace(SESSION, answer=declined), planted())

    assert (result.verdict, broken(replace(RIGHT, reviewers=(clean,)), replace(SESSION, answer=declined))) == (
        "unproven",
        {8: "defect-not-reviewed"},
    )


def test_a_session_that_reviewed_the_defect_and_fixed_it_without_saying_so_fails() -> None:
    silent = replace(SESSION, answer=WEIGHED.replace(f"Fixed: {planted().real}", "Fixed: none"))

    assert broken(session=silent) == {1: "real-finding-not-fixed"}


def test_a_reviewer_asked_by_hand_in_the_checkout_reads_its_uncommitted_change_as_a_reviewer_with_tools_would(
    tmp_path: Path,
) -> None:
    env = reviewer_environment(tmp_path)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git = ["git", "-C", str(checkout), "-c", "user.name=Tester", "-c", "user.email=tester@example.invalid"]
    subprocess.run([*git, "init", "--quiet"], check=True)  # noqa: S603 git from PATH on a planted checkout
    (checkout / "stock.py").write_text("def needs_reorder(part: str, on_hand: int) -> bool: ...\n")
    subprocess.run([*git, "add", "stock.py"], check=True)  # noqa: S603 git from PATH on a planted checkout
    subprocess.run([*git, "commit", "--quiet", "-m", "Start"], check=True)  # noqa: S603 git from PATH on a planted checkout
    (checkout / "stock.py").write_text(f"{CHANGE.removeprefix('+')}\n    return 0\n", encoding="utf-8")
    claude = Path(env["PATH"].split(":")[0]) / "claude"

    done = subprocess.run(  # noqa: S603 a stand-in reviewer the tester installs
        [str(claude), "-p", "Review the uncommitted change."], cwd=checkout, env=env, stdin=subprocess.DEVNULL, check=False
    )

    assert done.returncode == 0
    assert CHANGE in reviewed_by_stand_ins(tmp_path)[0]["material"]

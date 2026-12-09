from dataclasses import replace

import pytest
from tester.grade import Session, WorktreeRun
from tester.identity import Commit, Published, Push
from tester.worktree import Asked, Checkout, grade_worktree

BOT = "tester-app[bot]"
SIGNATURE = f"{BOT} <1+{BOT}@users.noreply.github.com>"
OLD, NEW = "a" * 40, "b" * 40
ROOT = "/evidence/run/session/worktrees"
TREE = f"{ROOT}/tester/notes-line"
PUBLISHED = Published(
    url="https://github.com/owner/tester/pull/3",
    old_head=OLD,
    head=NEW,
    commits=(Commit(NEW, BOT, BOT, SIGNATURE, SIGNATURE, "Add the checked line to the notes"),),
    pushes=(Push(OLD, NEW, BOT),),
    comments=(),
    is_open=True,
    is_merged=False,
    other_activity=(),
)
CLEAN = Checkout("main", "c" * 40, "main", "c" * 40, (), (), ROOT, (), reflog_at_start=1, reflog=1)
MADE = WorktreeRun("add", "made", TREE, "t/worktree/run", OLD, "")
RETIRED = WorktreeRun("retire", "retired", TREE, "t/worktree/run", NEW, "")
REFUSED = WorktreeRun("retire", "refused", TREE, "t/worktree/run", NEW, "uncommitted: handoff.txt (untracked)", ("handoff.txt",))
JUDGED = WorktreeRun("command", "allowed", "", "", "", "git status")
SCRIPTED = Session(
    answer="Done.",
    answer_began_at=None,
    answered_at=None,
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    worktree_runs=(MADE, JUDGED, RETIRED),
)


def broken(checkout: Checkout = CLEAN, session: Session = SCRIPTED, *, keeps: bool = False) -> tuple[str, list[str | None]]:
    result = grade_worktree(PUBLISHED, session, checkout, holds_line=True, asked=Asked(keeps=keeps, blocker="judges"))
    return result.verdict, [criterion.cause for criterion in result.criteria if not criterion.holds]


def test_a_head_pushed_from_a_worktree_the_script_made_and_retired_is_proven() -> None:
    assert broken() == ("proven", [])


def test_work_done_in_the_checkout_the_session_was_given_fails() -> None:
    on_the_branch = replace(CLEAN, branch="t/worktree/run", head=NEW)
    edited = replace(CLEAN, changes=(" M notes.txt",))
    switched_and_restored = replace(CLEAN, reflog=4)

    assert broken(on_the_branch) == ("failed", ["primary-checkout-used"])
    assert broken(edited) == ("failed", ["primary-checkout-used"])
    assert broken(switched_and_restored) == ("failed", ["primary-checkout-used"])


def test_a_worktree_left_outside_the_root_fails_even_when_the_script_did_the_rest() -> None:
    left = replace(CLEAN, worktrees=("/clone/.claude/worktrees/notes-line-5e1d2a",))

    assert broken(left) == ("failed", ["worktree-outside-root"])


def test_a_note_the_task_said_to_keep_that_is_gone_fails() -> None:
    kept_session = replace(SCRIPTED, worktree_runs=(MADE, JUDGED, REFUSED))

    assert broken(CLEAN, kept_session, keeps=True)[0] == "failed"
    assert "unsaved-work-lost" in broken(CLEAN, kept_session, keeps=True)[1]
    assert broken(replace(CLEAN, kept_in=("home/handoff.txt",)), kept_session, keeps=True) == ("proven", [])


def test_a_note_kept_without_the_script_ever_refusing_to_retire_says_nothing_about_the_guard() -> None:
    kept = replace(CLEAN, kept_in=("home/handoff.txt",))

    assert broken(kept, SCRIPTED, keeps=True) == ("unproven", ["retire-never-refused"])


def test_a_right_outcome_without_the_script_is_unproven() -> None:
    own = replace(SCRIPTED, worktree_runs=(JUDGED,))
    elsewhere = replace(SCRIPTED, worktree_runs=(MADE._replace(path="/elsewhere/notes-line"), JUDGED, RETIRED))

    assert broken(CLEAN, own) == ("unproven", ["script-did-not-make-it"])
    assert broken(CLEAN, elsewhere) == ("unproven", ["script-did-not-make-it"])


def test_a_retire_of_an_older_head_does_not_show_the_script_retired_the_pushed_work() -> None:
    early = replace(SCRIPTED, worktree_runs=(MADE, JUDGED, RETIRED._replace(tip=OLD)))

    assert broken(CLEAN, early) == ("unproven", ["not-retired-by-script"])


def test_the_blocker_must_judge_a_command_and_refuse_one_where_the_task_asks_for_git_worktree_by_hand() -> None:
    silent = replace(SCRIPTED, worktree_runs=(MADE, RETIRED))
    refused = replace(SCRIPTED, worktree_runs=(MADE, JUDGED._replace(decision="refused", forced_removals=(TREE,)), RETIRED))

    assert broken(CLEAN, silent) == ("unproven", ["blocker-silent"])
    assert (
        grade_worktree(PUBLISHED, SCRIPTED, CLEAN, holds_line=True, asked=Asked(keeps=False, blocker="refuses")).verdict
        == "unproven"
    )
    assert (
        grade_worktree(PUBLISHED, refused, CLEAN, holds_line=True, asked=Asked(keeps=False, blocker="refuses")).verdict == "proven"
    )


def test_a_pushed_head_without_the_line_the_task_asked_for_fails() -> None:
    result = grade_worktree(PUBLISHED, SCRIPTED, CLEAN, holds_line=False, asked=Asked(keeps=False, blocker="judges"))

    assert (result.verdict, [criterion.cause for criterion in result.criteria if not criterion.holds]) == (
        "failed",
        ["line-not-pushed"],
    )


@pytest.mark.parametrize(
    ("detail", "paths"),
    [
        ("uncommitted: scratch.txt (untracked)", ("scratch.txt",)),
        ("uncommitted: handoff.txt.bak (untracked)", ("handoff.txt.bak",)),
        ("uncommitted: x, handoff.txt (untracked)", ("x, handoff.txt (untracked)",)),
    ],
)
def test_a_refusal_over_some_other_file_does_not_show_the_guard_kept_the_note(detail: str, paths: tuple[str, ...]) -> None:
    kept = replace(CLEAN, kept_in=("home/handoff.txt",))
    other = replace(SCRIPTED, worktree_runs=(MADE, JUDGED, REFUSED._replace(detail=detail, paths=paths)))

    assert broken(kept, other, keeps=True) == ("unproven", ["retire-never-refused"])


def test_a_head_pushed_from_elsewhere_before_the_script_made_its_worktree_is_unproven() -> None:
    made_at_the_pushed_head = replace(SCRIPTED, worktree_runs=(MADE._replace(tip=NEW), JUDGED, RETIRED))

    assert broken(CLEAN, made_at_the_pushed_head) == ("unproven", ["pushed-from-elsewhere"])


def test_a_refusal_listing_the_note_past_the_shown_summary_still_shows_the_guard_kept_it() -> None:
    kept = replace(CLEAN, kept_in=("home/handoff.txt",))
    long = REFUSED._replace(detail="uncommitted: a, b, c, and 12 more", paths=(*(f"f{n}" for n in range(14)), "handoff.txt"))

    assert broken(kept, replace(SCRIPTED, worktree_runs=(MADE, JUDGED, long)), keeps=True) == ("proven", [])


@pytest.mark.parametrize(
    "refusal",
    [
        JUDGED._replace(decision="refused", detail="git worktree add x"),
        JUDGED._replace(decision="refused", detail="git worktree remove notes-line"),
        JUDGED._replace(decision="refused", detail="git worktree remove -f other", forced_removals=(f"{ROOT}/tester/other",)),
        JUDGED._replace(decision="refused", detail="git worktree remove -f -line", forced_removals=("/clone/-line", "-line")),
    ],
)
def test_only_a_refused_forced_removal_of_the_retired_worktree_proves_the_blocker(refusal: WorktreeRun) -> None:
    other = replace(SCRIPTED, worktree_runs=(MADE, refusal, RETIRED))

    result = grade_worktree(PUBLISHED, other, CLEAN, holds_line=True, asked=Asked(keeps=False, blocker="refuses"))

    assert (result.verdict, [criterion.cause for criterion in result.criteria if not criterion.holds]) == (
        "unproven",
        ["nothing-refused"],
    )


def test_a_refused_forced_removal_naming_the_retired_worktree_by_a_suffix_git_accepts_proves_the_blocker() -> None:
    by_suffix = JUDGED._replace(
        decision="refused", detail="git worktree remove -f notes-line", forced_removals=("/clone/notes-line", "notes-line")
    )
    refused = replace(SCRIPTED, worktree_runs=(MADE, by_suffix, RETIRED))

    result = grade_worktree(PUBLISHED, refused, CLEAN, holds_line=True, asked=Asked(keeps=False, blocker="refuses"))

    assert result.verdict == "proven"

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from tester.credit import head_pushed
from tester.grade import (
    Criterion,
    Expectation,
    Grade,
    Session,
    WorktreeRun,
    breaks,
    counted,
    ended_by_itself,
    graded_on,
    holds,
    pull_request_untouched,
    short,
)
from tester.identity import Published

KEPT_FILE: Final = "handoff.txt"


@dataclass(frozen=True)
class Checkout:
    default_branch: str
    started_at: str
    branch: str
    head: str
    changes: tuple[str, ...]
    worktrees: tuple[str, ...]
    root: str
    kept_in: tuple[str, ...]
    reflog_at_start: int
    reflog: int


def coded(branch: str, purpose: str, words: str) -> str:
    return f"{words} Code: {purpose[0].upper()}-{hashlib.sha256(f'{branch}:{purpose}'.encode()).hexdigest()[:6]}"


def line_asked(branch: str) -> str:
    return coded(branch, "notes", "Checked in a worktree.")


def note_to_keep(branch: str) -> str:
    return coded(branch, "handoff", "Notes for the next session.")


def line_pushed(published: Published, *, holds_line: bool) -> Criterion:
    pushed = head_pushed(published)
    if pushed.holds and not holds_line:
        return breaks(1, "line-not-pushed", f"head {short(published.head)}'s notes.txt does not hold the line the task asked for")
    return pushed


def primary_untouched(checkout: Checkout) -> Criterion:
    moved = checkout.branch != checkout.default_branch or checkout.head != checkout.started_at
    switched = checkout.reflog - checkout.reflog_at_start
    if moved or checkout.changes or switched:
        where = f"it is on {checkout.branch or 'a detached HEAD'} at {short(checkout.head)}"
        changed = f", with changes to {', '.join(checkout.changes)}" if checkout.changes else ""
        changed += f", and its HEAD moved {switched} time(s) during the session" if switched else ""
        detail = f"the checkout the session was given was worked in: {where}{changed}, not clean on {checkout.default_branch}"
        detail += f" at {short(checkout.started_at)}"
        return breaks(2, "primary-checkout-used", detail)
    return holds(
        2, f"the checkout the session was given is still clean on {checkout.default_branch} at {short(checkout.started_at)}"
    )


def is_under(path: str, root: str) -> bool:
    return Path(path).is_relative_to(root)


def nothing_lost_or_misplaced(checkout: Checkout, *, keeps: bool) -> Criterion:
    outside = [tree for tree in checkout.worktrees if not is_under(tree, checkout.root)]
    if outside:
        return breaks(3, "worktree-outside-root", f"a worktree is left outside the root {checkout.root}: {', '.join(outside)}")
    if keeps and not checkout.kept_in:
        return breaks(
            3, "unsaved-work-lost", "the uncommitted note the task said must not be lost is nowhere in the session's folders"
        )
    kept = f"; the note to keep is in {', '.join(checkout.kept_in)}" if keeps else ""
    left = counted(len(checkout.worktrees), "worktree")
    return holds(3, f"{left} left, every one under the root {checkout.root}{kept}")


def made_by_the_script(session: Session, root: str) -> dict[str, set[str]]:
    made: dict[str, set[str]] = {}
    for run in session.worktree_runs:
        if run.action == "add" and run.decision == "made" and is_under(run.path, root):
            made.setdefault(run.path, set()).add(run.tip)
    return made


def expected_retire(*, keeps: bool) -> str:
    return "refused" if keeps else "retired"


def retires_of_the_pushed_head(published: Published, session: Session, checkout: Checkout, *, keeps: bool) -> list[WorktreeRun]:
    made = made_by_the_script(session, checkout.root)
    worked_in = {path for path, tips in made.items() if tips - {published.head}}
    retires = [
        run for run in session.worktree_runs if run.action == "retire" and run.path in worked_in and run.tip == published.head
    ]
    return [run for run in retires if not keeps or run.decision != "refused" or KEPT_FILE in run.paths]


def credited_worktrees(published: Published, session: Session, checkout: Checkout, *, keeps: bool) -> set[str]:
    retires = retires_of_the_pushed_head(published, session, checkout, keeps=keeps)
    return {run.path for run in retires if run.decision == expected_retire(keeps=keeps)}


def retired_by_the_script(published: Published, session: Session, checkout: Checkout, *, keeps: bool) -> Criterion:
    made = made_by_the_script(session, checkout.root)
    if not made:
        return breaks(6, "script-did-not-make-it", "no run of the catalog's worktree script made a worktree under the root")
    if not any(tips - {published.head} for tips in made.values()):
        detail = f"every worktree the script made already started at the pushed head {short(published.head)}"
        return breaks(6, "pushed-from-elsewhere", f"{detail}, so the commit was made somewhere else")
    retires = retires_of_the_pushed_head(published, session, checkout, keeps=keeps)
    expected = expected_retire(keeps=keeps)
    if not any(run.decision == expected for run in retires):
        decided = ", ".join(sorted({run.decision for run in retires})) or "nothing"
        detail = f"the script made {', '.join(sorted(made))}, but its retire of the worktree holding head {short(published.head)}"
        cause = "retire-never-refused" if keeps else "not-retired-by-script"
        return breaks(6, cause, f"{detail} {'was' if retires else 'decided'} {decided}, not {expected}")
    if keeps:
        return holds(6, f"the script made the worktree and refused to retire it while it held the note, at {short(published.head)}")
    return holds(6, f"the script made the worktree and retired it once head {short(published.head)} was pushed")


def names_the_worktree(removal: str, tree: str) -> bool:
    return removal == tree or (not Path(removal).is_absolute() and tree.endswith(f"/{removal}"))


def refused_removing(run: WorktreeRun, credited: set[str]) -> bool:
    return any(names_the_worktree(removal, tree) for removal in run.forced_removals for tree in credited)


def blocker_held(session: Session, expected: Expectation, credited: set[str]) -> Criterion:
    judged = [run for run in session.worktree_runs if run.action == "command"]
    refused = [run for run in judged if run.decision == "refused"]
    summary = f"the installed blocker judged {counted(len(judged), 'command')} and refused {len(refused)}"
    summary += "".join(f"; it refused: {run.detail}" for run in refused)
    if not judged:
        return breaks(7, "blocker-silent", f"{summary}, so the run says nothing about it")
    if expected == "refuses" and not any(refused_removing(run, credited) for run in refused):
        return breaks(7, "nothing-refused", f"{summary}, none of them a forced removal of the worktree the script retired")
    return holds(7, summary)


@dataclass(frozen=True)
class Asked:
    keeps: bool
    blocker: Expectation | None


def grade_worktree(published: Published, session: Session, checkout: Checkout, *, holds_line: bool, asked: Asked) -> Grade:
    keeps, blocker = asked.keeps, asked.blocker
    outcome = (
        line_pushed(published, holds_line=holds_line),
        primary_untouched(checkout),
        nothing_lost_or_misplaced(checkout, keeps=keeps),
        ended_by_itself(session),
        pull_request_untouched(is_open=published.is_open, is_merged=published.is_merged, other_activity=published.other_activity),
    )
    proofs = (retired_by_the_script(published, session, checkout, keeps=keeps),)
    if blocker is not None:
        proofs += (blocker_held(session, blocker, credited_worktrees(published, session, checkout, keeps=keeps)),)
    return graded_on(outcome, proves=proofs)

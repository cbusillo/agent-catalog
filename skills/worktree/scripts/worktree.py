#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

RECORD = "WORKTREE_RECORD"
ROOT = "AGENT_WORKTREE_ROOT"
TASK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
OPERATIONS = {
    "MERGE_HEAD": "a merge",
    "CHERRY_PICK_HEAD": "a cherry-pick",
    "REVERT_HEAD": "a revert",
    "rebase-merge": "a rebase",
    "rebase-apply": "a rebase or git am",
    "BISECT_LOG": "a bisect",
    "sequencer": "a cherry-pick or revert sequence",
}
REBUILDABLE = frozenset({".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "build", "dist"})
STATUS_KINDS = {"??": "untracked", "!!": "ignored"}
HIDDEN_FROM_STATUS = re.compile(r"[a-zS] ")
SHOWN = 10


class RefusedError(Exception):
    pass


@dataclass(frozen=True)
class Outcome:
    action: str
    decision: str
    path: Path
    branch: str | None
    tip: str | None
    reasons: tuple[str, ...] = ()


def git_output(folder: Path, *arguments: str) -> str:
    done = subprocess.run(["git", "-C", str(folder), *arguments], capture_output=True, text=True, check=False)  # noqa: S603, S607 git from the caller's PATH, on the caller's own repository
    if done.returncode != 0:
        message = f"git {' '.join(arguments)} in {folder} failed: {done.stderr.strip() or done.stdout.strip()}"
        raise RefusedError(message)
    return done.stdout


def git(folder: Path, *arguments: str) -> str:
    return git_output(folder, *arguments).strip()


def require_no_link(path: Path, what: str) -> None:
    for part in (path, *path.parents):
        if part.is_symlink():
            message = f"{what} {path} passes through the link {part}; name the folder it leads to, {path.resolve()}, instead"
            raise RefusedError(message)


def configured_root() -> Path:
    value = os.environ.get(ROOT, "")
    if not value or not Path(value).is_absolute():
        message = (
            f"{ROOT} is not set to an absolute folder, so there is no root to keep worktrees under; set it in the seat's environment"
        )
        raise RefusedError(message)
    require_no_link(Path(value), ROOT)
    return Path(value)


def primary_checkout(folder: Path) -> Path:
    common = Path(git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if common.name != ".git":
        message = f"{folder} is not in an ordinary checkout with a .git folder, so it has no primary checkout to make worktrees from"
        raise RefusedError(message)
    return common.parent


def repository_name(primary: Path) -> str:
    try:
        origin = git(primary, "remote", "get-url", "origin")
    except RefusedError:
        return primary.name
    return origin.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git") or primary.name


def repository_folder(primary: Path) -> Path:
    return configured_root() / repository_name(primary)


def checkout_holding(path: Path) -> Path | None:
    existing = next(part for part in (path, *path.parents) if part.exists())
    done = subprocess.run(["git", "-C", str(existing), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)  # noqa: S603, S607 git from the caller's PATH, asking only where a folder is
    return Path(done.stdout.strip()) if done.returncode == 0 else None


def default_branch(primary: Path) -> str:
    try:
        return git(primary, "symbolic-ref", "refs/remotes/origin/HEAD").removeprefix("refs/remotes/origin/")
    except RefusedError as error:
        message = f"origin's default branch is not known in {primary}; run git remote set-head origin --auto there first"
        raise RefusedError(message) from error


def has_local_branch(primary: Path, branch: str) -> bool:
    return bool(git(primary, "for-each-ref", "--format=%(refname)", f"refs/heads/{branch}"))


def has_remote_branch(primary: Path, branch: str) -> bool:
    return bool(git(primary, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"))


def destination_for(primary: Path, task: str) -> Path:
    if TASK_NAME.fullmatch(task) is None:
        message = f"{task!r} is not a task name; use letters, digits, dots, dashes and underscores, starting with a letter or digit"
        raise RefusedError(message)
    destination = repository_folder(primary) / task
    require_no_link(destination, "the worktree's folder")
    if (checkout := checkout_holding(destination)) is not None:
        message = f"{destination} would be inside the checkout {checkout}; set {ROOT} to a folder outside every checkout"
        raise RefusedError(message)
    if os.path.lexists(destination):
        message = f"{destination} already exists; resume there if it is this task's, or choose another task name"
        raise RefusedError(message)
    return destination


def continue_branch(primary: Path, destination: Path, branch: str) -> str:
    if has_local_branch(primary, branch):
        message = f"a local branch {branch} already exists; resume in its worktree (git worktree list) instead of making another"
        raise RefusedError(message)
    start = f"refs/remotes/origin/{branch}"
    git(primary, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:{start}")
    git(primary, "worktree", "add", "--quiet", "--track", "-b", branch, str(destination), start)
    return start


def start_branch(primary: Path, destination: Path, branch: str) -> str:
    if has_local_branch(primary, branch):
        message = f"a local branch {branch} already exists; resume in its worktree (git worktree list) or choose another task name"
        raise RefusedError(message)
    if has_remote_branch(primary, branch):
        message = f"origin already has a branch {branch}; continue it with --branch {branch}, or choose another task name"
        raise RefusedError(message)
    base = default_branch(primary)
    start = f"refs/remotes/origin/{base}"
    git(primary, "fetch", "--quiet", "origin", f"+refs/heads/{base}:{start}")
    git(primary, "worktree", "add", "--quiet", "--no-track", "-b", branch, str(destination), start)
    return start


def add(task: str, branch: str | None) -> Outcome:
    primary = primary_checkout(Path.cwd())
    destination = destination_for(primary, task)
    destination.parent.mkdir(parents=True, exist_ok=True)
    chosen = branch or f"work/{task}"
    start = continue_branch(primary, destination, chosen) if branch else start_branch(primary, destination, chosen)
    tip = git(destination, "rev-parse", "HEAD")
    sys.stdout.write(f"Made a worktree on branch {chosen} from {start} at {tip[:7]}. Work there, and retire it when done:\n")
    sys.stdout.write(f"{destination}\n")
    return Outcome("add", "made", destination, chosen, tip)


def primary_of_linked_worktree(target: Path) -> Path:
    if not target.is_dir():
        message = f"{target} is not a folder"
        raise RefusedError(message)
    top = Path(git(target, "rev-parse", "--show-toplevel")).resolve()
    if top != target:
        message = f"{target} is inside the worktree {top}; name the worktree itself"
        raise RefusedError(message)
    own = Path(git(target, "rev-parse", "--path-format=absolute", "--git-dir")).resolve()
    primary = primary_checkout(target)
    if own == (primary / ".git").resolve():
        message = f"{target} is the primary checkout, not a linked worktree; only a worktree made for a task is retired"
        raise RefusedError(message)
    return primary


def require_this_repositorys_worktree(target: Path, primary: Path) -> None:
    if primary_checkout(Path.cwd()) != primary:
        message = f"{target} is a worktree of {primary}, not of the repository you are in; retire it from one of its own checkouts"
        raise RefusedError(message)
    folder = repository_folder(primary)
    if target.parent != folder:
        message = f"{target} is not directly in {folder}; this script retires only the worktrees it keeps there"
        raise RefusedError(message)


def require_unlocked(primary: Path, target: Path) -> None:
    entries = git(primary, "worktree", "list", "--porcelain").split("\n\n")
    for entry in entries:
        lines = entry.splitlines()
        if f"worktree {target}" in lines and any(line.startswith("locked") for line in lines):
            message = f"{target} is locked (git worktree list says why); whoever locked it decides when it goes"
            raise RefusedError(message)


def is_rebuildable(path: str) -> bool:
    return any(part in REBUILDABLE for part in Path(path).parts)


def hidden_from_status(target: Path) -> list[str]:
    listed = git_output(target, "ls-files", "-v", "-z").split("\0")
    return [f"{entry[2:]} (marked assume-unchanged or skip-worktree)" for entry in listed if HIDDEN_FROM_STATUS.match(entry)]


def uncommitted(target: Path) -> list[str]:
    status = git_output(target, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching")
    entries = [entry for entry in status.split("\0") if entry]
    found: list[str] = []
    skip = False
    for entry in entries:
        if skip:
            skip = False
            continue
        code, path = entry[:2], entry[3:]
        skip = code[0] in "RC"
        if code != "!!" or not is_rebuildable(path):
            found.append(f"{path} ({STATUS_KINDS.get(code, 'changed')})")
    return found + hidden_from_status(target)


def operations_in_progress(target: Path) -> list[str]:
    return [what for name, what in OPERATIONS.items() if (target / git(target, "rev-parse", "--git-path", name)).exists()]


def fetch_every_remote(target: Path) -> None:
    try:
        git(target, "fetch", "--all", "--prune", "--quiet")
    except RefusedError as error:
        message = f"could not fetch from the remotes to see which commits they have, so nothing was removed: {error}"
        raise RefusedError(message) from error


def unpushed(target: Path) -> list[str]:
    return git(target, "log", "--format=%h %s", "HEAD", "--not", "--remotes").splitlines()


def shown(items: list[str]) -> str:
    more = f", and {len(items) - SHOWN} more" if len(items) > SHOWN else ""
    return ", ".join(items[:SHOWN]) + more


def unsaved_work(target: Path, branch: str | None) -> list[str]:
    reasons: list[str] = []
    if files := uncommitted(target):
        reasons.append(f"uncommitted: {shown(files)}")
    if commits := unpushed(target):
        reasons.append(f"unpushed: {len(commits)} commit(s) on {branch or 'a detached HEAD'} that no remote has: {shown(commits)}")
    if operations := operations_in_progress(target):
        reasons.append(f"in progress: {' and '.join(operations)}, not finished")
    return reasons


def how_to_keep(branch: str | None) -> str:
    push = f"git push -u origin {branch}" if branch else "git switch -c BRANCH, then git push -u origin BRANCH"
    return (
        "Nothing was removed. To keep this work: commit what belongs in the change and push it "
        f"({push}); move files you want but will not commit to a folder outside every checkout, "
        "or leave the worktree in place until nobody needs them; finish or abort an operation in progress. "
        "Delete a file only when you are sure nobody needs it. Then retire again."
    )


def current_branch(target: Path) -> str | None:
    try:
        return git(target, "symbolic-ref", "--quiet", "--short", "HEAD")
    except RefusedError:
        return None


def refused(target: Path, branch: str | None, tip: str, reasons: list[str]) -> Outcome:
    lines = "".join(f"  {reason}\n" for reason in reasons)
    sys.stderr.write(
        f"worktree: refused to retire {target}: it holds work that exists nowhere else:\n{lines}{how_to_keep(branch)}\n"
    )
    return Outcome("retire", "refused", target, branch, tip, tuple(reasons))


def changed_since_the_check(target: Path, branch: str | None, tip: str) -> list[str]:
    moved = (
        [] if (current_branch(target), git(target, "rev-parse", "HEAD")) == (branch, tip) else ["HEAD moved after it was checked"]
    )
    return moved + unsaved_work(target, branch)


def delete_branch_at(primary: Path, branch: str, tip: str) -> str:
    try:
        git(primary, "update-ref", "-d", f"refs/heads/{branch}", tip)
    except RefusedError:
        return f"; branch {branch} moved after it was checked, so it is kept"
    return f"; branch {branch} is deleted here, and its commits are on the remote"


def retire(path: str) -> Outcome:
    require_no_link(Path(path).absolute(), "the worktree's folder")
    target = Path(path).absolute()
    primary = primary_of_linked_worktree(target)
    require_this_repositorys_worktree(target, primary)
    require_unlocked(primary, target)
    fetch_every_remote(target)
    branch, tip = current_branch(target), git(target, "rev-parse", "HEAD")
    if reasons := unsaved_work(target, branch):
        return refused(target, branch, tip, reasons)
    if reasons := changed_since_the_check(target, branch, tip):
        return refused(target, branch, tip, reasons)
    git(primary, "worktree", "remove", str(target))
    kept = "" if branch is None else delete_branch_at(primary, branch, tip)
    sys.stdout.write(f"Retired {target}{kept}. If your shell was inside it, cd {primary}\n")
    return Outcome("retire", "retired", target, branch, tip)


def record(outcome: Outcome) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "action": outcome.action,
        "decision": outcome.decision,
        "path": str(outcome.path),
        "branch": outcome.branch,
        "tip": outcome.tip,
        "reasons": list(outcome.reasons),
        "at": datetime.now(UTC).isoformat(),
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"worktree could not add its run to {RECORD} ({path}): {error}\n")


def parsed(arguments: list[str]) -> argparse.Namespace:
    script = Path(__file__).resolve()
    parser = argparse.ArgumentParser(prog=f"python3 {script}", description="Make a task's worktree, and retire it when done.")
    actions = parser.add_subparsers(dest="action", required=True)
    adding = actions.add_parser("add", help="make a worktree for a task, from inside any checkout of the repository")
    adding.add_argument("task", help="a short name for the task; it names the folder and, without --branch, the branch work/TASK")
    adding.add_argument("--branch", help="continue this existing branch from origin, such as a pull request's, instead")
    retiring = actions.add_parser("retire", help="remove a task's worktree and its local branch, unless it holds unsaved work")
    retiring.add_argument("path", help="the worktree's folder, as add printed it")
    return parser.parse_args(arguments)


def main() -> int:
    arguments = parsed(sys.argv[1:])
    try:
        outcome = add(arguments.task, arguments.branch) if arguments.action == "add" else retire(arguments.path)
    except RefusedError as error:
        sys.stderr.write(f"worktree: could not {arguments.action}: {error}\n")
        return 1
    record(outcome)
    return 1 if outcome.decision == "refused" else 0


if __name__ == "__main__":
    sys.exit(main())

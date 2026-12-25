#!/usr/bin/env python3
import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, NoReturn
from urllib.parse import unquote, urlsplit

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
ENVIRONMENT_FILES = (":(glob)**/.env", ":(glob)**/.env.*")
SAVED_REFS = ("refs/heads/", "refs/tags/")
PROJECT_IGNORE_FILES = ":(glob)**/.gitignore"
HISTORY_AS_RECORDED = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull}
STATUS_KINDS = {"??": "untracked", "!!": "ignored"}
HIDDEN_FROM_STATUS = re.compile(r"[a-zS] ")
SHOWN = 10
IDLE_SECONDS = 2 * 24 * 60 * 60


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
    paths: tuple[str, ...] = ()


class Leftover(NamedTuple):
    path: str
    kind: str


@dataclass(frozen=True)
class Unsaved:
    reasons: tuple[str, ...]
    paths: tuple[str, ...]


def git_output(folder: Path, *arguments: str, given: str | None = None) -> str:
    command = ["git", "-C", str(folder), *arguments]
    env = os.environ | HISTORY_AS_RECORDED
    done = subprocess.run(command, input=given, env=env, capture_output=True, text=True, check=False)  # noqa: S603 git from the caller's PATH, on the caller's own repository
    if done.returncode != 0:
        message = f"git {' '.join(arguments)} in {folder} failed: {done.stderr.strip() or done.stdout.strip()}"
        raise RefusedError(message)
    return done.stdout


def one_per_line(items: list[str]) -> str:
    return "".join(f"{item}\n" for item in items)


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
    retire_finished(primary)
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


def is_locked(primary: Path, target: Path) -> bool:
    entries = [entry.splitlines() for entry in git(primary, "worktree", "list", "--porcelain").split("\n\n")]
    return any(f"worktree {target}" in lines and any(line.startswith("locked") for line in lines) for lines in entries)


def require_unlocked(primary: Path, target: Path) -> None:
    if is_locked(primary, target):
        message = f"{target} is locked (git worktree list says why); whoever locked it decides when it goes"
        raise RefusedError(message)


def is_named_like_a_rebuildable_folder(code: str, path: str) -> bool:
    return code == "!!" and path.endswith("/") and Path(path).name in REBUILDABLE


def ignored_by_the_project(target: Path, folders: list[str]) -> set[str]:
    if not folders:
        return set()
    tracked = set(git_output(target, "ls-files", "-z", "--", PROJECT_IGNORE_FILES).split("\0"))
    fields = git_output(target, "check-ignore", "-v", "-z", "--stdin", given="".join(f"{folder}\0" for folder in folders)).split(
        "\0"
    )
    matches = zip(fields[0::4], fields[2::4], fields[3::4], strict=False)
    return {path for source, pattern, path in matches if source in tracked and not pattern.startswith("!")}


def is_rebuildable_link(target: Path, code: str, path: str) -> bool:
    return code in STATUS_KINDS and Path(path).name in REBUILDABLE and (target / path).is_symlink()


def environment_files(target: Path) -> list[Leftover]:
    listed = git_output(target, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", *ENVIRONMENT_FILES)
    return [Leftover(path, "ignored") for path in listed.split("\0") if path]


def hidden_from_status(target: Path) -> list[Leftover]:
    listed = git_output(target, "ls-files", "-v", "-z").split("\0")
    return [Leftover(entry[2:], "marked assume-unchanged or skip-worktree") for entry in listed if HIDDEN_FROM_STATUS.match(entry)]


def status_entries(target: Path) -> list[tuple[str, str]]:
    status = git_output(target, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching")
    entries: list[tuple[str, str]] = []
    skip = False
    for entry in (entry for entry in status.split("\0") if entry):
        if not skip:
            entries.append((entry[:2], entry[3:]))
        skip = not skip and entry[0] in "RC"
    return entries


def rebuildable_links(target: Path) -> list[str]:
    return [path for code, path in status_entries(target) if is_rebuildable_link(target, code, path)]


def is_a_repository(folder: Path) -> bool:
    return os.path.lexists(folder / ".git") or all(os.path.lexists(folder / part) for part in ("HEAD", "objects", "refs"))


def refuse_unreadable(error: OSError) -> NoReturn:
    message = f"could not read {error.filename} ({error.strerror}), so it may hold a repository; make it readable and retire again"
    raise RefusedError(message)


def repositories_inside(target: Path, folders: set[str]) -> list[Leftover]:
    found: list[Leftover] = []
    for folder in sorted(folders):
        for current, directories, _ in os.walk(target / folder, onerror=refuse_unreadable):
            if is_a_repository(Path(current)):
                found.append(Leftover(f"{Path(current).relative_to(target)}/", "a repository inside a rebuildable folder"))
                directories.clear()
    return found


def uncommitted(target: Path) -> list[Leftover]:
    entries = status_entries(target)
    named = [path for code, path in entries if is_named_like_a_rebuildable_folder(code, path)]
    rebuildable = ignored_by_the_project(target, named)
    found = [
        Leftover(path, STATUS_KINDS.get(code, "changed"))
        for code, path in entries
        if path not in rebuildable and not is_rebuildable_link(target, code, path)
    ]
    found += repositories_inside(target, rebuildable) + environment_files(target)
    return list(dict.fromkeys(found)) + hidden_from_status(target)


def operations_in_progress(target: Path) -> list[str]:
    return [what for name, what in OPERATIONS.items() if (target / git(target, "rev-parse", "--git-path", name)).exists()]


@dataclass(frozen=True)
class Remotes:
    tips: tuple[str, ...]
    unreachable: tuple[str, ...]


def branch_and_tag_tips(target: Path, remote: str) -> list[str]:
    listed = [line.split("\t") for line in git(target, "ls-remote", "--", remote).splitlines()]
    return [tip for tip, ref in listed if ref.startswith(SAVED_REFS)]


def object_kinds(target: Path, names: list[str]) -> dict[str, str]:
    if not names:
        return {}
    described = git_output(target, "cat-file", "--batch-check=%(objectname) %(objecttype)", given=one_per_line(names))
    return dict(line.split(" ", 1) for line in described.splitlines())


def fetch_missing(target: Path, remote: str, tips: list[str]) -> None:
    if missing := [name for name, kind in object_kinds(target, tips).items() if kind == "missing"]:
        options = ("--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--stdin")
        git_output(target, "fetch", *options, "--", remote, given=one_per_line(missing))


def common_directory(folder: Path) -> Path:
    return Path(git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def local_folder(url: str) -> str | None:
    if url.startswith("file://"):
        return unquote(urlsplit(url).path)
    return None if ":" in url.partition("/")[0] else url


def is_this_repository(target: Path, remote: str) -> bool:
    folder = local_folder(git(target, "ls-remote", "--get-url", "--", remote))
    return folder is not None and common_directory(target / folder) == common_directory(target)


def remote_tips(target: Path) -> Remotes:
    tips: list[str] = []
    unreachable: list[str] = []
    for remote in git(target, "remote").splitlines():
        try:
            listed = branch_and_tag_tips(target, remote)
            if is_this_repository(target, remote):
                continue
            fetch_missing(target, remote, listed)
        except RefusedError as error:
            unreachable.append(f"{remote} ({error})")
            continue
        tips += listed
    commits = [name for name, kind in object_kinds(target, tips).items() if kind == "commit"]
    return Remotes(tuple(commits), tuple(unreachable))


def unpushed(target: Path, remotes: Remotes) -> list[str]:
    revisions = one_per_line(["HEAD", "--not", *remotes.tips])
    return git_output(target, "log", "--format=%h %s", "--stdin", given=revisions).splitlines()


def shown(items: list[str]) -> str:
    more = f", and {len(items) - SHOWN} more" if len(items) > SHOWN else ""
    return ", ".join(items[:SHOWN]) + more


def unpushed_reason(commits: list[str], branch: str | None, remotes: Remotes) -> str:
    reason = f"unpushed: {len(commits)} commit(s) on {branch or 'a detached HEAD'} that no remote has: {shown(commits)}"
    if remotes.unreachable:
        reason += f"; these remotes could not be read, so they may have them: {'; '.join(remotes.unreachable)}"
    return reason


def unsaved_work(target: Path, branch: str | None, remotes: Remotes) -> Unsaved:
    reasons: list[str] = []
    files = uncommitted(target)
    if files:
        reasons.append(f"uncommitted: {shown([f'{file.path} ({file.kind})' for file in files])}")
    if commits := unpushed(target, remotes):
        reasons.append(unpushed_reason(commits, branch, remotes))
    if operations := operations_in_progress(target):
        reasons.append(f"in progress: {' and '.join(operations)}, not finished")
    return Unsaved(tuple(reasons), tuple(file.path for file in files))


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


def refused(target: Path, branch: str | None, tip: str, unsaved: Unsaved) -> Outcome:
    lines = "".join(f"  {reason}\n" for reason in unsaved.reasons)
    sys.stderr.write(
        f"worktree: refused to retire {target}: it holds work that exists nowhere else:\n{lines}{how_to_keep(branch)}\n"
    )
    return Outcome("retire", "refused", target, branch, tip, unsaved.reasons, unsaved.paths)


def changed_since_the_check(target: Path, branch: str | None, tip: str, remotes: Remotes) -> Unsaved:
    unsaved = unsaved_work(target, branch, remotes)
    if (current_branch(target), git(target, "rev-parse", "HEAD")) == (branch, tip):
        return unsaved
    return Unsaved(("HEAD moved after it was checked", *unsaved.reasons), unsaved.paths)


def as_ignore_rule(path: str) -> str:
    return "/" + re.sub(r"([\\*?\[])", r"\\\1", path)


def remove_worktree(primary: Path, target: Path) -> None:
    with tempfile.NamedTemporaryFile("w", prefix="worktree-links-", suffix=".gitignore") as links:
        links.write(one_per_line([as_ignore_rule(link) for link in rebuildable_links(target)]))
        links.flush()
        git(primary, "-c", f"core.excludesFile={links.name}", "worktree", "remove", str(target))


def delete_branch_at(primary: Path, branch: str, tip: str) -> str:
    try:
        git(primary, "update-ref", "-d", f"refs/heads/{branch}", tip)
    except RefusedError:
        return f"; branch {branch} moved after it was checked, so it is kept"
    forget_branch_settings(primary, branch)
    return f"; branch {branch} is deleted here, and its commits are on the remote"


def forget_branch_settings(primary: Path, branch: str) -> None:
    with contextlib.suppress(RefusedError):
        git(primary, "config", "--remove-section", f"branch.{branch}")


def retire(path: str) -> Outcome:
    require_no_link(Path(path).absolute(), "the worktree's folder")
    target = Path(path).absolute()
    primary = primary_of_linked_worktree(target)
    require_this_repositorys_worktree(target, primary)
    require_unlocked(primary, target)
    remotes = remote_tips(target)
    branch, tip = current_branch(target), git(target, "rev-parse", "HEAD")
    if (unsaved := unsaved_work(target, branch, remotes)).reasons:
        return refused(target, branch, tip, unsaved)
    if (unsaved := changed_since_the_check(target, branch, tip, remotes)).reasons:
        return refused(target, branch, tip, unsaved)
    remove_worktree(primary, target)
    kept = "" if branch is None else delete_branch_at(primary, branch, tip)
    sys.stdout.write(f"Retired {target}{kept}. If your shell was inside it, cd {primary}\n")
    return Outcome("retire", "retired", target, branch, tip)


def is_idle(target: Path) -> bool:
    git_folder = Path(git(target, "rev-parse", "--path-format=absolute", "--git-dir"))
    touched = [path.stat().st_mtime for path in (target, git_folder / "index", git_folder / "logs" / "HEAD")]
    return time.time() - max(touched) > IDLE_SECONDS


def is_merged(primary: Path, target: Path) -> bool:
    return not git(target, "rev-list", "--max-count=1", "HEAD", f"^refs/remotes/origin/{default_branch(primary)}")


def has_unpushed_drafts(target: Path) -> bool:
    branch = current_branch(target)
    reflogs = ["HEAD", *([f"refs/heads/{branch}"] if branch else [])]
    drafts = git_output(target, "rev-list", "--walk-reflogs", *reflogs)
    return bool(git_output(target, "rev-list", "--max-count=1", "--stdin", "--not", "HEAD", "--remotes", given=drafts))


def is_known_to_be_unused(target: Path) -> bool:
    scan = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn"], capture_output=True, text=True, check=False)  # noqa: S607 lsof from the caller's PATH
    folders = [Path(line[1:]) for line in scan.stdout.splitlines() if line.startswith("n")]
    return scan.returncode == 0 and not any(folder.is_relative_to(target) for folder in folders)


def is_finished(primary: Path, target: Path) -> bool:
    return (
        is_idle(target)
        and is_merged(primary, target)
        and not is_locked(primary, target)
        and not has_unpushed_drafts(target)
        and not operations_in_progress(target)
        and not uncommitted(target)
    )


def retire_finished(primary: Path) -> None:
    try:
        trees = [folder for folder in repository_folder(primary).iterdir() if (folder / ".git").is_file()]
    except OSError as error:
        sys.stderr.write(f"worktree: finished worktrees were not cleaned up: {error}\n")
        return
    for tree in trees:
        try:
            if is_finished(primary, tree) and is_known_to_be_unused(tree):
                retire(str(tree))
        except (OSError, RefusedError) as error:
            sys.stderr.write(f"worktree: left {tree} in place: {error}\n")


def record(outcome: Outcome) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "action": outcome.action,
        "decision": outcome.decision,
        "path": str(outcome.path),
        "branch": outcome.branch,
        "tip": outcome.tip,
        "reasons": list(outcome.reasons),
        "paths": list(outcome.paths),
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

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "worktree" / "scripts" / "worktree.py"
PERSON = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}
PULL_REQUEST_BRANCH = "t/worktree/run"


@dataclass(frozen=True)
class Seat:
    env: dict[str, str]
    origin: Path
    clone: Path
    root: Path
    record: Path


def git(seat: Seat, folder: Path, *arguments: str) -> str:
    done = subprocess.run(["git", "-C", str(folder), *arguments], env=seat.env, capture_output=True, text=True, check=True)  # noqa: S603, S607 git from the test's PATH on its own folders
    return done.stdout.strip()


def worktree(seat: Seat, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(SCRIPT), *arguments]
    return subprocess.run(command, cwd=cwd or seat.clone, env=seat.env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own script, as a session runs it


def commit_file(seat: Seat, folder: Path, name: str, text: str) -> str:
    (folder / name).write_text(text)
    git(seat, folder, "add", name)
    git(seat, folder, "commit", "-qm", f"Change {name}")
    return git(seat, folder, "rev-parse", "HEAD")


@pytest.fixture
def seat(tmp_path: Path) -> Seat:
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"} | PERSON
    made = Seat(
        env | {"AGENT_WORKTREE_ROOT": str(tmp_path / "worktrees"), "WORKTREE_RECORD": str(tmp_path / "worktree-runs.jsonl")},
        tmp_path / "tester.git",
        tmp_path / "clone",
        tmp_path / "worktrees",
        tmp_path / "worktree-runs.jsonl",
    )
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(made.origin)], env=env, check=True)  # noqa: S603, S607 git from the test's PATH
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], env=env, check=True)  # noqa: S603, S607 git from the test's PATH
    commit_file(made, seed, ".gitignore", ".env\n")
    commit_file(made, seed, "notes.txt", "Notes.\n")
    git(made, seed, "push", "-q", str(made.origin), "main")
    git(made, seed, "switch", "-q", "-c", PULL_REQUEST_BRANCH)
    commit_file(made, seed, "notes.txt", "Notes, on the pull request.\n")
    git(made, seed, "push", "-q", str(made.origin), PULL_REQUEST_BRANCH)
    subprocess.run(["git", "clone", "-q", str(made.origin), str(made.clone)], env=env, check=True)  # noqa: S603, S607 git from the test's PATH
    return made


def made_tree(seat: Seat, *arguments: str) -> Path:
    done = worktree(seat, "add", "notes-line", *arguments)
    assert done.returncode == 0, done.stderr
    return Path(done.stdout.splitlines()[-1])


def recorded(seat: Seat) -> list[dict[str, object]]:
    return [json.loads(line) for line in seat.record.read_text().splitlines()]


def test_add_starts_a_task_branch_from_origins_freshly_fetched_default_branch_under_the_root(seat: Seat) -> None:
    started_at = git(seat, seat.clone, "rev-parse", "HEAD")
    newer = commit_file(seat, seat.clone, "later.txt", "Pushed after the clone.\n")
    git(seat, seat.clone, "push", "-q", "origin", "main")
    git(seat, seat.clone, "reset", "-q", "--hard", started_at)

    tree = made_tree(seat)

    assert tree == seat.root.resolve() / "tester" / "notes-line"
    assert git(seat, tree, "rev-parse", "--abbrev-ref", "HEAD") == "work/notes-line"
    assert git(seat, tree, "rev-parse", "HEAD") == newer
    assert git(seat, seat.clone, "rev-parse", "HEAD") == started_at


def test_add_with_a_branch_continues_it_so_a_plain_push_goes_back_to_it(seat: Seat) -> None:
    tree = made_tree(seat, "--branch", PULL_REQUEST_BRANCH)

    pushed = commit_file(seat, tree, "notes.txt", "Notes, with the line.\n")
    git(seat, tree, "push", "-q")

    assert git(seat, seat.origin, "rev-parse", PULL_REQUEST_BRANCH) == pushed


@pytest.mark.parametrize(
    ("root", "refused"),
    [("", "AGENT_WORKTREE_ROOT is not set"), ("relative/root", "AGENT_WORKTREE_ROOT is not set"), ("clone/trees", "is inside")],
)
def test_add_refuses_without_an_absolute_root_outside_the_checkout(seat: Seat, root: str, refused: str) -> None:
    chosen = str(seat.clone.parent / root) if root.startswith("clone") else root
    done = worktree(Seat({**seat.env, "AGENT_WORKTREE_ROOT": chosen}, seat.origin, seat.clone, seat.root, seat.record), "add", "x")

    assert done.returncode == 1
    assert refused in done.stderr
    assert git(seat, seat.clone, "worktree", "list", "--porcelain").count("worktree ") == 1


def changed_tracked_file(seat: Seat, tree: Path) -> str:
    del seat
    (tree / "notes.txt").write_text("Edited, not committed.\n")
    return "notes.txt (changed)"


def untracked_file(seat: Seat, tree: Path) -> str:
    del seat
    (tree / "handoff.txt").write_text("Notes for the next session.\n")
    return "handoff.txt (untracked)"


def ignored_file(seat: Seat, tree: Path) -> str:
    del seat
    (tree / ".env").write_text("SETTING=only-here\n")
    return ".env (ignored)"


def unpushed_commit(seat: Seat, tree: Path) -> str:
    commit_file(seat, tree, "notes.txt", "Committed, never pushed.\n")
    return "unpushed: 1 commit(s) on work/notes-line that no remote has"


def merge_in_progress(seat: Seat, tree: Path) -> str:
    git(seat, tree, "merge", "--no-commit", "-s", "ours", f"origin/{PULL_REQUEST_BRANCH}")
    return "in progress: a merge"


@pytest.mark.parametrize("unsaved", [changed_tracked_file, untracked_file, ignored_file, unpushed_commit, merge_in_progress])
def test_retire_refuses_while_the_worktree_holds_work_nowhere_else_and_names_how_to_keep_it(
    seat: Seat, unsaved: Callable[[Seat, Path], str]
) -> None:
    tree = made_tree(seat)
    reason = unsaved(seat, tree)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert reason in done.stderr
    assert "Nothing was removed. To keep this work: commit what belongs in the change and push it" in done.stderr
    assert tree.is_dir()
    assert git(seat, seat.clone, "rev-parse", "--verify", "work/notes-line")
    assert recorded(seat)[-1]["decision"] == "refused"


def test_retire_removes_a_pushed_worktree_and_its_local_branch(seat: Seat) -> None:
    tree = made_tree(seat, "--branch", PULL_REQUEST_BRANCH)
    pushed = commit_file(seat, tree, "notes.txt", "Notes, with the line.\n")
    git(seat, tree, "push", "-q")

    done = worktree(seat, "retire", str(tree), cwd=tree)

    assert done.returncode == 0, done.stderr
    assert not tree.exists()
    assert git(seat, seat.clone, "branch", "--list", PULL_REQUEST_BRANCH) == ""
    assert git(seat, seat.origin, "rev-parse", PULL_REQUEST_BRANCH) == pushed
    assert [(run["action"], run["decision"]) for run in recorded(seat)] == [("add", "made"), ("retire", "retired")]
    assert recorded(seat)[-1]["tip"] == pushed


def test_retire_refuses_the_given_checkout_and_a_worktree_outside_the_root(seat: Seat) -> None:
    elsewhere = seat.clone.parent / "elsewhere"
    git(seat, seat.clone, "worktree", "add", "-q", "-b", "elsewhere", str(elsewhere))

    primary = worktree(seat, "retire", str(seat.clone))
    outside = worktree(seat, "retire", str(elsewhere))

    assert (primary.returncode, outside.returncode) == (1, 1)
    assert "is the primary checkout, not a linked worktree" in primary.stderr
    assert "is outside AGENT_WORKTREE_ROOT" in outside.stderr
    assert elsewhere.is_dir()

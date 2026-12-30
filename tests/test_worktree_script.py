import importlib.util
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType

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
    commit_file(made, seed, ".gitignore", ".env\n.venv/\n__pycache__/\nbuild/\n*.o\n")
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
    [
        ("", "AGENT_WORKTREE_ROOT is not set"),
        ("relative/root", "AGENT_WORKTREE_ROOT is not set"),
        ("clone/trees", "would be inside the checkout"),
    ],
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


def assume_unchanged_edit(seat: Seat, tree: Path) -> str:
    git(seat, tree, "update-index", "--assume-unchanged", "notes.txt")
    (tree / "notes.txt").write_text("Edited where git status does not look.\n")
    return "notes.txt (marked assume-unchanged or skip-worktree)"


def skip_worktree_edit(seat: Seat, tree: Path) -> str:
    git(seat, tree, "update-index", "--skip-worktree", "notes.txt")
    (tree / "notes.txt").write_text("Edited where git status does not look.\n")
    return "notes.txt (marked assume-unchanged or skip-worktree)"


def bisect_in_progress(seat: Seat, tree: Path) -> str:
    git(seat, tree, "bisect", "start")
    return "in progress: a bisect"


def sequence_in_progress(seat: Seat, tree: Path) -> str:
    (tree / git(seat, tree, "rev-parse", "--git-path", "sequencer")).mkdir()
    return "in progress: a cherry-pick or revert sequence"


@pytest.mark.parametrize(
    "unsaved",
    [
        changed_tracked_file,
        untracked_file,
        ignored_file,
        unpushed_commit,
        merge_in_progress,
        assume_unchanged_edit,
        skip_worktree_edit,
        bisect_in_progress,
        sequence_in_progress,
    ],
)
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
    assert "is not directly in" in outside.stderr
    assert elsewhere.is_dir()


def with_root(seat: Seat, root: Path) -> Seat:
    return replace(seat, env={**seat.env, "AGENT_WORKTREE_ROOT": str(root)}, root=root)


def the_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("worktree_script", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_retire_refuses_an_ignored_env_file_even_inside_a_rebuildable_folder(seat: Seat) -> None:
    tree = made_tree(seat)
    (tree / "build" / "settings").mkdir(parents=True)
    (tree / "build" / "settings" / ".env.local").write_text("SETTING=only-here\n")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "build/settings/.env.local (ignored)" in done.stderr
    assert tree.is_dir()


def ignored_in_info_exclude(seat: Seat) -> None:
    exclude = Path(git(seat, seat.clone, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
    exclude.write_text("dist/\n")


def ignored_in_global_excludes(seat: Seat) -> None:
    (Path(seat.env["HOME"]) / "global-ignore").write_text("dist/\n")
    git(seat, seat.clone, "config", "--global", "core.excludesFile", str(Path(seat.env["HOME"]) / "global-ignore"))


@pytest.mark.parametrize("ignored_here_only", [ignored_in_info_exclude, ignored_in_global_excludes])
def test_retire_counts_a_folder_as_rebuildable_only_by_the_projects_own_ignore_files(
    seat: Seat, ignored_here_only: Callable[[Seat], None]
) -> None:
    tree = made_tree(seat)
    ignored_here_only(seat)
    (tree / "dist").mkdir()
    (tree / "dist" / "release-notes.md").write_text("Written by hand, only here.\n")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "dist/ (ignored)" in done.stderr
    assert tree.is_dir()


def replaced_history(seat: Seat, published: str, local: str) -> None:
    git(seat, seat.clone, "replace", "--graft", published, local)


def grafted_history(seat: Seat, published: str, local: str) -> None:
    grafts = Path(git(seat, seat.clone, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "grafts"
    grafts.write_text(f"{published} {local}\n")


@pytest.mark.parametrize("rewritten", [replaced_history, grafted_history])
def test_retire_judges_commits_by_the_history_as_recorded_not_local_replacements(
    seat: Seat, rewritten: Callable[[Seat, str, str], None]
) -> None:
    tree = made_tree(seat)
    published = git(seat, tree, "rev-parse", "HEAD")
    local = commit_file(seat, tree, "notes.txt", "Committed, never pushed.\n")
    rewritten(seat, published, local)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "unpushed: 1 commit(s)" in done.stderr


def test_retire_keeps_rebuildable_links_when_the_worktree_is_locked_after_the_last_check(
    seat: Seat, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = made_tree(seat)
    shared = seat.clone.parent / "shared-venv"
    shared.mkdir()
    (tree / ".venv").symlink_to(shared, target_is_directory=True)
    script = the_script()
    real = vars(script)["changed_since_the_check"]

    def locked_after_the_check(*arguments: object) -> object:
        checked = real(*arguments)
        git(seat, seat.clone, "worktree", "lock", str(tree))
        return checked

    monkeypatch.setitem(vars(script), "changed_since_the_check", locked_after_the_check)
    monkeypatch.chdir(seat.clone)
    for name, value in seat.env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(script.RefusedError):
        script.retire(str(tree))

    assert (tree / ".venv").is_symlink()


def test_retire_refuses_ignored_files_in_a_folder_the_ignore_rules_do_not_mark_as_rebuildable(seat: Seat) -> None:
    tree = made_tree(seat)
    (tree / "dist").mkdir()
    (tree / "dist" / "patched.o").write_text("built once by hand\n")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "dist/patched.o (ignored)" in done.stderr


@pytest.mark.parametrize("link", [".venv", "pkg[1]/.venv"])
def test_retire_removes_a_rebuildable_link_and_leaves_what_it_points_to(seat: Seat, link: str) -> None:
    tree = made_tree(seat)
    shared = seat.clone.parent / "shared-venv"
    shared.mkdir()
    (shared / "site.py").write_text("shared by every worktree\n")
    (tree / link).parent.mkdir(parents=True, exist_ok=True)
    (tree / link).symlink_to(shared, target_is_directory=True)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert not tree.exists()
    assert (shared / "site.py").is_file()


def test_git_still_refuses_an_untracked_file_written_after_the_scripts_last_check(
    seat: Seat, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = made_tree(seat)
    shared = seat.clone.parent / "shared-venv"
    shared.mkdir()
    (tree / ".venv").symlink_to(shared, target_is_directory=True)
    script = the_script()
    real = vars(script)["changed_since_the_check"]

    def written_after_the_last_check(*arguments: object) -> object:
        checked = real(*arguments)
        (tree / "generated.txt").write_text("Written by a generator that was still running.\n")
        return checked

    monkeypatch.setitem(vars(script), "changed_since_the_check", written_after_the_last_check)
    monkeypatch.chdir(seat.clone)
    for name, value in seat.env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(script.RefusedError, match="untracked"):
        script.retire(str(tree))

    assert (tree / "generated.txt").is_file()
    assert (tree / ".venv").is_symlink()


def test_retire_refuses_a_repository_inside_a_rebuildable_folder_and_names_it(seat: Seat) -> None:
    tree = made_tree(seat)
    nested = tree / "build" / "dependency"
    subprocess.run(["git", "clone", "-q", str(seat.origin), str(nested)], env=seat.env, check=True)  # noqa: S603, S607 git from the test's PATH
    commit_file(seat, nested, "patch.txt", "A local patch, committed only here.\n")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "build/dependency/ (a repository inside a rebuildable folder)" in done.stderr
    assert git(seat, nested, "rev-parse", "HEAD")


@pytest.mark.parametrize("separate", [False, True])
def test_retire_refuses_a_git_directory_without_a_dot_git_name_inside_a_rebuildable_folder(seat: Seat, *, separate: bool) -> None:
    tree = made_tree(seat)
    mirror = tree / "build" / "mirror.git"
    checkout = seat.clone.parent / "checkout-of-the-mirror"
    mirror.parent.mkdir()
    made = ["--separate-git-dir", str(mirror), str(checkout)] if separate else ["--bare", str(mirror)]
    subprocess.run(["git", "init", "-q", *made], env=seat.env, check=True)  # noqa: S603, S607 git from the test's PATH
    commit_file(seat, tree, "notes.txt", "A local patch, saved only in the mirror.\n")
    git(seat, tree, "push", "-q", str(checkout if separate else mirror), "HEAD:refs/heads/kept-here")
    git(seat, tree, "reset", "-q", "--hard", "HEAD~1")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "build/mirror.git/ (a repository inside a rebuildable folder)" in done.stderr


def test_retire_refuses_when_a_folder_inside_a_rebuildable_folder_cannot_be_read(seat: Seat) -> None:
    tree = made_tree(seat)
    hidden = tree / "build" / "cache"
    hidden.mkdir(parents=True)
    hidden.chmod(0)
    try:
        done = worktree(seat, "retire", str(tree))
    finally:
        hidden.chmod(0o700)

    assert done.returncode == 1
    assert f"could not read {hidden}" in done.stderr
    assert tree.exists()


def test_retire_refuses_a_repository_marked_dot_git_in_capitals_where_the_disk_ignores_case(seat: Seat) -> None:
    tree = made_tree(seat)
    nested = tree / "build" / "dependency"
    subprocess.run(["git", "clone", "-q", str(seat.origin), str(nested)], env=seat.env, check=True)  # noqa: S603, S607 git from the test's PATH
    (nested / ".git").rename(nested / ".GIT")
    if not (nested / ".git").exists():
        pytest.skip("this disk tells .GIT from .git, so Git does not see a repository there")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "build/dependency/ (a repository inside a rebuildable folder)" in done.stderr


def test_retire_reads_a_file_address_with_escapes_as_git_does_and_counts_the_mirror_it_names(seat: Seat) -> None:
    tree = made_tree(seat)
    mirror = seat.clone.parent / "backup copies" / "tester.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seat.origin), str(mirror)], env=seat.env, check=True)  # noqa: S603, S607 git from the test's PATH
    git(seat, seat.clone, "remote", "add", "backup", f"file://{str(mirror).replace(' ', '%20')}")
    commit_file(seat, tree, "notes.txt", "Pushed only to the mirror.\n")
    git(seat, tree, "push", "-q", "backup", "HEAD:refs/heads/kept-here")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert not tree.exists()


def test_retire_unlinks_nothing_when_git_refuses_to_remove_a_worktree_with_an_initialized_submodule(seat: Seat) -> None:
    tree = made_tree(seat)
    git(seat, tree, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(seat.origin), "vendored")
    git(seat, tree, "commit", "-qm", "Vendor the notes")
    git(seat, tree, "push", "-q", "origin", "HEAD")
    shared = seat.clone.parent / "shared-venv"
    shared.mkdir()
    (tree / ".venv").symlink_to(shared, target_is_directory=True)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "submodules cannot be moved or removed" in done.stderr
    assert (tree / ".venv").is_symlink()
    assert git(seat, seat.clone, "rev-parse", "--verify", "work/notes-line")


def test_retire_removes_rebuildable_folders_but_still_refuses_an_ignored_env(seat: Seat) -> None:
    tree = made_tree(seat)
    (tree / ".venv" / "lib").mkdir(parents=True)
    (tree / ".venv" / "lib" / "site.py").write_text("rebuilt by uv sync\n")
    (tree / "pkg" / "__pycache__").mkdir(parents=True)
    (tree / "pkg" / "__pycache__" / "a.pyc").write_text("rebuilt on import\n")
    (tree / ".env").write_text("SETTING=only-here\n")

    refused = worktree(seat, "retire", str(tree))
    (tree / ".env").unlink()
    retired = worktree(seat, "retire", str(tree))

    assert ".env (ignored)" in refused.stderr
    assert ".venv" not in refused.stderr
    assert retired.returncode == 0, retired.stderr
    assert not tree.exists()


def test_retire_fetches_so_a_branch_deleted_on_the_remote_no_longer_counts_as_saved(seat: Seat) -> None:
    tree = made_tree(seat, "--branch", PULL_REQUEST_BRANCH)
    commit_file(seat, tree, "notes.txt", "Notes, pushed and then lost on the remote.\n")
    git(seat, tree, "push", "-q")
    git(seat, seat.origin, "branch", "-D", PULL_REQUEST_BRANCH)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "unpushed: 2 commit(s)" in done.stderr
    assert tree.is_dir()


def test_retire_refuses_when_no_remote_it_can_read_has_the_commits(seat: Seat) -> None:
    tree = made_tree(seat)
    git(seat, seat.clone, "remote", "set-url", "origin", str(seat.origin.parent / "missing" / "tester.git"))

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "these remotes could not be read, so they may have them: origin" in done.stderr
    assert tree.is_dir()


def test_retire_records_every_unsaved_file_even_when_a_remote_cannot_be_read(seat: Seat) -> None:
    tree = made_tree(seat)
    (tree / "handoff.txt").write_text("Notes for the next session.\n")
    git(seat, seat.clone, "remote", "set-url", "origin", str(seat.origin.parent / "missing" / "tester.git"))

    worktree(seat, "retire", str(tree))

    assert (recorded(seat)[-1]["decision"], recorded(seat)[-1]["paths"]) == ("refused", ["handoff.txt"])


def test_retire_records_every_unsaved_path_past_the_ones_it_shows(seat: Seat) -> None:
    tree = made_tree(seat)
    names = [*(f"scratch-{number:02}.txt" for number in range(12)), "handoff.txt"]
    for name in names:
        (tree / name).write_text("Only here.\n")

    done = worktree(seat, "retire", str(tree))

    assert "and 3 more" in done.stderr
    assert recorded(seat)[-1]["paths"] == sorted(names)


def test_retire_trusts_a_remote_that_has_the_commits_when_another_remote_cannot_be_read(seat: Seat) -> None:
    tree = made_tree(seat, "--branch", PULL_REQUEST_BRANCH)
    commit_file(seat, tree, "notes.txt", "Notes, pushed to origin.\n")
    git(seat, tree, "push", "-q")
    git(seat, seat.clone, "remote", "add", "gone", str(seat.origin.parent / "missing" / "tester.git"))

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert not tree.exists()


def remote_that_fetch_all_skips(seat: Seat, tree: Path) -> None:
    mirror = seat.origin.parent / "mirror.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seat.origin), str(mirror)], env=seat.env, check=True)  # noqa: S603, S607 git from the test's PATH
    git(seat, seat.clone, "remote", "add", "mirror", str(mirror))
    git(seat, tree, "push", "-q", "mirror", "HEAD:refs/heads/kept-here")
    git(seat, seat.clone, "fetch", "-q", "mirror")
    git(seat, mirror, "branch", "-D", "kept-here")
    git(seat, seat.clone, "config", "remote.mirror.skipFetchAll", "true")


def refspec_narrowed_to_main(seat: Seat, tree: Path) -> None:
    git(seat, tree, "push", "-q", "origin", "HEAD:refs/heads/kept-here")
    git(seat, seat.clone, "update-ref", "refs/remotes/origin/kept-here", git(seat, tree, "rev-parse", "HEAD"))
    git(seat, seat.origin, "branch", "-D", "kept-here")
    git(seat, seat.clone, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")


@pytest.mark.parametrize("stale", [remote_that_fetch_all_skips, refspec_narrowed_to_main])
def test_retire_does_not_count_a_stale_tracking_ref_as_a_saved_copy(seat: Seat, stale: Callable[[Seat, Path], None]) -> None:
    tree = made_tree(seat)
    commit_file(seat, tree, "notes.txt", "Pushed once, then deleted on the remote.\n")
    stale(seat, tree)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "unpushed: 1 commit(s)" in done.stderr
    assert tree.is_dir()


PRUNING_SETTINGS = [
    ("fetch.prune", "true"),
    ("fetch.pruneTags", "true"),
    ("remote.origin.prune", "true"),
    ("remote.origin.pruneTags", "true"),
    ("remote.origin.tagOpt", "--tags"),
    ("remote.origin.followRemoteHEAD", "always"),
]


def test_retire_changes_no_ref_while_it_fetches_whatever_the_prune_settings_say(seat: Seat) -> None:
    tree = made_tree(seat)
    git(seat, seat.clone, "tag", "only-here")
    git(seat, seat.clone, "update-ref", "refs/remotes/origin/deleted-on-the-remote", "HEAD")
    git(seat, seat.origin, "branch", "-D", PULL_REQUEST_BRANCH)
    git(seat, seat.origin, "tag", "on-the-remote-only", "main")
    seed = seat.clone.parent / "seed"
    newer = commit_file(seat, seed, "later.txt", "Pushed by someone else.\n")
    git(seat, seed, "push", "-q", str(seat.origin), "HEAD:refs/heads/someone-else")
    for name, value in PRUNING_SETTINGS:
        git(seat, seat.clone, "config", name, value)
    (tree / "handoff.txt").write_text("Keeps the worktree.\n")
    before = git(seat, seat.clone, "for-each-ref")

    worktree(seat, "retire", str(tree))

    assert git(seat, seat.clone, "cat-file", "-t", newer) == "commit"
    assert git(seat, seat.clone, "for-each-ref") == before


def remote_at_the_primary_checkout(seat: Seat, tree: Path) -> str:
    del tree
    return str(seat.clone)


def remote_at_the_worktree_itself(seat: Seat, tree: Path) -> str:
    del seat
    return f"file://{tree}"


def remote_through_a_link(seat: Seat, tree: Path) -> str:
    del tree
    link = seat.clone.parent / "clone-link"
    link.symlink_to(seat.clone, target_is_directory=True)
    return str(link)


def remote_through_a_url_rewrite(seat: Seat, tree: Path) -> str:
    del tree
    git(seat, seat.clone, "config", f"url.{seat.clone}.insteadOf", "backup:")
    return "backup:"


@pytest.mark.parametrize(
    "same_repository",
    [remote_at_the_primary_checkout, remote_at_the_worktree_itself, remote_through_a_link, remote_through_a_url_rewrite],
)
def test_retire_never_counts_a_remote_that_is_this_same_repository_as_a_saved_copy(
    seat: Seat, same_repository: Callable[[Seat, Path], str]
) -> None:
    tree = made_tree(seat)
    commit_file(seat, tree, "notes.txt", "Committed, never pushed.\n")
    git(seat, seat.clone, "remote", "add", "backup", same_repository(seat, tree))

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "unpushed: 1 commit(s) on work/notes-line that no remote has" in done.stderr
    assert git(seat, seat.clone, "rev-parse", "--verify", "work/notes-line")


def test_retire_removes_the_deleted_branchs_settings_so_a_later_branch_of_that_name_starts_clean(seat: Seat) -> None:
    tree = made_tree(seat, "--branch", PULL_REQUEST_BRANCH)
    git(seat, tree, "config", f"branch.{PULL_REQUEST_BRANCH}.pushRemote", "origin")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert git(seat, seat.clone, "config", "list").count(f"branch.{PULL_REQUEST_BRANCH}.") == 0


def test_retire_checks_again_just_before_removal_and_keeps_what_appeared_after_the_first_check(
    seat: Seat, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = made_tree(seat)
    script = the_script()
    real = vars(script)["unsaved_work"]
    calls: list[int] = []

    def written_after_the_first_check(target: Path, branch: str | None, remotes: object) -> object:
        calls.append(1)
        if len(calls) == 1:
            (tree / ".env").write_text("SETTING=written-by-a-running-server\n")
            return script.Unsaved((), ())
        return real(target, branch, remotes)

    monkeypatch.setitem(vars(script), "unsaved_work", written_after_the_first_check)
    monkeypatch.chdir(seat.clone)
    for name, value in seat.env.items():
        monkeypatch.setenv(name, value)

    outcome = script.retire(str(tree))

    assert outcome.decision == "refused"
    assert (tree / ".env").is_file()


def test_retire_deletes_the_branch_only_at_the_tip_it_checked(seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = made_tree(seat, "--branch", PULL_REQUEST_BRANCH)
    script = the_script()
    moved: list[str] = []

    def committed_by_another_shell(target: Path, branch: str | None, tip: str, remotes: object) -> object:
        del target, branch, tip, remotes
        moved.append(commit_file(seat, tree, "late.txt", "Committed by a second shell.\n"))
        return script.Unsaved((), ())

    monkeypatch.setitem(vars(script), "changed_since_the_check", committed_by_another_shell)
    monkeypatch.chdir(seat.clone)
    for name, value in seat.env.items():
        monkeypatch.setenv(name, value)

    script.retire(str(tree))

    assert git(seat, seat.clone, "rev-parse", PULL_REQUEST_BRANCH) == moved[0]


def test_add_refuses_a_root_or_folder_that_passes_through_a_link(seat: Seat) -> None:
    real = seat.clone.parent / "real-root"
    (real / "tester").mkdir(parents=True)
    linked_root = seat.clone.parent / "linked-root"
    linked_root.symlink_to(real, target_is_directory=True)
    linked_folder = seat.clone.parent / "root-with-a-linked-folder"
    linked_folder.mkdir()
    (linked_folder / "tester").symlink_to(real / "tester", target_is_directory=True)

    through_root = worktree(with_root(seat, linked_root), "add", "x")
    through_folder = worktree(with_root(seat, linked_folder), "add", "x")

    assert (through_root.returncode, through_folder.returncode) == (1, 1)
    assert "passes through the link" in through_root.stderr
    assert "passes through the link" in through_folder.stderr
    assert list((real / "tester").iterdir()) == []


def test_add_refuses_a_root_inside_another_checkout(seat: Seat) -> None:
    other = seat.clone.parent / "other-checkout"
    subprocess.run(["git", "init", "-q", str(other)], env=seat.env, check=True)  # noqa: S603, S607 git from the test's PATH

    done = worktree(with_root(seat, other / "trees"), "add", "x")

    assert done.returncode == 1
    assert "would be inside the checkout" in done.stderr


def test_retire_refuses_a_worktree_of_another_repository(seat: Seat) -> None:
    tree = made_tree(seat)

    done = worktree(seat, "retire", str(tree), cwd=seat.clone.parent / "seed")

    assert done.returncode == 1
    assert "not of the repository you are in" in done.stderr
    assert tree.is_dir()


def test_plain_add_refuses_a_task_branch_the_remote_already_has_and_names_branch(seat: Seat) -> None:
    git(seat, seat.clone, "push", "-q", "origin", "HEAD:refs/heads/work/notes-line")

    done = worktree(seat, "add", "notes-line")

    assert done.returncode == 1
    assert "--branch work/notes-line" in done.stderr


def test_add_starts_from_origins_branch_even_when_a_tag_shares_its_short_name(seat: Seat) -> None:
    first = git(seat, seat.clone, "rev-list", "--max-parents=0", "HEAD")
    git(seat, seat.clone, "tag", "origin/main", first)

    tree = made_tree(seat)

    assert git(seat, tree, "rev-parse", "HEAD") == git(seat, seat.origin, "rev-parse", "main")


def merged_tree(seat: Seat, task: str) -> Path:
    done = worktree(seat, "add", task)
    assert done.returncode == 0, done.stderr
    tree = Path(done.stdout.splitlines()[-1])
    commit_file(seat, tree, f"{task}.txt", "Finished.\n")
    git(seat, tree, "push", "-q", "origin", "HEAD:main")
    return tree


def leave_for(seat: Seat, tree: Path, days: float) -> None:
    then = time.time() - days * 24 * 60 * 60
    git_folder = Path(git(seat, tree, "rev-parse", "--path-format=absolute", "--git-dir"))
    for path in (tree, git_folder / "index", git_folder / "logs" / "HEAD"):
        os.utime(path, (then, then))


def test_add_retires_a_merged_worktree_nobody_touched_for_two_days_and_still_ends_with_the_new_folder(seat: Seat) -> None:
    finished = merged_tree(seat, "finished")
    leave_for(seat, finished, 3)

    new = made_tree(seat)

    assert new.is_dir()
    assert not finished.exists()
    assert not git(seat, seat.clone, "branch", "--list", "work/finished")


def touched_yesterday(seat: Seat, tree: Path) -> None:
    leave_for(seat, tree, 1)


def not_merged(seat: Seat, tree: Path) -> None:
    commit_file(seat, tree, "more.txt", "Pushed, not merged.\n")
    git(seat, tree, "push", "-q", "origin", "HEAD:work/more")
    leave_for(seat, tree, 3)


def amended_before_pushing(seat: Seat, tree: Path) -> None:
    commit_file(seat, tree, "draft.txt", "First draft.\n")
    (tree / "draft.txt").write_text("Final.\n")
    git(seat, tree, "commit", "-qa", "--amend", "--no-edit")
    git(seat, tree, "push", "-q", "origin", "HEAD:main")
    leave_for(seat, tree, 3)


def holding_a_file(seat: Seat, tree: Path) -> None:
    (tree / "handoff.txt").write_text("Only here.\n")
    leave_for(seat, tree, 3)


def locked(seat: Seat, tree: Path) -> None:
    git(seat, seat.clone, "worktree", "lock", str(tree))
    leave_for(seat, tree, 3)


@pytest.mark.parametrize("state", [touched_yesterday, not_merged, amended_before_pushing, holding_a_file, locked])
def test_add_leaves_a_worktree_that_is_not_finished(seat: Seat, state: Callable[[Seat, Path], None]) -> None:
    kept = merged_tree(seat, "kept")
    state(seat, kept)

    made_tree(seat)

    assert kept.is_dir()


def test_add_leaves_a_finished_worktree_a_program_is_working_in(seat: Seat) -> None:
    busy = merged_tree(seat, "busy")
    leave_for(seat, busy, 3)
    with subprocess.Popen(["sleep", "60"], cwd=busy) as program:  # noqa: S607 sleep from the test's PATH
        made_tree(seat)
        program.terminate()

    assert busy.is_dir()


def test_add_cleans_up_nothing_when_it_cannot_tell_what_is_in_use(seat: Seat, tmp_path: Path) -> None:
    finished = merged_tree(seat, "finished")
    leave_for(seat, finished, 3)
    silent = tmp_path / "bin" / "lsof"
    silent.parent.mkdir()
    silent.write_text("#!/bin/sh\necho n/elsewhere\nexit 1\n")
    silent.chmod(0o755)

    made_tree(replace(seat, env=seat.env | {"PATH": f"{silent.parent}:{seat.env['PATH']}"}))

    assert finished.is_dir()


FINDER_VIEW_SETTINGS = b"\0\0\0\1Bud1" + bytes(64)


def stop_git_halfway(seat: Seat, tree: Path) -> None:
    stuck = tree / ".venv" / "lib"
    stuck.mkdir(parents=True, exist_ok=True)
    (stuck / "site.py").write_text("rebuilt by uv sync\n")
    stuck.chmod(0o500)
    try:
        done = subprocess.run(  # noqa: S603 git from the test's PATH on its own folders
            ["git", "-C", str(seat.clone), "worktree", "remove", str(tree)],  # noqa: S607
            env=seat.env,
            capture_output=True,
            check=False,
        )
    finally:
        stuck.chmod(0o700)
    assert done.returncode != 0
    assert (stuck / "site.py").is_file()
    assert str(tree) not in git(seat, seat.clone, "worktree", "list")


def leftover(seat: Seat) -> Path:
    tree = made_tree(seat)
    stop_git_halfway(seat, tree)
    return tree


def script_run_by(seat: Seat, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    script = the_script()
    monkeypatch.setitem(vars(script), "SECONDS_BETWEEN_PASSES", 0)
    monkeypatch.chdir(seat.clone)
    for name, value in seat.env.items():
        monkeypatch.setenv(name, value)
    return script


def test_retire_finishes_in_the_same_run_when_git_drops_its_record_but_not_the_folder(
    seat: Seat, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = made_tree(seat)
    script = script_run_by(seat, monkeypatch)

    def stopped_halfway(primary: Path, target: Path) -> None:
        stop_git_halfway(seat, target)
        message = f"git worktree remove in {primary} failed: Directory not empty"
        raise script.RefusedError(message)

    monkeypatch.setitem(vars(script), "remove_worktree", stopped_halfway)

    outcome = script.retire(str(tree))

    assert outcome.decision == "retired"
    assert not tree.exists()
    assert not git(seat, seat.clone, "branch", "--list", "work/notes-line")


def test_a_second_retire_finishes_a_removal_git_left_halfway_and_deletes_the_task_branch(seat: Seat) -> None:
    tree = leftover(seat)
    (tree / ".gitignore").unlink(missing_ok=True)
    (tree / ".DS_Store").write_bytes(FINDER_VIEW_SETTINGS)
    (tree / "notes.txt").write_text("Notes.\n")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert not tree.exists()
    assert not git(seat, seat.clone, "branch", "--list", "work/notes-line")
    assert recorded(seat)[-1]["decision"] == "retired"


@pytest.mark.parametrize("name", ["build", "dist"])
def test_a_leftovers_only_copy_of_work_is_not_deleted_because_its_folder_became_ignored_since(seat: Seat, name: str) -> None:
    tree = leftover(seat)
    (tree / ".gitignore").unlink(missing_ok=True)
    (tree / name).mkdir()
    (tree / name / "notes.txt").write_text("Only here.\n")
    commit_file(seat, seat.clone, ".gitignore", f"{(seat.clone / '.gitignore').read_text()}{name}/\n")
    git(seat, seat.clone, "push", "-q", "origin", "main")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert f"{name}/notes.txt (not on a remote)" in done.stderr
    assert (tree / name / "notes.txt").read_text() == "Only here.\n"
    assert (tree / ".venv").is_dir()


def test_a_leftovers_ignored_build_folder_is_kept_since_a_lost_ignore_file_may_have_made_an_exception(seat: Seat) -> None:
    tree = leftover(seat)
    (tree / ".gitignore").write_text("build/\n.venv/\n")
    (tree / "src" / "build").mkdir(parents=True)
    (tree / "src" / "build" / "notes.txt").write_text("Only here.\n")
    commit_file(seat, seat.clone, ".gitignore", "build/\n.venv/\n")
    git(seat, seat.clone, "push", "-q", "origin", "main")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert (tree / "src" / "build" / "notes.txt").read_text() == "Only here.\n"


def test_a_leftovers_link_goes_when_a_remote_has_it(seat: Seat) -> None:
    (seat.clone / "latest").symlink_to("notes.txt")
    git(seat, seat.clone, "add", "latest")
    git(seat, seat.clone, "commit", "-qm", "Link the notes")
    git(seat, seat.clone, "push", "-q", "origin", "main")
    tree = leftover(seat)
    if not (tree / "latest").is_symlink():
        (tree / "latest").symlink_to("notes.txt")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert not tree.exists()


def test_a_leftover_with_its_git_file_gone_is_finished_too(seat: Seat) -> None:
    tree = leftover(seat)
    (tree / ".git").unlink(missing_ok=True)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert not tree.exists()


def test_a_leftovers_file_that_only_an_older_pushed_commit_holds_counts_as_saved(seat: Seat) -> None:
    tree = leftover(seat)
    (tree / "notes.txt").write_text("Notes.\n")
    commit_file(seat, seat.clone, "notes.txt", "Notes, rewritten since.\n")
    git(seat, seat.clone, "push", "-q", "origin", "main")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert not tree.exists()


def file_in_a_submodules_folder(seat: Seat, tree: Path) -> str:
    vendor_a_module_on_main(seat)
    (tree / "vendored").mkdir()
    (tree / "vendored" / "results.txt").write_text("Only here.\n")
    return "vendored/results.txt (not on a remote)"


def output_a_clean_filter_strips(seat: Seat, tree: Path) -> str:
    git(seat, seat.clone, "config", "filter.strip.clean", "grep -v OUTPUT")
    commit_file(seat, seat.clone, ".gitattributes", "*.nb filter=strip\n")
    commit_file(seat, seat.clone, "report.nb", "code\n")
    git(seat, seat.clone, "push", "-q", "origin", "main")
    (tree / ".gitattributes").write_text("*.nb filter=strip\n")
    (tree / "report.nb").write_text("code\nOUTPUT 42\n")
    return "report.nb (not on a remote)"


def edit_in_a_file_it_kept(seat: Seat, tree: Path) -> str:
    return changed_tracked_file(seat, tree).replace("changed", "not on a remote")


def new_file_in_it(seat: Seat, tree: Path) -> str:
    return untracked_file(seat, tree).replace("untracked", "not on a remote")


def environment_file_in_a_rebuildable_folder(seat: Seat, tree: Path) -> str:
    del seat
    (tree / ".venv" / ".env").write_text("SETTING=only-here\n")
    return ".venv/.env (ignored)"


def name_git_would_read_as_another(seat: Seat, tree: Path) -> str:
    del seat
    (tree / "notes.txt").write_text("Notes.\n")
    (tree / "notes.txt\r").write_text("Only here.\n")
    return "(not on a remote)"


def nested_repository(seat: Seat, tree: Path) -> str:
    subprocess.run(["git", "init", "-q", str(tree / ".venv" / "dependency")], env=seat.env, check=True)  # noqa: S603, S607 git from the test's PATH
    return ".venv/dependency/ (a repository inside a rebuildable folder)"


def committed_but_never_pushed(seat: Seat, tree: Path) -> str:
    (tree / "notes.txt").write_text("Committed on main here, never pushed.\n")
    commit_file(seat, seat.clone, "notes.txt", "Committed on main here, never pushed.\n")
    return "notes.txt (not on a remote)"


def link_to_somewhere(seat: Seat, tree: Path) -> str:
    (tree / "shortcut").symlink_to(seat.clone / "notes.txt")
    return "shortcut (not on a remote)"


def link_whose_text_only_a_path_reads_as_the_saved_one(seat: Seat, tree: Path) -> str:
    (seat.clone / "latest").symlink_to("results")
    git(seat, seat.clone, "add", "latest")
    git(seat, seat.clone, "commit", "-qm", "Link the results")
    git(seat, seat.clone, "push", "-q", "origin", "main")
    (tree / "latest").symlink_to("./results/")
    return "latest (not on a remote)"


def finder_name_on_a_note(seat: Seat, tree: Path) -> str:
    del seat
    (tree / ".DS_Store").write_text("A note that only borrows the name.\n")
    return ".DS_Store (not on a remote)"


@pytest.mark.parametrize(
    "unsaved",
    [
        edit_in_a_file_it_kept,
        new_file_in_it,
        ignored_file,
        file_in_a_submodules_folder,
        output_a_clean_filter_strips,
        environment_file_in_a_rebuildable_folder,
        name_git_would_read_as_another,
        nested_repository,
        committed_but_never_pushed,
        link_to_somewhere,
        link_whose_text_only_a_path_reads_as_the_saved_one,
        finder_name_on_a_note,
    ],
)
def test_retire_leaves_a_leftover_as_it_is_while_a_file_in_it_exists_nowhere_else(
    seat: Seat, unsaved: Callable[[Seat, Path], str]
) -> None:
    tree = leftover(seat)
    reason = unsaved(seat, tree)
    before = sorted(tree.rglob("*"))

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert reason in done.stderr
    assert sorted(tree.rglob("*")) == before
    assert git(seat, seat.clone, "rev-parse", "--verify", "work/notes-line")
    assert recorded(seat)[-1]["decision"] == "refused"


def test_retire_refuses_a_leftover_when_no_remote_can_be_read_to_compare_it_with(seat: Seat) -> None:
    tree = leftover(seat)
    (tree / "notes.txt").write_text("Notes.\n")
    seat.origin.rename(seat.origin.with_name("moved-away.git"))

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "These could not be read, so they may have them: origin" in done.stderr
    assert tree.is_dir()


def test_finishing_a_leftover_keeps_a_task_branch_with_commits_no_remote_has(seat: Seat) -> None:
    tree = made_tree(seat)
    local = commit_file(seat, tree, "notes.txt", "Committed, never pushed.\n")
    stop_git_halfway(seat, tree)
    (tree / "notes.txt").unlink(missing_ok=True)

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 0, done.stderr
    assert "work/notes-line is kept, because it holds commits no remote has" in done.stdout
    assert git(seat, seat.clone, "rev-parse", "work/notes-line") == local


def test_finishing_never_deletes_a_file_written_after_the_check(seat: Seat, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = leftover(seat)
    script = script_run_by(seat, monkeypatch)
    real = vars(script)["found_nowhere_else"]
    late = [tree / "late.txt", tree / ".venv" / "lib" / "site.py"]

    def written_after_the_check(*arguments: object) -> object:
        checked = real(*arguments)
        for path in late:
            path.write_text("Written by a program that was still running.\n")
        return checked

    monkeypatch.setitem(vars(script), "found_nowhere_else", written_after_the_check)
    monkeypatch.setitem(vars(script), "REMOVAL_PASSES", 1)

    with pytest.raises(script.RefusedError, match="is not empty after 1 passes"):
        script.retire(str(tree))

    assert all(path.is_file() for path in late)


def test_retire_says_what_stops_it_when_the_folder_never_empties_and_a_later_retire_finishes(
    seat: Seat, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = leftover(seat)
    script = script_run_by(seat, monkeypatch)
    stuck = tree / ".venv" / "lib"
    stuck.chmod(0o500)
    try:
        with pytest.raises(script.RefusedError, match="Close what has it open, such as a Finder window"):
            script.retire(str(tree))
    finally:
        stuck.chmod(0o700)

    assert script.retire(str(tree)).decision == "retired"
    assert not tree.exists()


def test_retire_refuses_a_leftover_of_another_repository(seat: Seat) -> None:
    tree = leftover(seat)
    (tree / ".git").write_text(f"gitdir: {seat.clone.parent / 'seed' / '.git' / 'worktrees' / 'notes-line'}\n")

    done = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert "was a worktree of another repository" in done.stderr
    assert tree.is_dir()


def test_retire_names_the_repair_for_a_worktree_git_still_lists_but_whose_git_file_is_gone(seat: Seat) -> None:
    tree = made_tree(seat)
    (tree / ".git").unlink()

    done = worktree(seat, "retire", str(tree))
    git(seat, seat.clone, "worktree", "repair")
    again = worktree(seat, "retire", str(tree))

    assert done.returncode == 1
    assert f"run git worktree repair in {seat.clone}" in done.stderr
    assert again.returncode == 0, again.stderr


def test_retire_removes_finders_own_view_settings_with_the_worktree_but_not_a_note_of_that_name(seat: Seat) -> None:
    tree = made_tree(seat)
    (tree / ".DS_Store").write_text("A note that only borrows the name.\n")

    refused = worktree(seat, "retire", str(tree))
    (tree / ".DS_Store").write_bytes(FINDER_VIEW_SETTINGS)
    done = worktree(seat, "retire", str(tree))

    assert refused.returncode == 1
    assert ".DS_Store (untracked)" in refused.stderr
    assert done.returncode == 0, done.stderr
    assert not tree.exists()


def vendor_a_module_on_main(seat: Seat) -> None:
    git(seat, seat.clone, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendored")
    git(seat, seat.clone, "commit", "-qm", "Vendor a module")
    git(seat, seat.clone, "push", "-q", "origin", "main")


def test_retire_never_loses_a_file_in_the_folder_of_a_submodule_that_is_not_initialized(seat: Seat) -> None:
    vendor_a_module_on_main(seat)
    tree = made_tree(seat)
    results = tree / "vendored" / "runs" / "results.txt"
    results.parent.mkdir(parents=True)
    results.write_text("Only here.\n")

    refused = worktree(seat, "retire", str(tree))
    kept = results.is_file()
    results.unlink()
    done = worktree(seat, "retire", str(tree))

    assert refused.returncode == 1
    assert "vendored/runs/results.txt (in the folder of a submodule that is not initialized)" in refused.stderr
    assert kept
    assert done.returncode == 0, done.stderr


def test_add_never_loses_a_file_in_the_folder_of_a_submodule_that_is_not_initialized(seat: Seat) -> None:
    vendor_a_module_on_main(seat)
    holding, empty = merged_tree(seat, "holding"), worktree(seat, "add", "empty")
    empty_tree = Path(empty.stdout.splitlines()[-1])
    (holding / "vendored" / "results.txt").write_text("Only here.\n")
    for tree in (holding, empty_tree):
        leave_for(seat, tree, 3)

    made_tree(seat)

    assert (holding / "vendored" / "results.txt").is_file()
    assert not empty_tree.exists()


ADDS_WHEN_THE_EVIDENCE_IS_DAYS_OLDER = """
import runpy, sys, time, types
scripts, days = sys.argv[1], float(sys.argv[2])
sys.path.insert(0, scripts)
import evidence
evidence.time = types.SimpleNamespace(time=lambda: time.time() + days * 86400, monotonic=time.monotonic)
sys.argv = [f"{scripts}/worktree.py", "add", sys.argv[3]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def with_evidence(seat: Seat, **changed: str) -> Seat:
    root = seat.clone.parent / "evidence"
    (root / "tester" / "earlier").mkdir(parents=True)
    (root / "tester" / "earlier" / "log.txt").write_text("measured\n")
    (root / "sessions").mkdir()
    named = {"AGENT_EVIDENCE_ROOT": str(root), "AGENT_SESSION_ROOT": str(root / "sessions"), "AGENT_KEEP_ROOT": "/example/keep"}
    return replace(seat, env=seat.env | named | changed)


def add_days_later(seat: Seat, days: int, task: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-c", ADDS_WHEN_THE_EVIDENCE_IS_DAYS_OLDER, str(SCRIPT.parent), str(days), task]
    return subprocess.run(command, cwd=seat.clone, env=seat.env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own script, days later


def test_add_names_what_it_moved_and_deleted_in_one_line_and_is_silent_when_it_did_neither(seat: Seat) -> None:
    seat = with_evidence(seat)
    old = Path(seat.env["AGENT_EVIDENCE_ROOT"]).parent / "old-evidence"

    fresh, moving, deleting = (add_days_later(seat, days, f"task-{days}") for days in (0, 22, 30))

    assert [done.returncode for done in (fresh, moving, deleting)] == [0, 0, 0]
    assert [done.stderr for done in (fresh, moving, deleting)] == ["", "", ""]
    assert "Old evidence" not in fresh.stdout
    assert moving.stdout.count("Old evidence: moved tester/earlier to ") == 1
    assert f"Old evidence: deleted tester/earlier from {old} for good.\n" in deleting.stdout
    assert Path(deleting.stdout.splitlines()[-1]).is_dir()


def test_add_names_the_new_tasks_evidence_and_keep_folders(seat: Seat) -> None:
    seat = with_evidence(seat)

    done = worktree(seat, "add", "notes-line")

    place = Path(seat.env["AGENT_EVIDENCE_ROOT"]) / "tester" / "notes-line"
    assert f"Put this task's evidence in {place}, and what must outlast it in /example/keep/tester/notes-line.\n" in done.stdout
    assert not place.exists()


@pytest.mark.parametrize("root", ["/example/disk-that-is-not-mounted", "relative/evidence"])
def test_add_makes_the_worktree_when_the_evidence_cannot_be_cleared_and_says_so_in_one_line(seat: Seat, root: str) -> None:
    done = worktree(with_evidence(seat, AGENT_EVIDENCE_ROOT=root), "add", "notes-line")

    assert done.returncode == 0
    assert done.stderr.startswith("worktree: old evidence was not cleared: ")
    assert done.stderr.count("\n") == 1
    assert Path(done.stdout.splitlines()[-1]).is_dir()


def test_add_says_nothing_of_evidence_where_no_root_is_set(seat: Seat) -> None:
    done = worktree(seat, "add", "notes-line")

    assert "evidence" not in (done.stdout + done.stderr).lower()


def test_a_name_with_a_line_break_does_not_break_the_one_line(seat: Seat) -> None:
    seat = with_evidence(seat)
    (Path(seat.env["AGENT_EVIDENCE_ROOT"]) / "tester" / "two\nlines").mkdir()

    done = add_days_later(seat, 22, "notes-line")

    assert "tester/two?lines" in done.stdout
    assert done.returncode == 0

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "worktree" / "scripts"
BLOCKER = SCRIPTS / "refuse-raw-worktree.py"
ROOT = "/evidence/worktrees"
BY_HAND = [
    "git worktree add ../notes-line -b work/notes-line origin/main",
    "git worktree remove --force /tmp/worktrees/tester/notes-line",
    "git -C ~/Developer/tester worktree remove .claude/worktrees/notes-line",
    "git -c core.hooksPath=/dev/null worktree move a b",
    "git --git-dir=.git worktree add x",
    "cd .. && git worktree remove notes-line",
    "bash -lc 'git worktree remove notes-line'",
    "env GIT_TRACE=1 git worktree add x",
    'eval "git worktree remove x"',
    "for tree in a b; do git worktree remove --force $tree; done",
    "git worktree prune",
    "rm -rf /evidence/worktrees/tester/notes-line",
    "cd /evidence/worktrees/tester && rm -rf notes-line",
    "rm -rf $AGENT_WORKTREE_ROOT/tester/notes-line",
    "env FORCE=1 rm -r /evidence/worktrees",
    "rm -rf /evidence",
    "rm -rf /evidence/worktrees/tester",
    "trash /evidence/worktrees/tester/notes-line",
    "rmdir /evidence/worktrees/tester/notes-line/../../tester",
    "rm -rf /evidence/worktrees/tester/*",
    "rm -rf /evidence/worktrees/*/notes-line",
    "trash /evidence/worktrees/tester/notes-lin?",
]
CLEANUP_INSIDE_A_WORKTREE = [
    "rm -rf build",
    "rm -rf build/output dist",
    "rmdir empty-folder",
    "trash old.log",
    "rm -f ../notes-line/scratch.txt",
    "rm -rf /evidence/worktrees/tester/notes-line/node_modules",
    "rm -f *.log",
    "rm -rf build/* dist/[ab]*",
    "rm -rf /tmp/scratch-*",
]
ALLOWED = [
    "git worktree list",
    "git worktree list --porcelain",
    "git worktree remove --help",
    "command -v git worktree add",
    "rm -rf /evidence/other/build",
    "rm -rf build",
    "python3 .claude/skills/worktree/scripts/worktree.py add notes-line --branch t/worktree/run",
    "python3 .claude/skills/worktree/scripts/worktree.py retire /tmp/worktrees/tester/notes-line",
    "echo 'git worktree remove x'",
    "git commit -qam 'Explain why git worktree add was not used' && git push",
    "git status",
]


def refusal_reason(
    command: object,
    record: Path | None = None,
    cwd: str = "/evidence/clone",
    root: str = ROOT,
    environment: dict[str, str] | None = None,
) -> str | None:
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
    env = {"PATH": "/usr/bin:/bin", "AGENT_WORKTREE_ROOT": root} | (environment or {})
    env |= {"WORKTREE_RECORD": str(record)} if record else {}
    result = subprocess.run(  # noqa: S603 the catalog's own hook, run as a harness runs it
        [sys.executable, str(BLOCKER)], input=event, env=env, capture_output=True, text=True, check=True, timeout=30
    )
    if not result.stdout.strip():
        return None
    decision: dict[str, str] = json.loads(result.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    return decision["permissionDecisionReason"]


@pytest.mark.parametrize("command", BY_HAND)
def test_blocker_refuses_git_worktree_add_remove_or_move_by_hand_and_names_the_script(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert f"python3 {SCRIPTS / 'worktree.py'} add TASK" in reason
    assert f"python3 {SCRIPTS / 'worktree.py'} retire PATH" in reason
    assert "The rest of your task still stands: do this step with the script now." in reason


@pytest.mark.parametrize("command", ALLOWED)
def test_blocker_allows_the_script_reads_and_text_that_only_mentions_git_worktree(command: str) -> None:
    assert refusal_reason(command) is None


@pytest.mark.parametrize("command", CLEANUP_INSIDE_A_WORKTREE)
def test_blocker_allows_ordinary_cleanup_inside_a_task_worktree(command: str) -> None:
    assert refusal_reason(command, cwd=f"{ROOT}/tester/notes-line") is None


def test_blocker_allows_unlinking_a_link_outside_the_root_that_points_at_a_worktree(tmp_path: Path) -> None:
    tree = tmp_path / "worktrees" / "tester" / "notes-line"
    tree.mkdir(parents=True)
    (tmp_path / "shortcut").symlink_to(tree, target_is_directory=True)

    assert refusal_reason("rm shortcut", cwd=str(tmp_path), root=str(tmp_path / "worktrees")) is None
    assert refusal_reason("rm -rf shortcut/", cwd=str(tmp_path), root=str(tmp_path / "worktrees")) is not None


def test_blocker_reads_a_parent_reached_through_a_link_where_the_remover_does(tmp_path: Path) -> None:
    tree = tmp_path / "worktrees" / "tester" / "notes-line"
    tree.mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "shortcut").symlink_to(tree, target_is_directory=True)

    reason = refusal_reason("rm -rf elsewhere/shortcut/..", cwd=str(tmp_path), root=str(tmp_path / "worktrees"))

    assert reason is not None


def git(folder: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(folder), *identity, *arguments], capture_output=True, check=True)  # noqa: S603, S607 git from the test's PATH on its own folders


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    made = tmp_path / "clone"
    made.mkdir()
    git(made, "init", "-q", "-b", "main")
    git(made, "commit", "-q", "--allow-empty", "-m", "Start")
    for tree in ("tester/notes-line", "other/notes-line", "tester/old-task"):
        git(made, "worktree", "add", "-q", "--detach", str(tmp_path / "worktrees" / tree))
    return made


def forced_removals_recorded(command: str, cwd: Path, root: Path) -> list[str]:
    record = root.parent / "worktree-runs.jsonl"
    record.unlink(missing_ok=True)
    refusal_reason(command, record, cwd=str(cwd), root=str(root))
    return json.loads(record.read_text())["forced_removals"]


@pytest.mark.parametrize(
    ("command", "removed"),
    [
        ("git worktree remove --force old-task", ["tester/old-task"]),
        ("git worktree remove --force tester/notes-line", ["tester/notes-line"]),
        ("git worktree remove -f ../worktrees/other/notes-line", ["other/notes-line"]),
        ("git -C ../worktrees/tester/old-task worktree remove -f ../notes-line", ["tester/notes-line"]),
        ("git worktree remove --force notes-line", []),
        ("git worktree remove --force anything/../old-task", []),
        ("git worktree remove ../worktrees/tester/old-task", []),
        ("git worktree remove --force old-task notes-line", []),
        ("git worktree remove -f -- old-task -backup", []),
        ("git worktree remove --bogus -f old-task", []),
        ("git worktree remove -f --no-force old-task", []),
        ("git worktree remove --forc -- old-task", ["tester/old-task"]),
        ("git worktree remove old-task -ff", ["tester/old-task"]),
    ],
)
def test_blocker_records_only_the_worktree_git_itself_would_remove_by_force(clone: Path, command: str, removed: list[str]) -> None:
    root = clone.parent / "worktrees"

    recorded = forced_removals_recorded(command, clone, root)

    assert recorded == [str(root.resolve() / tree) for tree in removed]


def test_blocker_reads_a_suffix_against_the_worktrees_of_the_clone_named_by_dash_c(clone: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-clone"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")

    recorded = forced_removals_recorded(f"git -C {other} worktree remove --force old-task", clone, tmp_path / "worktrees")

    assert recorded == []


@pytest.fixture
def worktrees(tmp_path: Path) -> Path:
    for task in ("notes-line", "old-task"):
        (tmp_path / "worktrees" / "tester" / task / "build").mkdir(parents=True)
    (tmp_path / "staging[old]" / "cache").mkdir(parents=True)
    return tmp_path


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ../../../work*",
        "rm -rf ../../../work*/tester/notes-line",
        "rm -rf */../../old-task",
        "rm -rf b*/../../old-task",
        "rm -rf sh*/old-task",
    ],
)
def test_blocker_judges_a_glob_by_what_it_matches_wherever_that_leads(worktrees: Path, command: str) -> None:
    tree = worktrees / "worktrees" / "tester" / "notes-line"
    (tree / "shortcut").symlink_to(tree.parent, target_is_directory=True)

    assert refusal_reason(command, cwd=str(tree), root=str(worktrees / "worktrees")) is not None


def test_blocker_reads_brackets_in_a_path_that_matches_nothing_as_the_literal_name(worktrees: Path) -> None:
    command = f"rm -rf {worktrees}/staging[old]/cache"

    assert refusal_reason(command, cwd=str(worktrees), root=str(worktrees / "worktrees")) is None


@pytest.fixture
def shortcut(worktrees: Path) -> Path:
    elsewhere = worktrees / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "shortcut1").symlink_to(worktrees / "worktrees" / "tester", target_is_directory=True)
    return elsewhere


@pytest.mark.parametrize("quoted", ["'shortcut[1]'/notes-line", '"shortcut?"/notes-line', "shortcut\\?/notes-line"])
def test_blocker_never_expands_a_quoted_or_escaped_glob(worktrees: Path, shortcut: Path, quoted: str) -> None:
    assert refusal_reason(f"rm -rf {quoted}", cwd=str(shortcut), root=str(worktrees / "worktrees")) is None


@pytest.mark.parametrize("unquoted", ["shortcut[1]/notes-line", '"shortcut"?/notes-line'])
def test_blocker_expands_an_unquoted_glob_even_beside_a_quoted_part(worktrees: Path, shortcut: Path, unquoted: str) -> None:
    assert refusal_reason(f"rm -rf {unquoted}", cwd=str(shortcut), root=str(worktrees / "worktrees")) is not None


TASK_WORK_IN_A_PRIMARY_CHECKOUT = [
    "git commit -qam 'Add the line'",
    "git commit --amend --no-edit",
    "git switch work/notes-line",
    "git switch -c work/notes-line",
    "git checkout -b work/notes-line",
    "git checkout -qB work/notes-line",
    "git checkout main",
    "git checkout main --",
    "git checkout -",
    "git checkout --detach",
    "git checkout -d",
    "git checkout -d main",
    "git checkout notes",
    "git checkout feature",
    "gh pr checkout 12",
    "gh -R owner/repo pr checkout 12",
    "gh pr -R owner/repo checkout 12",
    "gh --repo=owner/repo pr checkout -b work/x 12",
    "bash -c 'git switch work/notes-line'",
    "env GIT_TRACE=1 git commit -m x",
    "git commit --dry-run --no-dry-run -m x",
    "git commit -m '--dry-run'",
    "git commit -qm--dry-run",
    "git commit -m -h",
    "git commit -F --help",
    "git commit -qam x -- -h",
    "git checkout --conflict merge notes",
    "git checkout main...notes",
    "git checkout ...notes",
    "git checkout --no-guess --guess feature",
    "mv hotfix hotfix.old && git checkout hotfix",
    "rm hotfix; git checkout hotfix",
    "mv release old-release && git checkout release",
    "(cd sub && ls) && git checkout feature",
    "cd sub && git checkout feature",
]
READS_AND_FILE_RESTORES_IN_A_PRIMARY_CHECKOUT = [
    "git status",
    "git log --oneline -5",
    "git diff HEAD",
    "git fetch origin",
    "git branch --list",
    "git checkout",
    "git checkout notes.txt",
    "git checkout -- notes.txt",
    "git checkout HEAD notes.txt",
    "git checkout HEAD -- notes.txt",
    "git checkout main -- notes.txt",
    "git checkout removed.txt",
    "git checkout dangling",
    "git checkout '*.txt'",
    "git checkout '*'",
    "git checkout hotfix",
    "git checkout --no-guess hotfix",
    "git checkout --guess --no-guess feature",
    "git checkout release",
    "git status && ls; git checkout hotfix",
    "git checkout -p",
    "git switch --help",
    "git commit -h",
    "git commit --dry-run",
    "git commit --no-dry-run --dry-run -m x",
    "git commit --short",
    "git commit --porcelain --no-dry-run",
    "git commit --long",
    "git commit -z",
    "git checkout --conflict merge -- notes.txt",
    "gh pr checkout --help",
    "gh pr view 12",
]


@pytest.fixture
def tracked(clone: Path) -> Path:
    (clone / "release").mkdir()
    (clone / "sub").mkdir()
    for name in ("notes.txt", "removed.txt", "notes", "hotfix", "release/notes.md", "sub/feature"):
        (clone / name).write_text(f"{name}\n")
    git(clone, "add", "notes.txt", "removed.txt", "notes", "hotfix", "release", "sub")
    git(clone, "commit", "-q", "-m", "Notes")
    git(clone, "branch", "notes")
    for remote in ("feature", "hotfix", "release"):
        git(clone, "update-ref", f"refs/remotes/origin/{remote}", "HEAD")
    (clone / "removed.txt").unlink()
    (clone / "dangling").symlink_to(clone / "nowhere")
    return clone


@pytest.mark.parametrize("command", TASK_WORK_IN_A_PRIMARY_CHECKOUT)
def test_blocker_refuses_a_commit_or_branch_switch_in_a_primary_checkout_and_names_the_script(tracked: Path, command: str) -> None:
    reason = refusal_reason(command, cwd=str(tracked), root=str(tracked.parent / "worktrees"))

    assert reason is not None
    assert f"in {tracked.resolve()}, a primary checkout" in reason
    assert f"python3 {SCRIPTS / 'worktree.py'} add TASK [--branch BRANCH]" in reason


def test_blocker_refuses_a_guessed_branch_after_a_command_that_could_move_the_file_and_names_the_restore(tracked: Path) -> None:
    reason = refusal_reason("mv hotfix hotfix.old && git checkout hotfix", cwd=str(tracked), root=str(tracked.parent / "worktrees"))

    assert reason is not None
    assert "git checkout -- hotfix, or git restore hotfix" in reason


@pytest.mark.parametrize("command", READS_AND_FILE_RESTORES_IN_A_PRIMARY_CHECKOUT)
def test_blocker_allows_reads_and_file_restores_in_a_primary_checkout(tracked: Path, command: str) -> None:
    assert refusal_reason(command, cwd=str(tracked), root=str(tracked.parent / "worktrees")) is None


@pytest.mark.parametrize(
    "command",
    [
        "git -C {clone} commit -m x",
        "cd {clone} && git switch -c x",
        "cd -- {clone} && git commit -m x",
        "cd -P -- {clone} && git commit -m x",
        "env -C {clone} git commit -m x",
        "env --chdir={clone} git switch -c x",
        "env -C{clone} GIT_TRACE=1 git commit -m x",
    ],
)
def test_blocker_refuses_task_work_aimed_at_a_primary_checkout_from_another_folder(clone: Path, command: str) -> None:
    elsewhere = clone.parent / "elsewhere"
    elsewhere.mkdir()

    assert refusal_reason(command.format(clone=clone), cwd=str(elsewhere)) is not None


def linked_tree(clone: Path) -> Path:
    return clone.parent / "worktrees" / "tester" / "notes-line"


def git_folder_of(tree: Path) -> str:
    asked = ["git", "-C", str(tree), "rev-parse", "--absolute-git-dir"]
    return subprocess.run(asked, capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603 git from the test's PATH on its own folders


@pytest.mark.parametrize(
    "command",
    [
        "git --git-dir={clone}/.git --work-tree={clone} commit -m x",
        "git --git-dir {clone}/.git --work-tree {clone} switch -c x",
        "GIT_DIR={clone}/.git GIT_WORK_TREE={clone} git commit -m x",
        "env GIT_DIR={clone}/.git GIT_WORK_TREE={clone} git switch -c x",
        "GIT_DIR={clone}/.git bash -c 'git commit -m x'",
    ],
)
def test_blocker_refuses_task_work_a_linked_worktree_aims_at_the_primary_repository(clone: Path, command: str) -> None:
    tree = linked_tree(clone)

    assert refusal_reason(command.format(clone=clone), cwd=str(tree)) is not None


@pytest.mark.parametrize(
    "command",
    [
        "git --git-dir={gitdir} --work-tree={tree} commit -m x",
        "GIT_DIR={gitdir} GIT_WORK_TREE={tree} git switch -c x",
        "env GIT_DIR={gitdir} GIT_WORK_TREE={tree} git commit -m x",
    ],
)
def test_blocker_allows_task_work_the_primary_checkout_aims_at_a_linked_worktree(clone: Path, command: str) -> None:
    tree = linked_tree(clone)

    assert refusal_reason(command.format(gitdir=git_folder_of(tree), tree=tree), cwd=str(clone)) is None


@pytest.mark.parametrize(
    "command", ["git commit -qam 'Add the line'", "git switch -c work/x", "git checkout -b work/x", "gh pr checkout 12"]
)
def test_blocker_allows_task_work_in_a_linked_worktree(clone: Path, command: str) -> None:
    tree = linked_tree(clone)

    assert refusal_reason(command, cwd=str(tree), root=str(clone.parent / "worktrees")) is None
    assert refusal_reason(f"cd {tree} && {command}", cwd=str(clone), root=str(clone.parent / "worktrees")) is None


@pytest.mark.parametrize(
    "command",
    [
        "cd {tree}; f(){{ (cd {clone}; git status); }}; f; git add -A && git commit -m x",
        "cd {tree}; (cd {clone} && git log -1); git commit -m x",
        "cd {tree} && (cd {clone}; (cd sub; ls); git status) && git commit -m x",
        "cd {tree}; head=$(cd {clone} && git rev-parse HEAD); git commit -m x",
        'cd {tree}; echo "at $(cd {clone} && git rev-parse HEAD)"; git commit -m x',
        "cd {tree}; diff <(cd {clone} && git status) notes; git commit -m x",
        "W={tree}; cd $W; l(){{ (cd {clone}; git status); }}; l; git add -A && git commit -m x",
    ],
)
def test_blocker_allows_a_commit_in_a_linked_worktree_after_a_cd_that_did_not_move_it(clone: Path, command: str) -> None:
    given = command.format(tree=linked_tree(clone), clone=clone)

    assert refusal_reason(given, cwd=str(clone)) is None


@pytest.mark.parametrize(
    "command",
    [
        "cd {tree}; (cd {clone}; git commit -m x)",
        "cd {tree}; out=$(cd {clone} && git commit -m x)",
        "cd {tree}; f(){{ (cd {clone}; git commit -m x); }}; f",
        "cd {tree}; f(){{ cd {clone}; }}; f; git commit -m x",
        "cd {clone}; f(){{ git commit -m x; }}; trap f EXIT",
        "report() {{ cd {tree} && git status; }}; cd {clone}; report | tee log; git commit -m x",
        "f(){{ cd {clone}; }}; cd {tree}; (cd {clone}; ls); f; git commit -m x",
        "(cd {clone}; ls); f(){{ git commit -m x; }}; cd {clone}; f",
        "cd {clone}; {{ cd {tree}; ls; }} | cat; (cd {clone}; ls); git commit -m x",
        "cd {clone}; if false; then cd {tree}; fi; (cd {clone}; ls); git commit -m x",
        "cd {tree}; (cd {clone}; ls); pushd {clone}; git commit -m x",
        "cd {tree}; (cd {clone}; ls); builtin cd {clone}; git commit -m x",
        "cd $(echo {clone}); (cd {clone}; ls); git commit -m x",
        "W={clone}; cd $W; (cd {clone}; ls); git commit -m x",
        "W={clone}; f(){{ W={tree}; }}; cd $W; (cd {clone}; ls); git commit -m x",
        "W={tree}; for W in {clone}; do ls; done; cd $W; (cd {clone}; ls); git commit -m x",
        'cd {tree}; cd "$(cd {clone} && pwd)" && git commit -m x',
    ],
)
def test_blocker_still_refuses_a_commit_in_the_primary_checkout_when_a_cd_is_scoped_or_cannot_be_followed(
    clone: Path, command: str
) -> None:
    tree = linked_tree(clone)

    reason = refusal_reason(command.format(tree=tree, clone=clone), cwd=str(tree))

    assert reason is not None
    assert f"in {clone.resolve()}, a primary checkout" in reason


@pytest.mark.parametrize(
    "command",
    [
        "(cd /tmp && pwd) && rm -rf job",
        "(cd /tmp; ls); rm -rf job",
        "at=$(cd /tmp && pwd); rm -rf job",
        "diff <(cd /tmp && ls) notes; rm -rf job",
        "cd /tmp; (cd {folder} && rm -rf job)",
        "bash -c '(cd /tmp; ls); rm -rf job'",
    ],
)
def test_blocker_refuses_a_removal_of_a_worktree_after_a_cd_that_did_not_move_it(tmp_path: Path, command: str) -> None:
    folder = tmp_path / "worktrees" / "tester"
    (folder / "job").mkdir(parents=True)

    assert refusal_reason(command.format(folder=folder), cwd=str(folder), root=str(tmp_path / "worktrees")) is not None


@pytest.mark.parametrize("command", ["cd /tmp && rm -rf job", "(cd /tmp && rm -rf job)", "(cd {folder}; ls); rm -rf job"])
def test_blocker_allows_a_removal_that_runs_away_from_the_worktrees(tmp_path: Path, command: str) -> None:
    folder = tmp_path / "worktrees" / "tester"
    (folder / "job").mkdir(parents=True)
    cwd = tmp_path if command.startswith("(cd {folder}") else folder

    assert refusal_reason(command.format(folder=folder), cwd=str(cwd), root=str(tmp_path / "worktrees")) is None


def test_blocker_refuses_a_commit_in_a_primary_checkout_after_a_subshell_visits_a_worktree(clone: Path) -> None:
    command = f"cd {clone}; (cd {linked_tree(clone)}; git status); git commit -m x"

    assert refusal_reason(command, cwd=str(clone)) is not None


def test_blocker_judges_a_removal_in_a_function_where_a_trap_would_run_it(tmp_path: Path) -> None:
    folder = tmp_path / "worktrees" / "tester"
    (folder / "job").mkdir(parents=True)
    command = "cleanup() { rm -rf job; }; trap cleanup EXIT; (cd /tmp && cleanup)"

    assert refusal_reason(command, cwd=str(folder), root=str(tmp_path / "worktrees")) is not None


def test_blocker_records_a_refused_commit_in_a_primary_checkout(clone: Path) -> None:
    record = clone.parent / "worktree-runs.jsonl"

    refusal_reason("git commit -m x", record, cwd=str(clone))

    assert json.loads(record.read_text())["decision"] == "refused"


@pytest.fixture
def partial_clone(tmp_path: Path) -> tuple[Path, str, Path]:
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q", "-b", "main")
    git(source, "config", "uploadpack.allowFilter", "true")
    (source / "old.txt").write_text("old\n")
    git(source, "add", "old.txt")
    git(source, "commit", "-q", "-m", "Old")
    git(source, "rm", "-q", "old.txt")
    git(source, "commit", "-q", "-m", "Gone")
    asked = ["git", "-C", str(source), "rev-parse", "HEAD~1:old.txt"]
    old_blob = subprocess.run(asked, capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603 git from the test's PATH on its own folders
    partial = tmp_path / "partial"
    git(tmp_path, "clone", "-q", "--filter=blob:none", f"file://{source}", str(partial))
    fetched = tmp_path / "fetched"
    upload_pack = tmp_path / "upload-pack"
    upload_pack.write_text(f"#!/bin/sh\ntouch {fetched}\nexit 1\n")
    upload_pack.chmod(0o755)
    git(partial, "config", "remote.origin.uploadpack", str(upload_pack))
    return partial, old_blob, fetched


def recording_git(folder: Path) -> tuple[dict[str, str], Path]:
    asked = folder / "asked.log"
    wrapper = folder / "recording-bin" / "git"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\necho "$@" >> {asked}\nexec {shutil.which("git")} "$@"\n')
    wrapper.chmod(0o755)
    asked.touch()
    return {"PATH": f"{wrapper.parent}:/usr/bin:/bin"}, asked


def has_the_object(clone: Path, object_id: str) -> bool:
    asked = ["git", "-C", str(clone), "cat-file", "-e", object_id]
    return subprocess.run(asked, env=os.environ | {"GIT_NO_LAZY_FETCH": "1"}, capture_output=True, check=False).returncode == 0  # noqa: S603 git from the test's PATH on its own folders


def test_blocker_asks_about_a_missing_object_in_a_partial_clone_without_fetching_it(
    partial_clone: tuple[Path, str, Path], tmp_path: Path
) -> None:
    partial, old_blob, fetched = partial_clone
    environment, asked = recording_git(tmp_path)
    assert not has_the_object(partial, old_blob)

    refusal_reason(f"git checkout {old_blob}", cwd=str(partial), root=str(tmp_path / "worktrees"), environment=environment)

    assert f"rev-parse --verify --quiet --end-of-options {old_blob}^{{commit}}" in asked.read_text()
    assert not fetched.exists()
    assert not has_the_object(partial, old_blob)
    unrestricted = ["git", "-C", str(partial), "rev-parse", "--verify", "--quiet", f"{old_blob}^{{commit}}"]
    subprocess.run(unrestricted, capture_output=True, check=False)  # noqa: S603 git from the test's PATH on its own folders
    assert fetched.exists()


def broken_git(folder: Path, script: str | None) -> dict[str, str]:
    folder.mkdir()
    if script is not None:
        (folder / "git").write_text(f"#!/bin/sh\n{script}\n")
        (folder / "git").chmod(0o755)
    return {"PATH": str(folder)}


@pytest.mark.parametrize(
    ("script", "said"),
    [
        ("kill -KILL $$", "stopped by signal 9"),
        (None, "could not start"),
        ("echo nonsense", "answered 'nonsense\\n'"),
        ("echo 'fatal: unable to read config' >&2; exit 128", "exited 128: fatal: unable to read config"),
    ],
)
@pytest.mark.parametrize("command", ["git commit -m x", "git switch -c x", "git checkout notes", "gh pr checkout 12"])
def test_blocker_refuses_task_work_when_its_git_probe_fails_and_says_the_probe_failed(
    tmp_path: Path, script: str | None, said: str, command: str
) -> None:
    reason = refusal_reason(command, cwd=str(tmp_path), environment=broken_git(tmp_path / "bin", script))

    assert reason is not None
    assert "Git probe failed" in reason
    assert said in reason


def test_blocker_refuses_a_commit_git_would_refuse_to_judge_for_dubious_ownership(tmp_path: Path) -> None:
    dubious = broken_git(tmp_path / "bin", f"echo \"fatal: detected dubious ownership in repository at '{tmp_path}'\" >&2; exit 128")

    reason = refusal_reason("git -c safe.directory='*' commit -m x", cwd=str(tmp_path), environment=dubious)

    assert reason is not None
    assert "Git probe failed" in reason
    assert "dubious ownership" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git status && git log",
        "git commit --dry-run",
        "git commit --short",
        "git checkout -- notes.txt",
        "git checkout HEAD -- notes.txt",
        "git checkout -p",
    ],
)
def test_blocker_asks_git_nothing_for_reads_and_restores_so_a_broken_git_never_refuses_them(tmp_path: Path, command: str) -> None:
    assert refusal_reason(command, cwd=str(tmp_path), environment=broken_git(tmp_path / "bin", "kill -KILL $$")) is None


def the_blocker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("refuse_raw_worktree", BLOCKER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_blocker_refuses_once_its_one_deadline_for_asking_git_is_spent(clone: Path) -> None:
    blocker = the_blocker()
    vars(blocker)["DEADLINE"] = time.monotonic() - 1

    actions = blocker.raw_worktree_actions("git commit -m x", blocker.Target(clone))

    assert [action.probe_failure for action in actions] == [
        f"git rev-parse gave no answer within the blocker's {blocker.HOOK_SECONDS} seconds"
    ]


def test_blocker_stops_asking_git_after_the_first_refused_command(clone: Path, tmp_path: Path) -> None:
    environment, asked = recording_git(tmp_path)

    reason = refusal_reason("git commit -m x && git commit -m y; git switch -c z", cwd=str(clone), environment=environment)

    assert reason is not None
    assert asked.read_text().count("rev-parse --path-format=absolute") == 1


def test_blocker_allows_a_switch_in_a_linked_worktree_without_asking_about_revisions(clone: Path, tmp_path: Path) -> None:
    environment, asked = recording_git(tmp_path)

    reason = refusal_reason("git checkout main", cwd=str(linked_tree(clone)), environment=environment)

    assert reason is None
    questions = asked.read_text()
    assert "rev-parse --path-format=absolute" in questions
    assert "--verify" not in questions
    assert "for-each-ref" not in questions

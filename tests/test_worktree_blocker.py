import json
import subprocess
import sys
from pathlib import Path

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


def refusal_reason(command: object, record: Path | None = None, cwd: str = "/evidence/clone", root: str = ROOT) -> str | None:
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
    env = {"PATH": "/usr/bin:/bin", "AGENT_WORKTREE_ROOT": root} | ({"WORKTREE_RECORD": str(record)} if record else {})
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


def test_blocker_records_the_worktrees_it_refused_to_remove_by_force(tmp_path: Path) -> None:
    record = tmp_path / "worktree-runs.jsonl"
    commands = [
        "cd /evidence/worktrees/tester && git worktree remove --force notes-line",
        "git -C /evidence/worktrees/tester worktree remove -f other",
        "git worktree remove --force /evidence/worktrees/tester/absolute",
        "git worktree remove /evidence/worktrees/tester/unforced",
    ]

    for command in commands:
        refusal_reason(command, record)

    runs = [json.loads(line) for line in record.read_text().splitlines()]
    assert [run["forced_removals"] for run in runs] == [
        ["/evidence/worktrees/tester/notes-line", "notes-line"],
        ["/evidence/worktrees/tester/other", "other"],
        ["/evidence/worktrees/tester/absolute"],
        [],
    ]


def test_blocker_records_a_relative_path_as_git_may_read_it_a_unique_suffix_of_a_worktree(tmp_path: Path) -> None:
    record = tmp_path / "worktree-runs.jsonl"

    refusal_reason("git worktree remove --force tester/notes-line", record)

    assert json.loads(record.read_text())["forced_removals"] == ["/evidence/clone/tester/notes-line", "tester/notes-line"]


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
    command = f"rm -rf '{worktrees}/staging[old]/cache'"

    assert refusal_reason(command, cwd=str(worktrees), root=str(worktrees / "worktrees")) is None


def test_blocker_reads_a_command_given_as_an_argument_list() -> None:
    assert refusal_reason(["bash", "-c", "git worktree remove --force x"]) is not None


def test_blocker_records_each_decision_in_the_worktree_record(tmp_path: Path) -> None:
    record = tmp_path / "worktree-runs.jsonl"

    refusal_reason("git worktree list", record)
    refusal_reason("git worktree remove x", record)

    runs = [json.loads(line) for line in record.read_text().splitlines()]
    assert [(run["script"], run["action"], run["decision"], run["command"]) for run in runs] == [
        (str(BLOCKER), "command", "allowed", "git worktree list"),
        (str(BLOCKER), "command", "refused", "git worktree remove x"),
    ]

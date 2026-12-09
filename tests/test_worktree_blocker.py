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


def refusal_reason(command: object, record: Path | None = None) -> str | None:
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/evidence/clone"})
    env = {"PATH": "/usr/bin:/bin", "AGENT_WORKTREE_ROOT": ROOT} | ({"WORKTREE_RECORD": str(record)} if record else {})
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

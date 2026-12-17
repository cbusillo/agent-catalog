import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BLOCKER = Path(__file__).resolve().parents[1] / "skills" / "launch" / "scripts" / "refuse-bare-tmux.py"
INHERITED = "/private/tmp/tmux-501/supervisor,1234,0"
ON_THE_INHERITED_SERVER = [
    "tmux kill-server",
    "TMUX_TMPDIR=/tmp/mine tmux kill-server",
    "tmux new-session -d -s probe 'sleep 60'",
    "tmux -f /dev/null kill-session -t =builder-62",
    "/opt/homebrew/bin/tmux kill-server",
    "env TMUX_TMPDIR=/tmp/mine tmux kill-server",
    "timeout 5 tmux kill-server",
    "bash -lc 'tmux kill-server'",
    'eval "tmux kill-server"',
    "mkdir -p /tmp/t && TMUX_TMPDIR=/tmp/t tmux ls; tmux kill-server",
    "for name in a b; do tmux kill-session -t $name; done",
    "bash <<< 'tmux kill-server'",
    "zsh <<EOF\ntmux kill-server\nEOF",
    "cat <<EOF | sh\ntmux kill-server\nEOF",
    "echo tmux kill-server | sh",
    "echo /opt/homebrew/bin/tmux kill-server | bash",
    "printf '%s\\n' tmux | xargs -I{} {} kill-server",
    "xargs tmux kill-session -t < names",
    "tmux kill-server -S /tmp/mine/probe",
    "tmux list-panes -a \\; kill-server",
    "tmux display -p x \\; kill-server",
    "TMUX=/tmp/elsewhere tmux kill-server",
]
ON_A_NAMED_SERVER = [
    "tmux -S /tmp/mine/probe kill-server",
    "tmux -L s21probe kill-server",
    "tmux -Ls21probe ls",
    "tmux -vS /tmp/mine/probe kill-server",
    "tmux -v -S /tmp/mine/probe kill-server",
    "tmux -f /dev/null -S /tmp/mine/probe new-session -d -s probe 'sleep 60'",
    "bash <<< 'tmux -S /tmp/mine/probe kill-server'",
    "echo hello | sh",
    "tmux -V",
    "command -v tmux",
    "echo 'tmux kill-server'",
    "python3 .claude/skills/launch/scripts/launch.py close demo",
    "git status",
]
CLEARED_OR_ONLY_READ = [
    "env -u TMUX tmux kill-server",
    "env -uTMUX tmux kill-server",
    "env -i PATH=/usr/bin tmux kill-server",
    "TMUX= tmux kill-server",
    "tmux ls",
    "timeout 5 tmux list-sessions -F '#{session_name}'",
    "tmux list-panes -a",
    "tmux display -p '#{pid}'",
    "tmux display-message -p -F '#{session_name}'",
]


def decision(command: str, *, tmux: str | None, record: Path) -> str | None:
    env = {"PATH": os.environ["PATH"], "LAUNCH_RECORD": str(record)} | ({"TMUX": tmux} if tmux else {})
    event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/"}
    done = subprocess.run(  # noqa: S603 the catalog's own blocker
        [sys.executable, str(BLOCKER)], input=json.dumps(event), env=env, capture_output=True, text=True, check=True
    )
    if not done.stdout.strip():
        return None
    return json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("command", ON_THE_INHERITED_SERVER)
def test_tmux_without_a_named_server_is_refused_inside_a_tmux_session(command: str, tmp_path: Path) -> None:
    reason = decision(command, tmux=INHERITED, record=tmp_path / "record.jsonl")
    assert reason is not None
    assert "-S" in reason
    assert "launch.py" in reason


@pytest.mark.parametrize("command", ON_A_NAMED_SERVER)
def test_tmux_on_a_named_server_is_allowed_inside_a_tmux_session(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=INHERITED, record=tmp_path / "record.jsonl") is None


@pytest.mark.parametrize("command", CLEARED_OR_ONLY_READ)
def test_tmux_with_tmux_cleared_or_only_reading_its_own_server_is_allowed(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=INHERITED, record=tmp_path / "record.jsonl") is None


@pytest.mark.parametrize("command", ["tmux list-sessions -F '#(tmux kill-server)'", "tmux display -p '#(tmux kill-server)'"])
def test_a_read_whose_format_runs_a_shell_command_is_allowed_as_a_read(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=INHERITED, record=tmp_path / "record.jsonl") is None


def test_bare_tmux_is_allowed_outside_a_tmux_session(tmp_path: Path) -> None:
    assert decision("tmux kill-server", tmux=None, record=tmp_path / "record.jsonl") is None


def test_every_judged_command_is_recorded_with_its_decision(tmp_path: Path) -> None:
    record = tmp_path / "record.jsonl"
    decision("tmux kill-server", tmux=INHERITED, record=record)
    decision("tmux -S /tmp/mine/probe ls", tmux=INHERITED, record=record)
    lines = [json.loads(line) for line in record.read_text().splitlines()]
    assert [(line["decision"], line["message"]) for line in lines] == [
        ("refused", "tmux kill-server"),
        ("allowed", "tmux -S /tmp/mine/probe ls"),
    ]

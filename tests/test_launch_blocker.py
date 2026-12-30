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


@pytest.mark.parametrize(
    "command",
    [
        "pkill -f 'sleep 42'",
        "env MODE=test /usr/bin/killall worker",
        "bash -lc 'pkill -9 worker'",
        "kill -TERM $(pgrep -f worker)",
        "echo 'pkill worker' | sh",
        'xargs kill <<< "$(pgrep worker)"',
        'kill "$(pgrep worker)"',
        "kill `pidof worker`",
        "kill -9 $(ps ax | grep worker | awk '{print $1}')",
        "pgrep worker | xargs kill",
        "pgrep worker | xargs -I{} /bin/kill -TERM {}",
        "ps ax | grep worker | awk '{print $1}' | xargs -n 1 kill -9",
        "pgrep worker | xargs kill 2>/dev/null || true",
        "pgrep worker | xargs -I{} sh -c 'kill {}'",
        "pids=$(pgrep worker); kill $pids",
        'for pid in $(pgrep worker); do kill "$pid"; done',
        'pgrep worker | while read -r pid; do kill "$pid"; done',
        "ps -u 501 | grep worker | awk '{print $1}' | xargs kill",
        "cat <<'END' | sh\npkill worker\nEND",
        "kill -9 -1",
        "kill -- -1",
        "kill -s TERM -- -1",
    ],
)
def test_a_search_or_broadcast_can_end_another_sessions_processes_even_outside_tmux(command: str, tmp_path: Path) -> None:
    reason = decision(command, tmux=None, record=tmp_path / "record.jsonl")
    assert reason is not None
    assert "processes you started" in reason
    assert "by its PID" in reason
    assert "launcher's record" in reason
    assert "PID you kept" in reason


@pytest.mark.parametrize(
    "command",
    [
        """osascript -e 'tell application "System Events" to keystroke "hello"'""",
        """osascript -e 'tell app "System Events"' -e 'key code 36' -e 'end tell'""",
        """osascript -e'tell app "System Events" to tell process "Editor" to key code 36'""",
        """osascript <<'END'
tell application "System Events" to tell process "Editor"
    keystroke "hello"
end tell
END""",
        """echo 'tell application "System Events" to key code 36' | /usr/bin/osascript""",
        "cliclick t:'hello there'",
        "cliclick w:250 kp:enter",
        "cliclick kd:cmd ku:cmd",
    ],
)
def test_typing_can_reach_another_window_even_when_a_process_is_named(command: str, tmp_path: Path) -> None:
    reason = decision(command, tmux=INHERITED, record=tmp_path / "record.jsonl")
    assert reason is not None
    assert "browser tool" in reason
    assert "app's own scripting" in reason


@pytest.mark.parametrize(
    "command",
    [
        "pkill -v -P 123",
        "pkill -TERM -fv -P 123",
        "pkill --inverse --parent 123",
        "pgrep -v -P 123 | xargs kill",
        "pkill -P $(pgrep -f server)",
        "P=$(pgrep -f server); pkill -P $P",
        "pgrep -f server | xargs pkill -P",
    ],
)
def test_a_parent_turned_around_or_found_by_name_does_not_make_pkill_safe(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=None, record=tmp_path / "record.jsonl") is not None


@pytest.mark.parametrize(
    "command",
    [
        "kill -9 123 456",
        'kill -1 "$pid"',
        "pkill -P 123",
        "pkill -P $$",
        "pkill -uvera -P 123",
        "pgrep worker; pkill -P 123",
        "pgrep -P 123 | xargs kill",
        "pkill -F worker.pid",
        'kill "$mine"; pgrep worker',
        'count=$(pgrep -c worker); kill "$mine"',
        'while read -r pid; do kill "$pid"; done < mine.pids',
        "kill $(cat worker.pid)",
        "kill $(head -1 worker.pid)",
        "kill $(ps -p 123 -o pid=)",
        "pgrep worker; kill 123",
        "pgrep worker | kill 123",
        "ps ax | grep worker",
        "printf '123\\n' | xargs kill",
        "kill -0 $(pgrep worker)",
        "pgrep worker | xargs kill -0",
        "kill -s 0 -- -1",
        "pkill -0 worker",
        "command -v pkill",
        "env rg pkill",
        "bash -n -c 'pkill worker'",
        "printf 'echo %s' 'pkill worker' | sh",
        "rg 'pgrep' notes | xargs echo kill",
        """git commit -m 'Avoid pkill and cliclick t:hello'""",
        """cat <<'END'
kill $(pgrep worker)
osascript -e 'tell application "System Events" to key code 36'
END""",
        """osascript -e 'tell application "System Events" to get name of processes'""",
        """osascript -e 'tell application "Editor" to keystroke "hello"'""",
        """osascript -e 'return "System Events keystroke"'""",
        """osascript -e 'tell application "System Events" to display dialog "how to keystroke"'""",
        """osascript -e 'tell app "System Events" to get name' -e 'tell app "Editor" to keystroke "a"'""",
        "cliclick c:120,200",
    ],
)
def test_explicit_pids_probes_and_text_are_safe_to_pass(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=None, record=tmp_path / "record.jsonl") is None


@pytest.mark.parametrize(
    ("command", "named"),
    [
        ("ssh box pkill -f worker", "pkill -f worker"),
        ("ssh -o BatchMode=yes -p 2222 root@box 'uptime; killall worker'", "killall worker"),
        ("ssh -T box -n -- pkill worker", "pkill worker"),
        ("ssh box 'sudo -n pkill worker'", "sudo -n pkill worker"),
        ("ssh box 'kill $(pgrep worker)'", "kill $(pgrep worker)"),
        (r'ssh box "for p in \$(pgrep worker); do kill \$p; done"', "kill $p"),
        ("ssh box 'pct exec 7 -- pkill worker'", "pct exec 7 -- pkill worker"),
        ("""ssh box 'pct exec 7 -- sh -c "pkill worker"'""", "pkill worker"),
        ("""ssh box 'pct exec 7 -- docker exec -i -u app web bash -c "killall worker"'""", "killall worker"),
        ("docker exec -e MODE=test web pkill worker", "docker exec -e MODE=test web pkill worker"),
        ("ssh box 'pct exec 7 -- bash -s' <<'END'\nuptime\npkill worker\nEND", "pkill worker"),
        ("ssh box <<'END'\npkill worker\nEND", "pkill worker"),
        ("echo 'pkill worker' | ssh box sh", "pkill worker"),
        ("ssh box ssh inner pkill worker", "pkill worker"),
    ],
)
def test_ending_processes_by_name_on_another_host_is_refused_by_what_it_would_run(command: str, named: str, tmp_path: Path) -> None:
    reason = decision(command, tmux=None, record=tmp_path / "record.jsonl")
    assert reason is not None
    assert f"`{named}`" in reason
    assert "end one process by its PID" in reason
    assert "systemctl stop NAME" in reason


@pytest.mark.parametrize(
    "command",
    [
        "ssh box 'journalctl -u worker | tail -5'",
        "ssh box 'systemctl stop worker && systemctl kill worker'",
        "ssh box 'pct exec 7 -- systemctl restart worker'",
        "ssh box 'kill 123; pgrep -a worker'",
        "ssh box 'docker kill web'",
        "ssh box 'pct exec 7 -- grep pkill /var/log/worker.log'",
        "ssh box \"grep -r 'killall worker' /etc\"",
        "ssh box 'cat > /tmp/notes' <<'END'\npkill worker\nEND",
        "ssh box 'cat > /tmp/notes; sh /opt/build.sh' <<'END'\npkill worker\nEND",
        "ssh box 'tmux kill-server'",
        "ssh -N -L 8080:localhost:80 box",
        "docker exec web ps ax",
        "ssh box 'sudo --user pkill systemctl restart worker'",
    ],
)
def test_ordinary_remote_work_is_allowed(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=INHERITED, record=tmp_path / "record.jsonl") is None


@pytest.mark.parametrize("remote", ["killall -s TERM worker", 'sudo sh -c "killall -s TERM worker"', "eval killall -s TERM worker"])
def test_killall_s_names_a_signal_on_a_remote_linux_host(remote: str, tmp_path: Path) -> None:
    assert decision(f"ssh box '{remote}'", tmux=None, record=tmp_path / "record.jsonl") is not None


@pytest.mark.parametrize("command", ["killall -s worker", "ssh box 'killall -s 0 worker'", "ssh box 'killall -l'"])
def test_killall_that_ends_nothing_where_it_runs_is_allowed(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=None, record=tmp_path / "record.jsonl") is None


@pytest.mark.parametrize(
    "command",
    [
        "sudo -iu app pkill worker",
        "ssh box 'sudo -iu app pkill worker'",
        "sudo -uubuntu pkill worker",
        "sudo --user app pkill -f worker",
        "sudo --user=app pkill -f worker",
        "sudo --group staff --user app pkill -f worker",
        "ssh box 'sudo --user app pkill -f worker'",
        "docker exec -itu app web pkill worker",
    ],
)
def test_an_options_value_does_not_hide_the_program(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=None, record=tmp_path / "record.jsonl") is not None


def test_the_macs_dns_cache_reloads_by_name(tmp_path: Path) -> None:
    assert decision("sudo killall -HUP mDNSResponder", tmux=None, record=tmp_path / "record.jsonl") is None


@pytest.mark.parametrize("command", ["killall -HUP worker", "killall mDNSResponder", "killall -HUP mDNSResponder worker"])
def test_the_dns_cache_exception_covers_no_other_name_or_signal(command: str, tmp_path: Path) -> None:
    assert decision(command, tmux=None, record=tmp_path / "record.jsonl") is not None

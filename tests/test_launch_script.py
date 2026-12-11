import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "launch" / "scripts" / "launch.py"
SHARED_SERVER = "/private/tmp/tmux-501/supervisor"
FAILED = 2
FAKE_TMUX = """#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
here = Path(__file__).resolve().parent
state = here / "state"
arguments = sys.argv[1:]
with (here / "calls.jsonl").open("a") as handle:
    inherited = {name: os.environ[name] for name in ("TMUX", "TMUX_PANE") if name in os.environ}
    handle.write(json.dumps({"arguments": arguments, "inherited": inherited}) + "\\n")
if "new-session" in arguments:
    launched = arguments[arguments.index("-F") + 2:]
    if (here / "hold").exists():
        state.write_text("running")
    else:
        own = os.environ | {"TMUX": "/fake/launcher-socket,1,0", "TMUX_PANE": "%0"}
        subprocess.run(launched, env=own, check=False, stdout=subprocess.DEVNULL)
        state.write_text("dead")
    print("%0\\t4242")
elif "list-panes" in arguments:
    now = state.read_text() if state.exists() else "killed"
    if now == "killed":
        sys.stderr.write("can't find session: demo\\n")
        sys.exit(1)
    print("%0\\t" + ("\\t1\\t0" if now == "dead" else "4242\\t0\\t"))
elif "capture-pane" in arguments:
    print("Done. Result: RESULT-1234")
elif "kill-session" in arguments:
    state.write_text("killed")
"""
FAKE_AGENT = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
seen = {name: os.environ[name] for name in ("TMUX", "TMUX_PANE") if name in os.environ}
Path(os.environ["AGENT_SAW"]).write_text(json.dumps({"inherited": seen, "brief": sys.stdin.read()}))
print("Done. Result: RESULT-1234")
"""


def executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def seat(tmp_path: Path) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    executable(tools / "tmux", FAKE_TMUX)
    executable(tools / "claude", FAKE_AGENT)
    (tmp_path / "brief.md").write_text("Reply with the result code.\n")
    return tmp_path


def launch(seat: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{seat / 'bin'}:{os.environ['PATH']}",
        "HOME": str(seat),
        "AGENT_SESSION_ROOT": str(seat / "sessions"),
        "LAUNCH_RECORD": str(seat / "launch.jsonl"),
        "AGENT_SAW": str(seat / "agent-saw.json"),
        "TMUX": f"{SHARED_SERVER},1234,0",
        "TMUX_PANE": "%7",
    }
    command = [sys.executable, str(SCRIPT), *arguments]
    return subprocess.run(command, cwd=seat, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own launcher


def tmux_calls(seat: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in (seat / "bin" / "calls.jsonl").read_text().splitlines()]


def server_of(arguments: list[str]) -> str | None:
    return arguments[arguments.index("-S") + 1] if "-S" in arguments else None


def test_no_launcher_tmux_call_can_reach_the_server_in_an_inherited_tmux_variable(seat: Path) -> None:
    for arguments in (["start", "demo", "--brief", "brief.md"], ["status", "demo"], ["status"], ["close", "demo"]):
        assert launch(seat, *arguments).returncode == 0
    calls = tmux_calls(seat)
    assert calls
    for call in calls:
        assert call["inherited"] == {}
        server = server_of(call["arguments"])  # type: ignore[arg-type]
        assert server is not None
        assert not server.startswith(SHARED_SERVER)


def test_a_launched_agent_sees_no_tmux_variable_pointing_at_any_server(seat: Path) -> None:
    assert launch(seat, "start", "demo", "--brief", "brief.md").returncode == 0
    saw = json.loads((seat / "agent-saw.json").read_text())
    assert saw == {"inherited": {}, "brief": "Reply with the result code.\n"}


def test_close_refuses_a_running_session_and_leaves_it_running(seat: Path) -> None:
    (seat / "bin" / "hold").touch()
    launch(seat, "start", "demo", "--brief", "brief.md")
    closing = launch(seat, "close", "demo")
    assert closing.returncode == 1
    assert "still running" in closing.stdout
    assert launch(seat, "status", "demo").stdout.startswith("demo: running")


def test_close_refuses_a_session_the_launcher_never_started(seat: Path) -> None:
    closing = launch(seat, "close", "demo")
    assert closing.returncode == 1
    assert "launch.py start" in closing.stdout
    assert not (seat / "bin" / "calls.jsonl").exists()


def test_closing_a_closed_session_again_changes_nothing(seat: Path) -> None:
    launch(seat, "start", "demo", "--brief", "brief.md")
    first = launch(seat, "close", "demo")
    assert first.returncode == 0
    assert "RESULT-1234" in first.stdout
    record = (seat / "sessions" / "demo.json").read_text()
    calls = len(tmux_calls(seat))
    again = launch(seat, "close", "demo")
    assert again.returncode == 0
    assert "already closed" in again.stdout
    assert (seat / "sessions" / "demo.json").read_text() == record
    assert len(tmux_calls(seat)) == calls


def test_a_second_start_under_one_name_starts_nothing(seat: Path) -> None:
    launch(seat, "start", "demo", "--brief", "brief.md")
    calls = len(tmux_calls(seat))
    again = launch(seat, "start", "demo", "--brief", "brief.md")
    assert again.returncode == 1
    assert "already launched" in again.stdout
    assert len(tmux_calls(seat)) == calls


def test_a_tmux_failure_is_not_read_as_a_closed_session(seat: Path) -> None:
    launch(seat, "start", "demo", "--brief", "brief.md")
    executable(seat / "bin" / "tmux", "#!/bin/sh\necho 'error connecting to /x (Operation not permitted)' >&2\nexit 1\n")
    closing = launch(seat, "close", "demo")
    assert closing.returncode == FAILED
    assert json.loads((seat / "sessions" / "demo.json").read_text())["closed_at"] is None


def test_a_close_names_the_process_it_closed_though_a_dead_pane_names_none(seat: Path) -> None:
    launch(seat, "start", "demo", "--brief", "brief.md")
    launch(seat, "close", "demo")
    runs = [json.loads(line) for line in (seat / "launch.jsonl").read_text().splitlines()]
    assert [(run["action"], run["pid"]) for run in runs] == [("start", "4242"), ("close", "4242")]

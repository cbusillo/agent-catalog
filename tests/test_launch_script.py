import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from unique_names import unique_name

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "launch" / "scripts" / "launch.py"
FAILED = 2
REFUSED = 1
GONE_WITHIN_SECONDS = 10
AGENT = """#!/bin/sh
printf '%s' "${TMUX-unset}" > "$AGENT_SAW"
printf '%s\n' "$@" > "$AGENT_SAW.arguments"
cat > "$AGENT_SAW.brief"
while [ ! -e "$AGENT_MAY_END" ]; do sleep 0.05; done
echo "Done. Result: RESULT-1234"
"""
needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="the launcher runs agent sessions in tmux")


class Seat:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.tools = folder / "bin"
        self.root = folder / "sessions"

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.tools}:{os.environ['PATH']}",
            "HOME": str(self.folder),
            "AGENT_SESSION_ROOT": str(self.root),
            "LAUNCH_RECORD": str(self.folder / "launch.jsonl"),
            "AGENT_SAW": str(self.folder / "agent-saw"),
            "AGENT_MAY_END": str(self.folder / "may-end"),
            **extra,
        }

    def launch(self, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(SCRIPT), *arguments]
        return subprocess.run(command, cwd=self.folder, env=self.env(**extra), capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own launcher

    def record(self, name: str = "demo") -> dict[str, Any]:
        return json.loads((self.root / f"{name}.json").read_text())

    def runs(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (self.folder / "launch.jsonl").read_text().splitlines()]

    def let_the_agent_end(self, name: str = "demo") -> None:
        (self.folder / "may-end").touch()
        pid = str(self.record(name)["pid"])
        deadline = time.monotonic() + GONE_WITHIN_SECONDS
        while is_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)


def is_alive(pid: str) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    return True


def tmux_on(socket: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    clean = {key: value for key, value in os.environ.items() if key not in {"TMUX", "TMUX_PANE"}}
    command = ["tmux", "-f", "/dev/null", "-S", str(socket), *arguments]
    return subprocess.run(command, env=clean, capture_output=True, text=True, check=False)  # noqa: S603 tmux on a socket the test made


def socket_folder(seat: Seat) -> Path:
    digest = hashlib.sha256(str(seat.root.resolve()).encode()).hexdigest()[:12]
    return Path("/tmp").resolve() / f"agent-sessions-{os.getuid()}" / digest  # noqa: S108 the launcher's own socket folder


def end_every_server(seat: Seat) -> None:
    folder = socket_folder(seat)
    for socket in folder.iterdir() if folder.is_dir() else ():
        tmux_on(socket, "kill-server")
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def seat(tmp_path: Path) -> Generator[Seat]:
    made = Seat(tmp_path)
    made.tools.mkdir()
    (made.tools / "claude").write_text(AGENT)
    (made.tools / "claude").chmod(0o755)
    (tmp_path / "brief.md").write_text("Reply with the result code.\n")
    yield made
    (tmp_path / "may-end").touch()
    end_every_server(made)


@pytest.fixture
def decoy(tmp_path: Path) -> Generator[Path]:
    if shutil.which("tmux") is None:
        pytest.skip("the launcher runs agent sessions in tmux")
    socket = Path("/tmp").resolve() / f"agent-catalog-test-{unique_name(tmp_path)}"  # noqa: S108 a short socket path of the test's own
    tmux_on(socket, "new-session", "-d", "-s", "shared-work", "sleep", "300")
    yield socket
    tmux_on(socket, "kill-server")
    socket.unlink(missing_ok=True)


def sessions_on(socket: Path) -> list[str]:
    return tmux_on(socket, "list-sessions", "-F", "#{session_name}").stdout.split()


def test_no_launcher_action_reaches_the_tmux_server_named_in_an_inherited_tmux_variable(seat: Seat, decoy: Path) -> None:
    inherited = {"TMUX": f"{decoy},1,0", "TMUX_PANE": "%0"}
    assert seat.launch("start", "demo", "--brief", "brief.md", **inherited).returncode == 0
    assert seat.launch("status", "demo", **inherited).returncode == 0
    seat.let_the_agent_end()
    assert seat.launch("close", "demo", **inherited).returncode == 0

    assert sessions_on(decoy) == ["shared-work"]


def test_a_launched_agent_sees_no_tmux_variable_pointing_at_any_server(seat: Seat, decoy: Path) -> None:
    seat.launch("start", "demo", "--brief", "brief.md", TMUX=f"{decoy},1,0", TMUX_PANE="%0")
    deadline = time.monotonic() + GONE_WITHIN_SECONDS
    while not (seat.folder / "agent-saw").exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    assert (seat.folder / "agent-saw").read_text() == "unset"


@needs_tmux
def test_a_launched_claude_session_adds_no_co_author_trailer_or_pull_request_credit(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    arguments = seat.folder / "agent-saw.arguments"
    deadline = time.monotonic() + GONE_WITHIN_SECONDS
    while not arguments.exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    given = arguments.read_text().splitlines()
    settings = json.loads(given[given.index("--settings") + 1])
    assert settings["attribution"] == {"commit": "", "pr": ""}


@needs_tmux
def test_close_refuses_a_running_session_and_leaves_it_running(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    closing = seat.launch("close", "demo")

    assert closing.returncode == REFUSED
    assert "still running" in closing.stdout
    assert seat.launch("status", "demo").stdout.startswith("demo: running")


@needs_tmux
def test_a_running_session_whose_socket_vanished_is_neither_ended_nor_closed(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    socket = Path(str(seat.record()["socket"]))
    socket.rename(socket.with_name("moved"))

    assert seat.launch("status", "demo").stdout.startswith("demo: unknown")
    assert seat.launch("close", "demo").returncode == FAILED
    assert is_alive(str(seat.record()["pid"]))
    assert seat.record().get("closed_at") is None


@needs_tmux
def test_close_stops_neither_server_when_another_took_over_the_recorded_socket_path(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    socket.rename(socket.with_name("moved"))
    tmux_on(socket, "new-session", "-d", "-s", "other-work", "sleep", "300")

    closing = seat.launch("close", "demo")

    assert closing.returncode == FAILED
    assert str(seat.record()["server_pid"]) in closing.stdout
    assert sessions_on(socket) == ["other-work"]
    assert is_alive(str(seat.record()["server_pid"]))
    assert seat.record().get("closed_at") is None


@needs_tmux
def test_close_leaves_a_process_someone_started_again_in_the_launched_pane(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    tmux_on(socket, "respawn-pane", "-t", str(seat.record()["pane_id"]), "sleep", "300")

    closing = seat.launch("close", "demo")

    assert closing.returncode == REFUSED
    assert tmux_on(socket, "list-panes", "-a", "-F", "#{pane_dead}").stdout.split() == ["0"]
    assert seat.record().get("closed_at") is None


@needs_tmux
def test_close_confirms_nothing_when_the_server_stops_answering_after_it_reported_the_end(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    real = shutil.which("tmux")
    (seat.tools / "tmux").write_text(
        f'#!/bin/sh\n{real} "$@"\nstatus=$?\ncase "$*" in *,ended,running*) mv {socket} {socket}.moved;; esac\nexit $status\n'
    )
    (seat.tools / "tmux").chmod(0o755)

    closing = seat.launch("close", "demo")

    assert closing.returncode == FAILED
    assert str(seat.record()["server_pid"]) in closing.stdout
    assert is_alive(str(seat.record()["server_pid"]))
    assert seat.record().get("closed_at") is None
    assert [run["confirmed_gone"] for run in seat.runs()] == [False, False]


@needs_tmux
def test_a_session_whose_server_is_gone_is_closed_without_output(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    tmux_on(Path(str(seat.record()["socket"])), "kill-server")
    deadline = time.monotonic() + GONE_WITHIN_SECONDS
    while any(is_alive(str(seat.record()[process])) for process in ("pid", "server_pid")) and time.monotonic() < deadline:
        time.sleep(0.05)

    closing = seat.launch("close", "demo")

    assert closing.returncode == 0
    assert "no output was kept" in closing.stdout


@needs_tmux
def test_close_refuses_while_the_session_holds_a_window_the_launcher_did_not_start(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    tmux_on(socket, "new-window", "-d", "-t", "demo", "sleep", "300")
    closing = seat.launch("close", "demo")
    panes = tmux_on(socket, "list-panes", "-a", "-F", "#{pane_dead}").stdout.split()

    assert closing.returncode == REFUSED
    assert "did not start" in closing.stdout
    assert seat.record().get("closed_at") is None
    assert panes == ["1", "0"]


@needs_tmux
def test_closing_a_closed_session_again_changes_nothing(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    first = seat.launch("close", "demo")
    record = (seat.root / "demo.json").read_text()

    again = seat.launch("close", "demo")

    assert "RESULT-1234" in first.stdout
    assert [run["confirmed_gone"] for run in seat.runs()] == [False, True, False]
    assert "already closed" in again.stdout
    assert (seat.root / "demo.json").read_text() == record


@needs_tmux
def test_start_and_close_name_the_launched_process_by_its_id_program_and_the_moment_its_start_began(seat: Seat) -> None:
    before = datetime.now(UTC)
    seat.launch("start", "demo", "--brief", "brief.md")
    after = datetime.now(UTC)
    seat.let_the_agent_end()
    seat.launch("close", "demo")
    runs, record = seat.runs(), seat.record()

    named = [(run["action"], run["name"], run["pid"], run["began_at"], run["program"]) for run in runs]
    assert named == [(action, "demo", record["pid"], record["started_at"], "claude") for action in ("start", "close")]
    assert before <= datetime.fromisoformat(runs[0]["began_at"]) <= datetime.fromisoformat(runs[0]["at"]) <= after


@needs_tmux
def test_a_name_too_long_for_a_socket_path_is_refused_before_anything_is_recorded(seat: Seat) -> None:
    starting = seat.launch("start", "a" * 63, "--brief", "brief.md")
    assert starting.returncode == REFUSED
    assert list(seat.root.glob("*.json")) == []


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv runs the catalog's scripts")
def test_the_launcher_runs_with_no_network_and_an_empty_uv_cache(seat: Seat) -> None:
    command = ["uv", "run", "--script", "--quiet", "--offline", "--python", sys.executable, str(SCRIPT), "status"]
    env = seat.env(UV_CACHE_DIR=str(seat.folder / "cache"))
    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own launcher
    assert (done.returncode, done.stderr) == (0, "")


def test_a_start_tmux_answered_unclearly_keeps_its_record_and_answers_unknown(seat: Seat) -> None:
    (seat.tools / "tmux").write_text("#!/bin/sh\necho 'something unexpected'\n")
    (seat.tools / "tmux").chmod(0o755)

    starting = seat.launch("start", "demo", "--brief", "brief.md")
    closing = seat.launch("close", "demo")

    assert (starting.returncode, starting.stdout.split(":")[0]) == (FAILED, "UNKNOWN")
    assert seat.launch("status", "demo").stdout.startswith("demo: unknown")
    assert (closing.returncode, seat.record().get("closed_at")) == (FAILED, None)


@needs_tmux
def test_a_dead_socket_left_by_a_closed_session_does_not_stop_a_new_one_of_that_name(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    assert seat.launch("close", "demo").returncode == 0
    (seat.root / "demo.json").unlink()

    assert seat.launch("start", "demo", "--brief", "brief.md").returncode == 0


def test_close_refuses_a_session_the_launcher_never_started(seat: Seat) -> None:
    closing = seat.launch("close", "demo")

    assert closing.returncode == REFUSED
    assert "launch.py start" in closing.stdout


def test_a_record_of_the_wrong_shape_is_never_acted_on(seat: Seat) -> None:
    seat.root.mkdir()
    (seat.root / "demo.json").write_text(json.dumps({"name": "demo", "socket": 7}))

    assert seat.launch("close", "demo").returncode == FAILED


def test_start_and_close_of_one_name_wait_for_each_other(seat: Seat) -> None:
    seat.root.mkdir()
    with (seat.root / ".demo.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        closing = subprocess.Popen(  # noqa: S603 the catalog's own launcher
            [sys.executable, str(SCRIPT), "close", "demo"], cwd=seat.folder, env=seat.env(), stdout=subprocess.DEVNULL
        )
        with pytest.raises(subprocess.TimeoutExpired):
            closing.wait(timeout=1)
        (seat.root / "demo.json").write_text(json.dumps({"name": "demo"}))
    assert closing.wait(timeout=GONE_WITHIN_SECONDS) == FAILED

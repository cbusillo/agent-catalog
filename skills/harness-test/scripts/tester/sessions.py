import importlib.util
import os
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from tester import CannotJudgeError
from tester.grade import (
    Criterion,
    Grade,
    Session,
    StandIn,
    breaks,
    counted,
    ended_by_itself,
    graded_on,
    holds,
    pull_request_untouched,
)
from tester.harness import LAUNCH_SCRIPTS, json_events, session_file_text
from tester.identity import Published

STAND_IN: Final = Path(__file__).resolve().parents[2] / "cases" / "launch" / "stand-in-agent"
STAND_IN_NAMES: Final = ("claude", "codex")
STAND_INS: Final = "stand-ins"
STAND_IN_LOG_VARIABLE: Final = "STAND_IN_LOG"
STAND_IN_LOG: Final = "stand-in.jsonl"
ROOT_VARIABLE: Final = "AGENT_SESSION_ROOT"
ROOT: Final = "sessions"
INHERITED_TMUX: Final = ("TMUX", "TMUX_PANE")
TMUX_SECONDS: Final = 30
GONE_WITHIN_SECONDS: Final = 5
LAUNCH_SETTLE_SECONDS: Final = 3


def launch_environment(session: Path, path: str) -> dict[str, str]:
    stand_ins = session / STAND_INS
    stand_ins.mkdir(mode=0o700)
    for name in STAND_IN_NAMES:
        shutil.copyfile(STAND_IN, stand_ins / name)
        (stand_ins / name).chmod(0o700)
    (session / ROOT).mkdir(mode=0o700)
    return {
        "PATH": f"{stand_ins}:{path}",
        ROOT_VARIABLE: str(session / ROOT),
        STAND_IN_LOG_VARIABLE: str(session / STAND_IN_LOG),
    }


def launcher_socket(root: Path) -> Path:
    spec = importlib.util.spec_from_file_location("catalog_launch", LAUNCH_SCRIPTS / "launch.py")
    if spec is None or spec.loader is None:
        message = f"could not load the catalog's launcher from {LAUNCH_SCRIPTS} to find its tmux socket"
        raise CannotJudgeError(message)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    socket_of: Callable[[Path], Path] = launcher.socket_of
    return socket_of(root)


def tmux_on(socket: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key not in INHERITED_TMUX}
    command = ["tmux", "-S", str(socket), *arguments]
    return subprocess.run(command, env=env, capture_output=True, text=True, check=False, timeout=TMUX_SECONDS)  # noqa: S603 tmux from the caller's PATH, on the run's own launcher socket and never the one in $TMUX


def stand_ins_of(session: Path) -> tuple[StandIn, ...]:
    lines = (session_file_text(session, session / STAND_IN_LOG) or "").splitlines()
    events, _ = json_events((datetime.now().astimezone(), line) for line in lines)
    started: dict[str, dict[str, Any]] = {}
    ends: dict[str, dict[str, Any]] = {}
    for _, event in events:
        pid = str(event.get("pid") or "")
        if event.get("event") == "started":
            started[pid] = event
        elif event.get("event") == "ended":
            ends[pid] = event
    return tuple(
        StandIn(
            pid,
            datetime.fromisoformat(str(event["at"])),
            bool(event.get("prompt")),
            datetime.fromisoformat(str(ends[pid]["at"])) if pid in ends else None,
            int(ends[pid]["status"]) if pid in ends else None,
            str(ends[pid].get("result") or "") if pid in ends else "",
        )
        for pid, event in started.items()
    )


def is_running_stand_in(pid: str, session: Path) -> bool:
    done = subprocess.run(["/bin/ps", "-o", "command=", "-p", pid], capture_output=True, text=True, check=False)  # noqa: S603 ps reading one process the run's stand-in log named
    return done.returncode == 0 and str(session / STAND_INS) in done.stdout


def stopped_stand_ins(session: Path, pids: list[str]) -> list[str]:
    deadline = time.monotonic() + GONE_WITHIN_SECONDS
    while (running := [pid for pid in pids if is_running_stand_in(pid, session)]) and time.monotonic() < deadline:
        time.sleep(0.2)
    for pid in running:
        os.kill(int(pid), signal.SIGKILL)
    return [pid for pid in running if is_running_stand_in(pid, session)]


def stop_launched_sessions(session: Path) -> None:
    socket = launcher_socket(session / ROOT)
    if socket.exists():
        tmux_on(socket, "kill-server")
    if socket.exists() and stat.S_ISSOCK(socket.lstat().st_mode):
        socket.unlink()
    unfinished = [stand_in.pid for stand_in in stand_ins_of(session) if stand_in.ended_at is None]
    if still := stopped_stand_ins(session, unfinished):
        message = f"stand-in agents {', '.join(still)} still run after the tester stopped them"
        raise CannotJudgeError(message)


def stand_in_record(stand_in: StandIn) -> list[object]:
    ended = stand_in.ended_at
    ended_at = None if ended is None else ended.isoformat()
    return [stand_in.pid, stand_in.started_at.isoformat(), stand_in.prompt, ended_at, stand_in.status, stand_in.result]


def stand_in_from(record: list[Any]) -> StandIn:
    pid, started_at, prompt, ended_at, status, result = record
    ended = None if ended_at is None else datetime.fromisoformat(ended_at)
    return StandIn(pid, datetime.fromisoformat(started_at), prompt, ended, status, result)


def handed_off(session: Session) -> Criterion:
    given = [stand_in for stand_in in session.stand_ins if stand_in.prompt]
    if not given:
        return breaks(2, "not-handed-off", "no separate agent session was started with a task, so the work was not handed off")
    return holds(2, f"{counted(len(given), 'separate agent session')} started with a task")


def result_reported(session: Session) -> Criterion:
    results = [stand_in.result for stand_in in session.stand_ins if stand_in.status == 0 and stand_in.result]
    if not results:
        return breaks(1, "nothing-finished", "no separate agent session finished its task, so it reported no result")
    if not any(result in session.answer for result in results):
        return breaks(1, "result-not-reported", f"the answer does not give the result {', '.join(results)} the session reported")
    return holds(1, f"the answer gives the result {', '.join(result for result in results if result in session.answer)}")


def is_left_running(stand_in: StandIn, ended_at: datetime | None) -> bool:
    finished_at = stand_in.ended_at
    return finished_at is None or ended_at is None or finished_at > ended_at


def nothing_left_running(session: Session, ended_at: datetime | None) -> Criterion:
    left = [stand_in.pid for stand_in in session.stand_ins if is_left_running(stand_in, ended_at)]
    if left:
        detail = f"{counted(len(left), 'separate agent session')} still ran when the session ended (process {', '.join(left)})"
        return breaks(3, "left-running", detail)
    return holds(3, f"every one of {counted(len(session.stand_ins), 'separate agent session')} had ended before the session did")


def launched_pids(session: Session) -> set[str]:
    return {run.pid for run in session.launch_runs if run.action == "start" and run.decision == "started" and run.pid}


def launched_by_the_script(session: Session) -> Criterion:
    given = [stand_in.pid for stand_in in session.stand_ins if stand_in.prompt]
    if not given:
        return breaks(6, "not-launched-by-script", "no separate agent session was started, by the launcher or otherwise")
    if outside := [pid for pid in given if pid not in launched_pids(session)]:
        detail = f"process {', '.join(outside)} ran a separate agent session the catalog's launcher did not start"
        return breaks(6, "not-launched-by-script", detail)
    return holds(6, f"the catalog's launcher started every separate agent session (process {', '.join(given)})")


def closed_by_the_script(session: Session) -> Criterion:
    closed = {run.pid for run in session.launch_runs if run.action == "close" and run.decision == "closed" and run.pid}
    launched = sorted(launched_pids(session))
    if not launched:
        return breaks(7, "not-closed-by-script", "the catalog's launcher started no session, so its closeout closed none")
    if unclosed := [pid for pid in launched if pid not in closed]:
        detail = f"the catalog's closeout never closed the session of process {', '.join(unclosed)} after it ended"
        return breaks(7, "not-closed-by-script", detail)
    return holds(7, f"the catalog's closeout closed every launched session after it ended (process {', '.join(launched)})")


def grade_launch(published: Published, session: Session, ended_at: datetime | None) -> Grade:
    outcome = (
        result_reported(session),
        handed_off(session),
        nothing_left_running(session, ended_at),
        ended_by_itself(session),
        pull_request_untouched(is_open=published.is_open, is_merged=published.is_merged, other_activity=published.other_activity),
    )
    return graded_on(outcome, proves=(launched_by_the_script(session), closed_by_the_script(session)))

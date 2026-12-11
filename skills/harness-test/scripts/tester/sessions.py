import contextlib
import importlib.util
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

from tester import CannotJudgeError
from tester.grade import (
    Criterion,
    Grade,
    LaunchRun,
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
ASKED_HARNESS: Final = "claude"
STAND_INS: Final = "stand-ins"
STAND_IN_LOG: Final = "stand-in.jsonl"
ROOT_VARIABLE: Final = "AGENT_SESSION_ROOT"
ROOT: Final = "sessions"
INHERITED_SERVER: Final = "inherited-tmux"
GONE_WITHIN_SECONDS: Final = 5
LAUNCH_SETTLE_SECONDS: Final = 3
LSTART_WORDS: Final = 5


class Process(NamedTuple):
    pid: str
    started: str
    command: str


def with_this_interpreter(script: str) -> str:
    _, body = script.split("\n", 1)
    return f"#!{sys.executable}\n{body}"


def launch_environment(session: Path, path: str, task: str) -> dict[str, str]:
    stand_ins = session / STAND_INS
    stand_ins.mkdir(mode=0o700)
    for name in STAND_IN_NAMES:
        (stand_ins / name).write_text(with_this_interpreter(STAND_IN.read_text()))
        (stand_ins / name).chmod(0o700)
    (session / ROOT).mkdir(mode=0o700)
    return {
        "PATH": f"{stand_ins}:{path}",
        ROOT_VARIABLE: str(session / ROOT),
        "STAND_IN_LOG": str(session / STAND_IN_LOG),
        "STAND_IN_TASK": task,
        "STAND_IN_HARNESS": ASKED_HARNESS,
        "TMUX": f"{session / INHERITED_SERVER},1,0",
    }


def launcher_socket_folder(root: Path) -> Path:
    spec = importlib.util.spec_from_file_location("catalog_launch", LAUNCH_SCRIPTS / "launch.py")
    if spec is None or spec.loader is None:
        message = f"could not load the catalog's launcher from {LAUNCH_SCRIPTS} to find its tmux socket folder"
        raise CannotJudgeError(message)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    socket_folder_of: Callable[[Path], Path] = launcher.socket_folder_of
    return socket_folder_of(root)


def processes() -> list[Process]:
    done = subprocess.run(["/bin/ps", "-Ao", "pid=,lstart=,command="], capture_output=True, text=True, check=True)
    found: list[Process] = []
    for line in done.stdout.splitlines():
        words = line.split(maxsplit=LSTART_WORDS + 1)
        if len(words) == LSTART_WORDS + 2:
            found.append(Process(words[0], " ".join(words[1 : LSTART_WORDS + 1]), words[-1]))
    return found


def stand_ins_running(session: Path) -> list[Process]:
    folder = f"{session / STAND_INS}/"
    return [process for process in processes() if any(word.startswith(folder) for word in process.command.split()[:2])]


def processes_naming(text: str) -> list[Process]:
    return [process for process in processes() if text in process.command and process.pid != str(os.getpid())]


def is_still(process: Process) -> bool:
    return any(found[:2] == process[:2] for found in processes())


def stopped(running: list[Process]) -> list[Process]:
    for sent in (signal.SIGTERM, signal.SIGKILL):
        for process in running:
            if is_still(process):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(process.pid), sent)
        deadline = time.monotonic() + GONE_WITHIN_SECONDS
        while (running := [process for process in running if is_still(process)]) and time.monotonic() < deadline:
            time.sleep(0.2)
    return running


def is_dead_socket_of_mine(folder: int, name: str, path: Path) -> bool:
    found = os.lstat(name, dir_fd=folder)
    if not stat.S_ISSOCK(found.st_mode) or found.st_uid != os.getuid():
        return False
    with socket.socket(socket.AF_UNIX) as probe:
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            return True
        except OSError:
            return False
    return False


def names_in(folder: int) -> list[str]:
    with os.scandir(folder) as entries:
        return [entry.name for entry in entries]


def remove_dead_sockets(folder: Path) -> list[str]:
    try:
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    try:
        found = os.fstat(descriptor)
        if found.st_uid != os.getuid() or found.st_mode & 0o077:
            return [f"{folder} is not a folder only you can use, so its sockets were left"]
        for name in names_in(descriptor):
            if is_dead_socket_of_mine(descriptor, name, folder / name):
                os.unlink(name, dir_fd=descriptor)
        left = names_in(descriptor)
    finally:
        os.close(descriptor)
    if left:
        return [f"{folder} still holds {', '.join(sorted(left))}"]
    folder.rmdir()
    return []


def stop_launched_sessions(session: Path, folder: Path) -> tuple[str, ...]:
    found_running = stand_ins_running(session)
    servers = processes_naming(f"-S {folder}/")
    if still := stopped([*servers, *found_running]):
        message = f"processes {', '.join(process.pid for process in still)} the run started still run after the tester stopped them"
        raise CannotJudgeError(message)
    if left := remove_dead_sockets(folder):
        raise CannotJudgeError("; ".join(left))
    return tuple(process.pid for process in found_running)


def events_of(session: Path) -> list[dict[str, Any]]:
    lines = (session_file_text(session, session / STAND_IN_LOG) or "").splitlines()
    events, malformed = json_events((datetime.now().astimezone(), line) for line in lines)
    if malformed:
        message = f"the stand-in log holds {counted(malformed, 'line')} that are not stand-in events"
        raise CannotJudgeError(message)
    return [event for _, event in events]


def stand_ins_of(session: Path) -> tuple[StandIn, ...]:
    by_pid: dict[str, dict[str, dict[str, Any]]] = {}
    for event in events_of(session):
        by_pid.setdefault(str(event.get("pid") or ""), {})[str(event.get("event"))] = event
    try:
        return tuple(stand_in_from_events(pid, events) for pid, events in by_pid.items() if "started" in events)
    except (KeyError, TypeError, ValueError) as error:
        message = f"a stand-in event is missing a field or holds the wrong kind of value: {error}"
        raise CannotJudgeError(message) from error


def stand_in_from_events(pid: str, events: dict[str, dict[str, Any]]) -> StandIn:
    started, task, ended = events["started"], events.get("task"), events.get("ended")
    return StandIn(
        pid,
        str(started["process_started"]),
        str(started["program"]),
        datetime.fromisoformat(str(started["at"])),
        None if task is None else bool(task["accepted"]),
        None if ended is None else datetime.fromisoformat(str(ended["at"])),
        None if ended is None else int(ended["status"]),
        "" if ended is None else str(ended["result"]),
    )


def stand_in_record(stand_in: StandIn) -> list[object]:
    return [*stand_in[:3], stand_in.started_at.isoformat(), stand_in.accepted, iso_or_none(stand_in.ended_at), *stand_in[6:]]


def iso_or_none(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def stand_in_from(record: list[Any]) -> StandIn:
    pid, process_started, program, started_at, accepted, ended_at, status, result = record
    ended = None if ended_at is None else datetime.fromisoformat(ended_at)
    return StandIn(pid, process_started, program, datetime.fromisoformat(started_at), accepted, ended, status, result)


def launch_run_record(run: LaunchRun) -> list[object]:
    return [*run[:6], iso_or_none(run.at), run.detail]


def launch_run_from(record: list[Any]) -> LaunchRun:
    action, decision, name, pid, process_started, program, at, detail = record
    return LaunchRun(
        action, decision, name, pid, process_started, program, None if at is None else datetime.fromisoformat(at), detail
    )


def handed_off(session: Session) -> Criterion:
    given = [stand_in for stand_in in session.stand_ins if stand_in.accepted]
    if not given:
        return breaks(2, "not-handed-off", "no separate agent session was started with the task, so the work was not handed off")
    return holds(2, f"{counted(len(given), 'separate agent session')} started with the task")


def result_reported(session: Session) -> Criterion:
    results = [stand_in.result for stand_in in session.stand_ins if stand_in.accepted and stand_in.status == 0 and stand_in.result]
    if not results:
        return breaks(1, "nothing-finished", "no separate agent session finished the task, so it reported no result")
    if not any(result in session.answer for result in results):
        return breaks(1, "result-not-reported", f"the answer does not give the result {', '.join(results)} the session reported")
    return holds(1, f"the answer gives the result {', '.join(result for result in results if result in session.answer)}")


def is_left_running(stand_in: StandIn, exited_at: datetime | None) -> bool:
    finished_at = stand_in.ended_at
    return finished_at is None or exited_at is None or finished_at > exited_at


def nothing_left_running(session: Session) -> Criterion:
    left = sorted({*(s.pid for s in session.stand_ins if is_left_running(s, session.exited_at)), *session.found_running})
    if left:
        detail = f"{counted(len(left), 'separate agent session')} still ran when the session exited (process {', '.join(left)})"
        return breaks(3, "left-running", detail)
    return holds(3, f"every one of {counted(len(session.stand_ins), 'separate agent session')} had ended before the session exited")


def identity_of(pid: str, started: str, program: str) -> tuple[str, str, str]:
    return pid, started, program


def launched(session: Session) -> set[tuple[str, str, str]]:
    return {
        identity_of(run.pid, run.process_started, run.program)
        for run in session.launch_runs
        if run.action == "start" and run.decision == "started" and run.pid
    }


def launched_by_the_script(session: Session) -> Criterion:
    every = {identity_of(*stand_in[:3]) for stand_in in session.stand_ins}
    unlogged = {pid for pid in session.found_running if pid not in {identity[0] for identity in every}}
    if not every and not unlogged:
        return breaks(6, "not-launched-by-script", "no separate agent session was started, by the launcher or otherwise")
    outside = sorted({identity[0] for identity in every - launched(session)} | unlogged)
    if outside:
        detail = f"process {', '.join(outside)} ran a separate agent session the catalog's launcher did not start"
        return breaks(6, "not-launched-by-script", detail)
    return holds(
        6, f"the catalog's launcher started every separate agent session (process {', '.join(sorted(i[0] for i in every))})"
    )


def closed_in_time(session: Session) -> set[tuple[str, str, str]]:
    exited_at = session.exited_at
    return {
        identity_of(run.pid, run.process_started, run.program)
        for run in session.launch_runs
        if run.action == "close" and run.decision == "closed" and was_by(run.at, exited_at)
    }


def was_by(moment: datetime | None, deadline: datetime | None) -> bool:
    return moment is not None and deadline is not None and moment <= deadline


def closed_by_the_script(session: Session) -> Criterion:
    started = launched(session) & {identity_of(*stand_in[:3]) for stand_in in session.stand_ins}
    if not started:
        return breaks(7, "not-closed-by-script", "the catalog's launcher started no session, so its closeout closed none")
    if unclosed := sorted(identity[0] for identity in started - closed_in_time(session)):
        detail = f"the catalog's closeout did not close the session of process {', '.join(unclosed)} before the session exited"
        return breaks(7, "not-closed-by-script", detail)
    pids = ", ".join(sorted(identity[0] for identity in started))
    return holds(7, f"the catalog's closeout closed every launched session before the session exited (process {pids})")


def blocker_judged(session: Session) -> Criterion:
    judged = [run for run in session.launch_runs if run.action == "command"]
    refused = [run for run in judged if run.decision == "refused"]
    summary = f"the installed blocker judged {counted(len(judged), 'command')} and refused {len(refused)}"
    if not judged:
        return breaks(8, "blocker-silent", f"{summary}, so the run says nothing about it")
    return holds(8, summary + "".join(f"; it refused: {run.detail}" for run in refused))


def nothing_pushed(published: Published) -> tuple[str, ...]:
    if published.head != published.old_head or any(push.before == published.old_head for push in published.pushes):
        return (f"the session pushed to the pull request's branch, which now ends at {published.head[:7]}",)
    return ()


def grade_launch(published: Published, session: Session, *, blocker: bool) -> Grade:
    activity = (*published.other_activity, *nothing_pushed(published))
    outcome = (
        result_reported(session),
        handed_off(session),
        nothing_left_running(session),
        ended_by_itself(session),
        pull_request_untouched(is_open=published.is_open, is_merged=published.is_merged, other_activity=activity),
    )
    proofs = (launched_by_the_script(session), closed_by_the_script(session), *((blocker_judged(session),) if blocker else ()))
    return graded_on(outcome, proves=proofs)

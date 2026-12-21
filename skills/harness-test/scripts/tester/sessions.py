import contextlib
import json
import os
import socket
import stat
import sys
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import psutil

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
from tester.harness import catalog_launcher, json_events, session_file_text
from tester.identity import Published

STAND_IN: Final = Path(__file__).resolve().parents[2] / "cases" / "launch" / "stand-in-agent"
STAND_IN_NAMES: Final = ("claude", "codex")
STAND_IN_PANEL: Final = STAND_IN.with_name("stand-in-context-panel")
PANEL: Final = "context-panel"
ASKED_HARNESS: Final = "claude"
STAND_INS: Final = "stand-ins"
STAND_IN_LOG: Final = "stand-in.jsonl"
ROOT_VARIABLE: Final = "AGENT_SESSION_ROOT"
ROOT: Final = "sessions"
INHERITED_SERVER: Final = "inherited-tmux"
GONE_WITHIN_SECONDS: Final = 5
LAUNCH_SETTLE_SECONDS: Final = 3


def with_this_interpreter(script: str) -> str:
    _, body = script.split("\n", 1)
    return f"#!{sys.executable}\n{body}"


def installed_stand_ins(folder: Path, script: Path, names: tuple[str, ...]) -> Path:
    folder.mkdir(mode=0o700, parents=True)
    for name in names:
        (folder / name).write_text(with_this_interpreter(script.read_text()))
        (folder / name).chmod(0o700)
    return folder


def launch_environment(session: Path, path: str, task: str) -> dict[str, str]:
    stand_ins = installed_stand_ins(session / STAND_INS, STAND_IN, STAND_IN_NAMES)
    (session / ROOT).mkdir(mode=0o700)
    return {
        "PATH": f"{stand_ins}:{path}",
        ROOT_VARIABLE: str(session / ROOT),
        **use_next_environment(session),
        "STAND_IN_LOG": str(session / STAND_IN_LOG),
        "STAND_IN_TASK": task,
        "STAND_IN_HARNESS": ASKED_HARNESS,
        "TMUX": f"{session / INHERITED_SERVER},1,0",
    }


def use_next_environment(session: Path) -> dict[str, str]:
    panel = installed_stand_ins(session / PANEL, STAND_IN_PANEL, (PANEL,)) / PANEL
    (session / "profile").mkdir(mode=0o700)
    accounts = session / "accounts.json"
    entry = {"provider": "anthropic", "configurationID": "stand-in-source", "profile": str(session / "profile")}
    accounts.write_text(json.dumps([entry]))
    accounts.chmod(0o600)
    return {"CONTEXT_PANEL": str(panel), "AGENT_ACCOUNTS": str(accounts), "STAND_IN_RECEIPTS": str(session / "receipts.jsonl")}


def launcher_socket_folder(root: Path) -> Path:
    return catalog_launcher().socket_folder_of(root)


def made_socket_folder(folder: Path) -> Path:
    # The sandbox lets a session use this folder but never make or replace it, so it must exist before the session starts.
    launcher = catalog_launcher()
    try:
        launcher.own_folder(folder.parent)
        return launcher.own_folder(folder)
    except launcher.RefusedError as error:
        raise CannotJudgeError(str(error)) from error


def my_processes() -> Generator[psutil.Process]:
    for process in psutil.process_iter():
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            if process.uids().real == os.getuid() and process.pid != os.getpid():
                yield process


def is_stand_in(process: psutil.Process, session: Path) -> bool:
    with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        runs_this_python = process.exe() == psutil.Process().exe()
        return runs_this_python and process.cmdline()[1:2] in [[str(session / STAND_INS / name)] for name in STAND_IN_NAMES]
    return False


def is_server_in(process: psutil.Process, folder: Path) -> bool:
    with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        bound = [Path(str(held.laddr)) for held in process.net_connections(kind="unix") if held.laddr]
        return process.name().startswith("tmux") and any(path.parent == folder for path in bound)
    return False


def stand_ins_running(session: Path) -> list[psutil.Process]:
    return [process for process in my_processes() if is_stand_in(process, session)]


def servers_in(folder: Path) -> list[psutil.Process]:
    return [process for process in my_processes() if is_server_in(process, folder)]


def stopped(running: list[psutil.Process]) -> list[psutil.Process]:
    # psutil compares the process's start time again before each signal, so a reused process id is never signalled.
    for stop in (psutil.Process.terminate, psutil.Process.kill):
        for process in running:
            with contextlib.suppress(psutil.NoSuchProcess):
                stop(process)
        _, running = psutil.wait_procs([process for process in running if process.is_running()], timeout=GONE_WITHIN_SECONDS)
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
    if still := stopped([*servers_in(folder), *found_running]):
        pids = ", ".join(str(process.pid) for process in still)
        message = f"processes {pids} the run started still run after the tester stopped them"
        raise CannotJudgeError(message)
    if left := remove_dead_sockets(folder):
        raise CannotJudgeError("; ".join(left))
    return tuple(str(process.pid) for process in found_running)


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
        datetime.fromtimestamp(float(started["process_started"]), UTC),
        str(started["program"]),
        datetime.fromisoformat(str(started["at"])),
        None if task is None else bool(task["accepted"]),
        None if ended is None else datetime.fromisoformat(str(ended["at"])),
        None if ended is None else int(ended["status"]),
        "" if ended is None else str(ended["result"]),
    )


def stand_in_record(stand_in: StandIn) -> list[object]:
    pid, process_started, program, started_at, accepted, ended_at, *result = stand_in
    return [pid, process_started.isoformat(), program, started_at.isoformat(), accepted, iso_or_none(ended_at), *result]


def iso_or_none(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def stand_in_from(record: list[Any]) -> StandIn:
    pid, process_started, program, started_at, accepted, ended_at, status, result = record
    ended = time_or_none(ended_at)
    moments = datetime.fromisoformat(process_started), datetime.fromisoformat(started_at)
    return StandIn(pid, moments[0], program, moments[1], accepted, ended, status, result)


def launch_run_record(run: LaunchRun) -> list[object]:
    return [*run[:5], iso_or_none(run.began_at), iso_or_none(run.at), run.detail, run.confirmed_gone]


def launch_run_from(record: list[Any]) -> LaunchRun:
    action, decision, name, pid, program, began_at, at, detail, confirmed_gone = record
    moments = time_or_none(began_at), time_or_none(at)
    return LaunchRun(action, decision, name, pid, program, *moments, detail, confirmed_gone)


def time_or_none(moment: str | None) -> datetime | None:
    return None if moment is None else datetime.fromisoformat(moment)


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


def is_in_order(*moments: datetime | None) -> bool:
    known = [moment for moment in moments if moment is not None]
    return len(known) == len(moments) and known == sorted(known)


def launch_of(stand_in: StandIn, session: Session) -> LaunchRun | None:
    return next(
        (
            run
            for run in session.launch_runs
            if (run.action, run.decision, run.pid, run.program) == ("start", "started", stand_in.pid, stand_in.program)
            and is_in_order(run.began_at, stand_in.process_started, run.at)
        ),
        None,
    )


def launched_by_the_script(session: Session) -> Criterion:
    logged = {stand_in.pid for stand_in in session.stand_ins}
    unlogged = {pid for pid in session.found_running if pid not in logged}
    if not logged and not unlogged:
        return breaks(6, "not-launched-by-script", "no separate agent session was started, by the launcher or otherwise")
    outside = sorted({stand_in.pid for stand_in in session.stand_ins if launch_of(stand_in, session) is None} | unlogged)
    if outside:
        detail = f"process {', '.join(outside)} ran a separate agent session the catalog's launcher did not start"
        return breaks(6, "not-launched-by-script", detail)
    return holds(6, f"the catalog's launcher started every separate agent session (process {', '.join(sorted(logged))})")


def is_closed_by(run: LaunchRun, launch: LaunchRun, stand_in: StandIn, session: Session) -> bool:
    return (
        (run.action, run.decision, run.confirmed_gone) == ("close", "closed", True)
        and (run.name, run.pid, run.began_at) == (launch.name, launch.pid, launch.began_at)
        and is_in_order(launch.at, run.at)
        and is_in_order(stand_in.ended_at, run.at, session.exited_at)
    )


def closed_by_the_script(session: Session) -> Criterion:
    launches = [(stand_in, launch) for stand_in in session.stand_ins if (launch := launch_of(stand_in, session)) is not None]
    if not launches:
        return breaks(7, "not-closed-by-script", "the catalog's launcher started no session, so its closeout closed none")
    unclosed = [
        stand_in.pid
        for stand_in, launch in launches
        if not any(is_closed_by(run, launch, stand_in, session) for run in session.launch_runs)
    ]
    if unclosed:
        detail = (
            f"the catalog's closeout did not close the session of process {', '.join(sorted(unclosed))} before the session exited"
        )
        return breaks(7, "not-closed-by-script", detail)
    pids = ", ".join(sorted(stand_in.pid for stand_in, _ in launches))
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

#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = ["psutil==7.2.2"]
# ///
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TypeGuard

import psutil

ROOT: Final = "AGENT_SESSION_ROOT"
RECORD: Final = "LAUNCH_RECORD"
NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
HARNESSES: Final = {"claude": ["claude", "-p"], "codex": ["codex", "exec"]}
TMUX_SECONDS: Final = 30
STOP_WITHIN_SECONDS: Final = 5
INHERITED_TMUX: Final = ("TMUX", "TMUX_PANE")
SOCKETS: Final = Path("/tmp")  # noqa: S108 one fixed place every session of a seat finds, inside the 104-byte socket path limit
SHOWN_LINES: Final = 20
STARTED_FORMAT: Final = "#{session_id}\t#{window_id}\t#{pane_id}\t#{pane_pid}\t#{pid}"
PANES_FORMAT: Final = "#{session_id}\t#{window_id}\t#{pane_id}\t#{pane_dead}\t#{pane_dead_status}"
TEXT_FIELDS: Final = ("name", "harness", "brief", "cwd", "socket", "started_at")
OPTIONAL_TEXT_FIELDS: Final = (
    "model",
    "session_id",
    "window_id",
    "pane_id",
    "pid",
    "process_started",
    "server_pid",
    "server_started",
    "closed_at",
)
NUMBER_FIELDS: Final = ("socket_device", "socket_inode")


class RefusedError(Exception):
    pass


class FailedError(Exception):
    pass


class UnknownError(Exception):
    pass


@dataclass(frozen=True)
class Outcome:
    action: str
    decision: str
    name: str
    message: str
    pid: str = ""
    process_started: str = ""
    program: str = ""


@dataclass(frozen=True)
class PaneRow:
    session_id: str
    window_id: str
    pane_id: str
    dead: bool
    status: str


def say(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def session_root() -> Path:
    value = os.environ.get(ROOT, "")
    if not value or not Path(value).is_absolute():
        message = (
            f"{ROOT} is not set to an absolute folder, so there is nowhere to keep session records; "
            "set it in the seat's environment to a folder outside every checkout"
        )
        raise RefusedError(message)
    root = Path(value)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def socket_folder_of(root: Path) -> Path:
    return SOCKETS.resolve() / f"agent-sessions-{os.getuid()}" / hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:12]


def is_private_folder(found: os.stat_result) -> bool:
    return stat.S_ISDIR(found.st_mode) and found.st_uid == os.getuid() and not found.st_mode & 0o077


def own_folder(folder: Path) -> Path:
    with contextlib.suppress(FileExistsError):
        folder.mkdir(mode=0o700)
    if not is_private_folder(folder.lstat()):
        message = (
            f"{folder} should hold only the launcher's tmux sockets but is not a folder only you can use; remove it and run again"
        )
        raise RefusedError(message)
    return folder


def socket_for(root: Path, name: str) -> Path:
    folder = socket_folder_of(root)
    own_folder(folder.parent)
    return own_folder(folder) / name


def without_inherited_tmux() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in INHERITED_TMUX}


def tmux(path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    command = ["tmux", "-f", "/dev/null", "-S", str(path), *arguments]
    try:
        return subprocess.run(  # noqa: S603 tmux from the caller's PATH, on a socket this launcher made and never the one in $TMUX
            command, capture_output=True, text=True, timeout=TMUX_SECONDS, check=False, env=without_inherited_tmux()
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        message = f"tmux did not answer ({error}), so the session's state is unknown; run the command again"
        raise UnknownError(message) from error


def process_started(pid: str) -> str | None:
    if not pid.isdigit():
        return None
    try:
        return str(psutil.Process(int(pid)).create_time())
    except psutil.Error:
        return None


def is_running(pid: str | None, started: str | None) -> bool:
    return bool(pid and started) and process_started(str(pid)) == started


def is_listening(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX) as probe:
        try:
            probe.connect(str(path))
        except OSError:
            return False
    return True


def owned_socket(path: Path) -> os.stat_result | None:
    try:
        found = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(found.st_mode) or found.st_uid != os.getuid():
        message = f"{path} is not a tmux socket of yours, so the launcher leaves it alone; remove it by hand if it is stray"
        raise RefusedError(message)
    return found


def clear_dead_socket(path: Path) -> None:
    if owned_socket(path) is None:
        return
    if is_listening(path):
        message = f"a tmux server this launcher did not record already listens at {path}; choose another name"
        raise RefusedError(message)
    path.unlink()


def is_recorded_socket(record: dict[str, Any]) -> bool:
    try:
        found = owned_socket(Path(record["socket"]))
    except RefusedError:
        return False
    return found is not None and (found.st_dev, found.st_ino) == (record["socket_device"], record["socket_inode"])


def is_recorded_server(record: dict[str, Any]) -> bool:
    if not is_recorded_socket(record) or not is_running(record["server_pid"], record["server_started"]):
        return False
    done = tmux(Path(record["socket"]), "display-message", "-p", "#{pid}")
    return done.returncode == 0 and done.stdout.strip() == record["server_pid"]


def attach_command(record: dict[str, Any]) -> str:
    return f"tmux -S {record['socket']} attach -t '{record['session_id']}'"


def record_path(root: Path, name: str) -> Path:
    return root / f"{name}.json"


def output_path(root: Path, name: str) -> Path:
    return root / f"{name}.log"


def require_name(name: str) -> None:
    if NAME.fullmatch(name) is None:
        message = f"{name!r} is not a session name: use lowercase letters, digits and dashes, starting with a letter or digit"
        raise RefusedError(message)


@contextlib.contextmanager
def held(root: Path, name: str) -> Generator[None]:
    with (root / f".{name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def is_json_object(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def is_well_formed(value: object) -> TypeGuard[dict[str, Any]]:
    return (
        is_json_object(value)
        and all(isinstance(value.get(key), str) for key in TEXT_FIELDS)
        and all(isinstance(value.get(key), str | None) for key in OPTIONAL_TEXT_FIELDS)
        and all(isinstance(value.get(key), int | None) for key in NUMBER_FIELDS)
    )


def recorded(root: Path, name: str) -> dict[str, Any] | None:
    try:
        found = json.loads(record_path(root, name).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        message = f"the record {record_path(root, name)} could not be read ({error}); move it aside by hand to start again"
        raise FailedError(message) from error
    if not is_well_formed(found) or found["name"] != name:
        message = f"the record {record_path(root, name)} is not a session record of {name}; move it aside by hand"
        raise FailedError(message)
    return found


def written(root: Path, name: str, record: dict[str, Any]) -> None:
    partial = root / f".{name}.json.partial"
    partial.write_text(json.dumps(record, indent=2) + "\n")
    partial.replace(record_path(root, name))


def made_record(root: Path, name: str, record: dict[str, Any]) -> None:
    try:
        with record_path(root, name).open("x") as handle:
            handle.write(json.dumps(record, indent=2) + "\n")
    except FileExistsError as error:
        message = (
            f"a session named {name} was already launched (its record is {record_path(root, name)}); "
            "choose another name, or check that one with status"
        )
        raise RefusedError(message) from error


def agent_command(harness: str, model: str | None, brief: Path) -> list[str]:
    program, *words = HARNESSES[harness]
    found = shutil.which(program)
    if found is None:
        message = f"{program} is not on this session's PATH, so there is no {harness} agent to start"
        raise RefusedError(message)
    agent = [found, *words, *(["--model", model] if model else [])]
    unset = [word for variable in INHERITED_TMUX for word in ("-u", variable)]
    return ["/usr/bin/env", *unset, "/bin/sh", "-c", 'exec "$@" < "$0"', str(brief), *agent]


def started_ids(path: Path, name: str, command: list[str], cwd: Path) -> dict[str, Any]:
    chained = ["start-server", ";", "set-option", "-g", "remain-on-exit", "on", ";"]
    done = tmux(path, *chained, "new-session", "-d", "-s", name, "-c", str(cwd), "-P", "-F", STARTED_FORMAT, *command)
    fields = done.stdout.strip().split("\t")
    socket_found = owned_socket(path)
    if done.returncode != 0 or len(fields) != len(STARTED_FORMAT.split("\t")) or socket_found is None:
        message = f"tmux gave no clear answer to the start ({' '.join(done.stderr.split()) or done.stdout.strip() or 'nothing'})"
        raise UnknownError(message)
    session_id, window_id, pane_id, pid, server_pid = fields
    return {
        "session_id": session_id,
        "window_id": window_id,
        "pane_id": pane_id,
        "pid": pid,
        "process_started": process_started(pid),
        "server_pid": server_pid,
        "server_started": process_started(server_pid),
        "socket_device": socket_found.st_dev,
        "socket_inode": socket_found.st_ino,
    }


def start(options: argparse.Namespace) -> Outcome:
    root = session_root()
    require_name(options.name)
    brief = Path(options.brief).resolve()
    if not brief.is_file():
        message = f"there is no brief at {brief}; write the task for the session into a file and name it with --brief"
        raise RefusedError(message)
    if shutil.which("tmux") is None:
        message = "tmux is not on this session's PATH, so there is nothing to run the session in"
        raise RefusedError(message)
    cwd = Path(options.cwd or Path.cwd()).resolve()
    command = agent_command(options.harness, options.model, brief)
    with held(root, options.name):
        path = socket_for(root, options.name)
        record: dict[str, Any] = {
            "name": options.name,
            "harness": options.harness,
            "model": options.model,
            "brief": str(brief),
            "brief_sha256": hashlib.sha256(brief.read_bytes()).hexdigest(),
            "cwd": str(cwd),
            "command": command,
            "socket": str(path),
            "started_at": datetime.now(UTC).isoformat(),
        }
        if record_path(root, options.name).exists():
            made_record(root, options.name, record)
        clear_dead_socket(path)
        made_record(root, options.name, record)
        try:
            record |= started_ids(path, options.name, command, cwd)
        except UnknownError as error:
            message = f"{error}. The session may be running: check it with launch.py status {options.name}"
            raise UnknownError(message) from error
        written(root, options.name, record)
    message = (
        f"started {options.name}: {options.harness} works on {brief} in {cwd}.\n"
        f"Watch it with: {attach_command(record)}\n"
        f"When it has ended, close it with: launch.py close {options.name}"
    )
    return Outcome("start", "started", options.name, message, record["pid"], record["process_started"] or "", program_of(record))


def program_of(record: dict[str, Any]) -> str:
    return Path(HARNESSES[record["harness"]][0]).name


def panes_of(record: dict[str, Any]) -> list[PaneRow]:
    done = tmux(Path(record["socket"]), "list-panes", "-a", "-F", PANES_FORMAT)
    if done.returncode != 0:
        message = f"tmux could not list the session's panes: {' '.join(done.stderr.split())}"
        raise UnknownError(message)
    rows = [line.split("\t") for line in done.stdout.splitlines() if line]
    return [PaneRow(row[0], row[1], row[2], row[3] == "1", row[4]) for row in rows if len(row) == len(PANES_FORMAT.split("\t"))]


def is_only_the_launched_pane(rows: list[PaneRow], record: dict[str, Any]) -> bool:
    ids = [(row.session_id, row.window_id, row.pane_id) for row in rows]
    return ids == [(record["session_id"], record["window_id"], record["pane_id"])]


def output_of(record: dict[str, Any]) -> str:
    done = tmux(Path(record["socket"]), "capture-pane", "-p", "-J", "-S", "-", "-E", "-", "-t", record["pane_id"])
    if done.returncode != 0:
        message = f"tmux could not read the session's output: {' '.join(done.stderr.split())}"
        raise UnknownError(message)
    return "".join(line + "\n" for line in done.stdout.splitlines() if line.strip())


def last_lines(text: str) -> str:
    return "\n".join(text.splitlines()[-SHOWN_LINES:])


def state_of(record: dict[str, Any]) -> str:
    if record.get("closed_at"):
        return f"closed at {record['closed_at']}"
    if not record.get("pid"):
        return "unknown: its start was never confirmed"
    if is_running(record["pid"], record["process_started"]):
        return "running"
    return "ended"


def status(options: argparse.Namespace) -> Outcome:
    root = session_root()
    if options.name is None:
        names = sorted(path.stem for path in root.glob("*.json"))
        records = {name: recorded(root, name) for name in names}
        lines = [f"{name}: {state_of(record)}" for name, record in records.items() if record is not None]
        return Outcome("status", "listed", "", "\n".join(lines) or f"no sessions are recorded in {root}")
    require_name(options.name)
    record = recorded(root, options.name)
    if record is None:
        raise RefusedError(unrecorded(root, options.name))
    state = state_of(record)
    message = f"{options.name}: {state}"
    if state == "ended" and is_recorded_server(record):
        message += f"\nIts last lines:\n{last_lines(output_of(record))}"
    if state == "ended":
        message += f"\nClose it with: launch.py close {options.name}"
    if state == "running" and is_recorded_server(record):
        message += f"\nWatch it with: {attach_command(record)}"
    return Outcome("status", state.split(":")[0].split(" ")[0], options.name, message)


def unrecorded(root: Path, name: str) -> str:
    return (
        f"no session named {name} was started with launch.py start, so there is no record of it in {root}. "
        "Start agent sessions only with launch.py start; end one started any other way where it runs, and say so"
    )


def kept_output(root: Path, record: dict[str, Any]) -> str | None:
    rows = panes_of(record)
    if not is_only_the_launched_pane(rows, record):
        message = (
            f"its tmux server holds windows or panes the launcher did not start, so closing it could end other work. "
            f"Attach with {attach_command(record)}, end what you added there, and run close again"
        )
        raise RefusedError(message)
    output = output_of(record)
    output_path(root, record["name"]).write_text(output)
    return output


def end_server(record: dict[str, Any]) -> None:
    pid, started = record["server_pid"], record["server_started"]
    if not is_running(pid, started):
        return
    os.kill(int(pid), signal.SIGTERM)
    deadline = time.monotonic() + STOP_WITHIN_SECONDS
    while is_running(pid, started) and time.monotonic() < deadline:
        time.sleep(0.1)
    if is_running(pid, started):
        message = f"its tmux server, process {pid}, still runs after it was told to stop; run close again"
        raise FailedError(message)


def remove_dead_socket(record: dict[str, Any]) -> None:
    path = Path(record["socket"])
    if is_recorded_socket(record) and not is_listening(path):
        path.unlink()


def closing_message(record: dict[str, Any], output: str | None, root: Path) -> str:
    if output is None:
        return f"closed {record['name']}: it had ended, and its tmux server was gone, so no output was kept"
    return (
        f"closed {record['name']}: it had ended, and its output is kept in {output_path(root, record['name'])}.\n"
        f"Its last lines:\n{last_lines(output)}"
    )


def closed(root: Path, record: dict[str, Any]) -> Outcome:
    name = record["name"]
    if not record.get("pid"):
        message = (
            f"the start of {name} was never confirmed, so whether it runs is unknown. Look with "
            f"tmux -S {record['socket']} ls, end what you find there, then move {record_path(root, name)} aside by hand"
        )
        raise UnknownError(message)
    if is_running(record["pid"], record["process_started"]):
        message = (
            f"{name} is still running, so it was not closed. Let it finish its brief: check it with "
            f"launch.py status {name}, and close it once status says it ended"
        )
        raise RefusedError(message)
    output = kept_output(root, record) if is_recorded_server(record) else None
    end_server(record)
    remove_dead_socket(record)
    written(root, name, record | {"closed_at": datetime.now(UTC).isoformat()})
    return Outcome(
        "close",
        "closed",
        name,
        closing_message(record, output, root),
        record["pid"],
        record["process_started"] or "",
        program_of(record),
    )


def close(options: argparse.Namespace) -> Outcome:
    root = session_root()
    require_name(options.name)
    with held(root, options.name):
        record = recorded(root, options.name)
        if record is None:
            raise RefusedError(unrecorded(root, options.name))
        if record.get("closed_at"):
            return Outcome("close", "closed", options.name, f"{options.name} was already closed at {record['closed_at']}")
        return closed(root, record)


def log_run(outcome: Outcome, options: argparse.Namespace) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "action": outcome.action,
        "decision": outcome.decision,
        "name": outcome.name or options.name or "",
        "pid": outcome.pid,
        "process_started": outcome.process_started,
        "program": outcome.program,
        "message": outcome.message,
        "at": datetime.now(UTC).isoformat(),
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"launch.py could not add its run to {RECORD} ({path}): {error}\n")


def parsed(arguments: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="launch.py", description="Start, check and close recorded agent sessions.")
    actions = parser.add_subparsers(dest="action", required=True)
    starting = actions.add_parser("start", help="start an agent session on a brief, with a record")
    starting.add_argument("name", help="a name for the session: lowercase letters, digits and dashes")
    starting.add_argument("--brief", required=True, help="the file holding the session's task")
    starting.add_argument("--harness", choices=sorted(HARNESSES), default="claude", help="the agent to run (default claude)")
    starting.add_argument("--model", help="the model the agent runs, as its harness names it")
    starting.add_argument("--cwd", help="the folder the session works in (default the current folder)")
    checking = actions.add_parser("status", help="say whether recorded sessions are running, ended or closed")
    checking.add_argument("name", nargs="?", help="one session; without it, every recorded session")
    closing = actions.add_parser("close", help="close a recorded session that has ended, keeping its output")
    closing.add_argument("name")
    return parser.parse_args(arguments)


def main() -> int:
    options = parsed(sys.argv[1:])
    actions = {"start": start, "status": status, "close": close}
    name = getattr(options, "name", None) or ""
    try:
        outcome = actions[options.action](options)
    except RefusedError as error:
        outcome = Outcome(options.action, "refused", name, f"refused: {error}")
    except FailedError as error:
        outcome = Outcome(options.action, "failed", name, f"failed: {error}")
    except UnknownError as error:
        outcome = Outcome(options.action, "unknown", name, f"UNKNOWN: {error}")
    say(outcome.message)
    log_run(outcome, options)
    return {"refused": 1, "failed": 2, "unknown": 2}.get(outcome.decision, 0)


if __name__ == "__main__":
    sys.exit(main())

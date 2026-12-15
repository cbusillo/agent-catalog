#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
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

ROOT: Final = "AGENT_SESSION_ROOT"
RECORD: Final = "LAUNCH_RECORD"
NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CLAUDE_SETTINGS: Final = {"attribution": {"commit": "", "pr": ""}}
HARNESSES: Final = {"claude": ["claude", "-p", "--settings", json.dumps(CLAUDE_SETTINGS)], "codex": ["codex", "exec"]}
TMUX_SECONDS: Final = 30
STOP_WITHIN_SECONDS: Final = 5
INHERITED_TMUX: Final = ("TMUX", "TMUX_PANE")
SOCKETS: Final = Path("/tmp")  # noqa: S108 one fixed place every session of a seat finds, inside the 104-byte socket path limit
SHOWN_LINES: Final = 20
STARTED_FORMAT: Final = "#{session_id}\t#{pane_id}\t#{pane_pid}\t#{pid}\t#{start_time}"
SERVER: Final = "#{pid} #{start_time}"
PANES: Final = "#{server_sessions} #{session_windows} #{window_panes} #{pane_id}"
HAS_ENDED: Final = "#{!=:#{pane_dead_status}#{pane_dead_signal},}"
LEFT_ALONE: Final = "left alone"
TEXT_FIELDS: Final = ("name", "harness", "brief", "cwd", "socket", "started_at")
OPTIONAL_TEXT_FIELDS: Final = ("model", "session_id", "pane_id", "pid", "server_pid", "server_started", "closed_at")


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
    began_at: str = ""
    program: str = ""
    confirmed_gone: bool = False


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


def may_run(pid: str) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def require_unused(path: Path) -> None:
    with socket.socket(socket.AF_UNIX) as probe:
        try:
            probe.connect(str(path))
        except FileNotFoundError, ConnectionRefusedError:
            return
        except OSError as error:
            message = f"could not tell whether a tmux server already listens at {path} ({error}); choose another name"
            raise RefusedError(message) from error
    message = f"a tmux server this launcher did not record already listens at {path}; choose another name"
    raise RefusedError(message)


def answer(record: dict[str, Any], *arguments: str) -> str | None:
    done = tmux(Path(record["socket"]), *arguments)
    return done.stdout if done.returncode == 0 else None


def is_recorded_server(record: dict[str, Any]) -> bool:
    said = answer(record, "display-message", "-p", SERVER)
    return said is not None and said.split() == [record["server_pid"], record["server_started"]]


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
    if done.returncode != 0 or len(fields) != len(STARTED_FORMAT.split("\t")):
        message = f"tmux gave no clear answer to the start ({' '.join(done.stderr.split()) or done.stdout.strip() or 'nothing'})"
        raise UnknownError(message)
    session_id, pane_id, pid, server_pid, server_started = fields
    return {"session_id": session_id, "pane_id": pane_id, "pid": pid, "server_pid": server_pid, "server_started": server_started}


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
        require_unused(path)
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
    return Outcome("start", "started", options.name, message, record["pid"], record["started_at"], program_of(record))


def program_of(record: dict[str, Any]) -> str:
    return Path(HARNESSES[record["harness"]][0]).name


def output_of(record: dict[str, Any]) -> str:
    said = answer(record, "capture-pane", "-p", "-J", "-S", "-", "-E", "-", "-t", record["pane_id"])
    if said is None:
        message = "tmux could not read the session's output; run the command again"
        raise UnknownError(message)
    return "".join(line + "\n" for line in said.splitlines() if line.strip())


def last_lines(text: str) -> str:
    return "\n".join(text.splitlines()[-SHOWN_LINES:])


def state_of(record: dict[str, Any]) -> str:
    if record.get("closed_at"):
        return f"closed at {record['closed_at']}"
    if not (record.get("pid") and record.get("server_pid")):
        return "unknown: its start was never confirmed"
    if is_recorded_server(record):
        said = answer(record, "display-message", "-p", "-t", record["pane_id"], f"#{{?{HAS_ENDED},ended,running}}")
        return said.strip() if said else "unknown: its tmux server stopped answering"
    return not_gone(record) or "ended"


def not_gone(record: dict[str, Any]) -> str | None:
    left = [pid for pid in (record["pid"], record["server_pid"]) if may_run(pid)]
    if not left:
        return None
    return (
        f"unknown: its tmux server does not answer at {record['socket']}, but process {', '.join(left)}, "
        "which it recorded, still exists"
    )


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


def holds_only_what_was_launched(record: dict[str, Any]) -> str:
    expected = f"{record['server_pid']} {record['server_started']} 1 1 1 {record['pane_id']}"
    return f"#{{&&:#{{==:{SERVER} {PANES},{expected}}},{HAS_ENDED}}}"


def end_server(record: dict[str, Any]) -> None:
    # tmux checks and stops in one step, so nothing can be added to the server in between, and no other process can be hit.
    condition = holds_only_what_was_launched(record)
    said = answer(record, "if-shell", "-F", "-t", record["pane_id"], condition, "kill-server", f"display-message -p '{LEFT_ALONE}'")
    if said is not None and said.strip() == LEFT_ALONE:
        message = (
            f"its tmux server holds windows or panes the launcher did not start, so closing it could end other work. "
            f"Attach with {attach_command(record)}, end what you added there, and run close again"
        )
        raise RefusedError(message)
    deadline = time.monotonic() + STOP_WITHIN_SECONDS
    while may_run(record["server_pid"]) and time.monotonic() < deadline:
        time.sleep(0.1)
    if may_run(record["server_pid"]):
        message = f"its tmux server, process {record['server_pid']}, still runs after it was told to stop; run close again"
        raise FailedError(message)


def closing_message(record: dict[str, Any], output: str | None, root: Path) -> str:
    if output is None:
        return f"closed {record['name']}: it had ended, and its tmux server was gone, so no output was kept"
    return (
        f"closed {record['name']}: it had ended, and its output is kept in {output_path(root, record['name'])}.\n"
        f"Its last lines:\n{last_lines(output)}"
    )


def unconfirmed(name: str, state: str) -> str:
    return (
        f"{name} was not closed, because the launcher cannot show that it ended: {state}. Look at that process; "
        "when it is this session's, let it finish or end it where it runs, then run close again"
    )


def closed(root: Path, record: dict[str, Any]) -> Outcome:
    name = record["name"]
    if not record.get("pid"):
        message = (
            f"the start of {name} was never confirmed, so whether it runs is unknown. Look with "
            f"tmux -S {record['socket']} ls, end what you find there, then move {record_path(root, name)} aside by hand"
        )
        raise UnknownError(message)
    state = state_of(record)
    if state.startswith("unknown"):
        raise UnknownError(unconfirmed(name, state))
    if state == "running":
        message = (
            f"{name} is still running, so it was not closed. Let it finish its brief: check it with "
            f"launch.py status {name}, and close it once status says it ended"
        )
        raise RefusedError(message)
    output = output_of(record) if is_recorded_server(record) else None
    if output is not None:
        output_path(root, name).write_text(output)
        end_server(record)
    elif still := not_gone(record):
        raise UnknownError(unconfirmed(name, still))
    written(root, name, record | {"closed_at": datetime.now(UTC).isoformat()})
    return Outcome(
        "close",
        "closed",
        name,
        closing_message(record, output, root),
        record["pid"],
        record["started_at"],
        program_of(record),
        confirmed_gone=True,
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
        "began_at": outcome.began_at,
        "program": outcome.program,
        "confirmed_gone": outcome.confirmed_gone,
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

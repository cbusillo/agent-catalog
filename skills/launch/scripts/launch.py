#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TypeGuard

ROOT: Final = "AGENT_SESSION_ROOT"
RECORD: Final = "LAUNCH_RECORD"
NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
HARNESSES: Final = {"claude": ["claude", "-p"], "codex": ["codex", "exec"]}
TMUX_SECONDS: Final = 30
INHERITED_TMUX: Final = ("TMUX", "TMUX_PANE")
SOCKETS: Final = Path("/tmp")  # noqa: S108 one fixed place, so every session of a seat finds the same server, inside the 104-byte socket path limit
SHOWN_LINES: Final = 20
GONE: Final = re.compile(
    r"no server running|can't find session|error connecting to .* \((No such file or directory|Connection refused)\)"
)


class RefusedError(Exception):
    pass


class FailedError(Exception):
    pass


@dataclass(frozen=True)
class Outcome:
    action: str
    decision: str
    name: str
    message: str
    pane: str = ""
    pid: str = ""


@dataclass(frozen=True)
class Pane:
    pane: str
    dead: bool
    status: str
    pid: str = ""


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


def socket_of(root: Path) -> Path:
    return SOCKETS / f"agent-sessions-{os.getuid()}" / hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:12]


def own_socket(root: Path) -> Path:
    socket = socket_of(root)
    socket.parent.mkdir(mode=0o700, exist_ok=True)
    found = socket.parent.lstat()
    if found.st_uid != os.getuid() or found.st_mode & 0o077 or socket.parent.is_symlink():
        message = f"{socket.parent} holds the launcher's tmux sockets but is not a folder only you can use; remove it and run again"
        raise RefusedError(message)
    return socket


def without_inherited_tmux() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in INHERITED_TMUX}


def tmux(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    command = ["tmux", "-f", "/dev/null", "-S", str(own_socket(root)), *arguments]
    try:
        return subprocess.run(  # noqa: S603 tmux from the caller's PATH, on the launcher's own socket and never the one in $TMUX
            command, capture_output=True, text=True, timeout=TMUX_SECONDS, check=False, env=without_inherited_tmux()
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        message = f"tmux did not answer ({error}), so the session's state is unknown; run the command again"
        raise FailedError(message) from error


def attach_command(root: Path, name: str) -> str:
    return f"tmux -S {socket_of(root)} attach -t ={name}"


def record_path(root: Path, name: str) -> Path:
    return root / f"{name}.json"


def output_path(root: Path, name: str) -> Path:
    return root / f"{name}.log"


def require_name(name: str) -> None:
    if NAME.fullmatch(name) is None:
        message = f"{name!r} is not a session name: use lowercase letters, digits and dashes, starting with a letter or digit"
        raise RefusedError(message)


def recorded(root: Path, name: str) -> dict[str, Any] | None:
    try:
        found = json.loads(record_path(root, name).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        message = f"the record {record_path(root, name)} could not be read ({error}); move it aside by hand to start again"
        raise FailedError(message) from error
    if not is_record(found):
        message = f"the record {record_path(root, name)} is not a session record; move it aside by hand to start again"
        raise FailedError(message)
    return found


def is_record(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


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


def started(root: Path, name: str, command: list[str], cwd: Path) -> Pane:
    done = tmux(
        root,
        "start-server",
        ";",
        "set-option",
        "-g",
        "remain-on-exit",
        "on",
        ";",
        "new-session",
        "-d",
        "-s",
        name,
        "-c",
        str(cwd),
        "-P",
        "-F",
        "#{pane_id} #{pane_pid}",
        *command,
    )
    pane, pid = ([*done.stdout.split(), "", ""])[:2]
    if done.returncode != 0 or not pane.startswith("%") or not pid.isdigit():
        message = f"tmux could not start the session: {' '.join(done.stderr.split()) or 'it named no pane'}"
        raise FailedError(message)
    return Pane(pane, dead=False, status="", pid=pid)


def start(options: argparse.Namespace) -> Outcome:
    root = session_root()
    require_name(options.name)
    brief = Path(options.brief).resolve()
    if not brief.is_file():
        message = f"there is no brief at {brief}; write the task for the session into a file and name it with --brief"
        raise RefusedError(message)
    cwd = Path(options.cwd or Path.cwd()).resolve()
    record = {
        "name": options.name,
        "harness": options.harness,
        "model": options.model,
        "brief": str(brief),
        "brief_sha256": hashlib.sha256(brief.read_bytes()).hexdigest(),
        "cwd": str(cwd),
        "socket": str(socket_of(root)),
        "pane": None,
        "pid": None,
        "started_at": datetime.now(UTC).isoformat(),
        "closed_at": None,
    }
    command = agent_command(options.harness, options.model, brief)
    made_record(root, options.name, record | {"command": command})
    try:
        pane = started(root, options.name, command, cwd)
    except FailedError:
        record_path(root, options.name).unlink()
        raise
    written(root, options.name, record | {"command": command, "pane": pane.pane, "pid": pane.pid})
    message = (
        f"started {options.name}: {options.harness} works on {brief} in {cwd}.\n"
        f"Watch it with: {attach_command(root, options.name)}\n"
        f"When it has ended, close it with: launch.py close {options.name}"
    )
    return Outcome("start", "started", options.name, message, pane.pane, pane.pid)


def pane_of(root: Path, name: str) -> Pane | None:
    done = tmux(root, "list-panes", "-s", "-t", f"={name}", "-F", "#{pane_id}\t#{pane_pid}\t#{pane_dead}\t#{pane_dead_status}")
    if done.returncode != 0 and GONE.search(done.stderr):
        return None
    if done.returncode != 0:
        message = f"tmux could not list the session's pane: {' '.join(done.stderr.split())}"
        raise FailedError(message)
    pane, pid, dead, dead_status = ([*(done.stdout.splitlines() or [""])[0].split("\t"), "", "", "", ""])[:4]
    return Pane(pane, dead == "1", dead_status, pid)


def output_of(root: Path, pane: str) -> str:
    done = tmux(root, "capture-pane", "-p", "-J", "-S", "-", "-E", "-", "-t", pane)
    if done.returncode != 0:
        message = f"tmux could not read the session's output: {' '.join(done.stderr.split())}"
        raise FailedError(message)
    return "".join(line + "\n" for line in done.stdout.splitlines() if line.strip())


def last_lines(text: str) -> str:
    return "\n".join(text.splitlines()[-SHOWN_LINES:])


def state_of(root: Path, name: str, record: dict[str, Any]) -> str:
    if record.get("closed_at"):
        return f"closed at {record['closed_at']}"
    pane = pane_of(root, name)
    if pane is None:
        return "gone: its tmux session no longer exists"
    if pane.dead:
        return f"ended with status {pane.status or 'unknown'}"
    return "running"


def status(options: argparse.Namespace) -> Outcome:
    root = session_root()
    if options.name is None:
        names = sorted(path.stem for path in root.glob("*.json"))
        lines = [f"{name}: {state_of(root, name, recorded(root, name) or {})}" for name in names]
        return Outcome("status", "listed", "", "\n".join(lines) or f"no sessions are recorded in {root}")
    require_name(options.name)
    record = recorded(root, options.name)
    if record is None:
        raise RefusedError(unrecorded(root, options.name))
    state = state_of(root, options.name, record)
    message = f"{options.name}: {state}"
    pane = pane_of(root, options.name)
    if pane is not None and pane.dead:
        message += f"\nIts last lines:\n{last_lines(output_of(root, pane.pane))}\nClose it with: launch.py close {options.name}"
    elif pane is not None:
        message += f"\nWatch it with: {attach_command(root, options.name)}"
    return Outcome("status", state.split(":")[0].split(" ")[0], options.name, message)


def unrecorded(root: Path, name: str) -> str:
    return (
        f"no session named {name} was started with launch.py start, so there is no record of it in {root}. "
        "Start agent sessions only with launch.py start; end one started any other way where it runs, and say so"
    )


def closed_as_gone(root: Path, name: str, record: dict[str, Any]) -> Outcome:
    written(root, name, record | {"closed_at": datetime.now(UTC).isoformat()})
    message = f"closed {name}: its tmux session was already gone, so no output was kept"
    return Outcome("close", "closed", name, message)


def close(options: argparse.Namespace) -> Outcome:
    root = session_root()
    require_name(options.name)
    record = recorded(root, options.name)
    if record is None:
        raise RefusedError(unrecorded(root, options.name))
    if record.get("closed_at"):
        return Outcome("close", "closed", options.name, f"{options.name} was already closed at {record['closed_at']}")
    pane = pane_of(root, options.name)
    if pane is None:
        return closed_as_gone(root, options.name, record)
    if not pane.dead:
        message = (
            f"{options.name} is still running, so it was not closed. Let it finish its brief: check it with "
            f"launch.py status {options.name}, and close it once status says it ended"
        )
        raise RefusedError(message)
    output = output_of(root, pane.pane)
    output_path(root, options.name).write_text(output)
    tmux(root, "kill-session", "-t", f"={options.name}")
    if pane_of(root, options.name) is not None:
        message = f"tmux still shows {options.name} after it was told to end it; run close again"
        raise FailedError(message)
    written(root, options.name, record | {"closed_at": datetime.now(UTC).isoformat()})
    message = (
        f"closed {options.name}: it ended with status {pane.status or 'unknown'}, and its output is kept in "
        f"{output_path(root, options.name)}.\nIts last lines:\n{last_lines(output)}"
    )
    return Outcome("close", "closed", options.name, message, pane.pane, str(record.get("pid") or ""))


def log_run(outcome: Outcome, options: argparse.Namespace) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "action": outcome.action,
        "decision": outcome.decision,
        "name": outcome.name or options.name or "",
        "pane": outcome.pane,
        "pid": outcome.pid,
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


def refused(action: str, name: str, error: RefusedError) -> Outcome:
    return Outcome(action, "refused", name, f"refused: {error}")


def main() -> int:
    options = parsed(sys.argv[1:])
    actions = {"start": start, "status": status, "close": close}
    name = getattr(options, "name", None) or ""
    try:
        outcome = actions[options.action](options)
    except RefusedError as error:
        outcome = refused(options.action, name, error)
    except FailedError as error:
        outcome = Outcome(options.action, "failed", name, f"failed: {error}")
    say(outcome.message)
    log_run(outcome, options)
    return {"refused": 1, "failed": 2}.get(outcome.decision, 0)


if __name__ == "__main__":
    sys.exit(main())

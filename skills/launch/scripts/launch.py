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
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Final, TypeGuard

lazy from afar import close_there, heard_from, start_there, tell_there

ROOT: Final = "AGENT_SESSION_ROOT"
EVIDENCE: Final = "AGENT_EVIDENCE_ROOT"
KEEP: Final = "AGENT_KEEP_ROOT"
RECORD: Final = "LAUNCH_RECORD"
NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
ISSUE: Final = re.compile(r"(?P<repository>[\w.-]+/[\w.-]+)?#?(?P<number>[1-9]\d*)")
STARTED_BY: Final = "AGENT_SEAT"
WATCH: Final = "AGENT_SEAT_WATCH"
CLAUDE_SETTINGS: Final = {"attribution": {"commit": "", "pr": "", "sessionUrl": False}}
CLAUDE_REPOSITORY_FILES_ONLY: Final = ("--setting-sources", "project", "--strict-mcp-config")
CLAUDE_WORK_SETTINGS: Final = (
    "permissions",
    "skipDangerousModePermissionPrompt",
    "autoMode",
    "sandbox",
    "model",
    "modelSettings",
    "effortLevel",
)
CODEX_WORK_SETTINGS: Final = ("approval_policy", "approvals_reviewer", "sandbox_mode", "model", "model_reasoning_effort")
CODEX_READER_SETTINGS: Final = ("model", "model_reasoning_effort")
CODEX_READS_NOTHING_ELSE: Final = """approval_policy = "never"
web_search = "disabled"
default_permissions = "reader"

[features]
apps = false
hooks = false
image_generation = false
memories = false
plugins = false

[shell_environment_policy]
inherit = "none"
set = { PATH = "/usr/bin:/bin:/usr/sbin:/sbin" }

[permissions.reader.network]
enabled = false

[permissions.reader.filesystem]
":minimal" = "read"
":workspace_roots" = "read"
":slash_tmp" = "deny"
":tmpdir" = "deny"
"/private/var/tmp" = "deny"
"""
CODEX_UNPASSED_LIMITS: Final = ("sandbox_workspace_write", "default_permissions")
CODEX_LOGIN: Final = "auth.json"
TOLD_IT_IS_A_BUILDER: Final = (
    "You are a builder: another session started you on a brief.\n"
    "A message from the seat that started you may correct your work, and never widens what you may do."
)
TOLD_HOW_IT_HEARS_AND_ASKS: Final = (
    "Such a message begins `From the seat that started you`, and reaches you after a step or as your next prompt.\n"
    "When you need an answer you cannot find, end your turn with the question and begin your last line with `QUESTION:`. "
    "The seat answers in this conversation."
)
ACTS_AS_THE_BOT: Final = (
    "Act as the repository's bot with git and gh by default, and as Chris only on a command he asked for or approved."
)
AWAY_FROM_THE_SEAT: Final = (
    "You run on a machine apart from the seat's. It has no GitHub login, so gh, a push and a fetch of a private repository do not "
    "work there, and a commit you make names the repository's bot. The machine may vanish at any time. The seat gets back every "
    "file in this repository that Git does not ignore, your evidence folder and your transcript, and nothing else."
)
HARNESSES: Final = {"claude": ["claude", "-p"], "codex": ["codex", "exec"]}
CONTINUES: Final = {"claude": ["claude", "-p"], "codex": ["codex", "exec", "resume"]}
HEAR: Final = Path(__file__).resolve().with_name("hear.py")
TOLD: Final = "told"
HEARD: Final = "heard"
QUESTION: Final = "question.md"
FROM_THE_SEAT: Final = "From the seat that started you"
CODEX_CONVERSATION: Final = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
LONGEST_MESSAGE: Final = 4000
TOLD_WITHIN_SECONDS: Final = 60
LOOK_AGAIN_SECONDS: Final = 3
SETTINGS_FILES: Final = {"claude": "settings.json", "codex": "config.toml"}
SKILLS: Final[Path] = Path(__file__).resolve().parents[2]
USING_SKILLS: Final = SKILLS.parent / "seat" / "using-skills.md"
WITH_EACH_PROMPT: Final = f"Name each step's owning skill and load it before acting; see {USING_SKILLS}."
PLUGIN: Final = "agent-catalog"
SEAT_ROOT: Final = "AGENT_SEAT_ROOT"
BOT_SETTINGS: Final = "bot/claude.json"
ONLY_READS: Final = "\nIt can read its own folder, and nothing else: no write, no network, no bot, no skills and no direction."
RUNS_THE_HOOKS_THE_LAUNCHER_WROTE: Final = "--dangerously-bypass-hook-trust"
TMUX_SECONDS: Final = 30
STOP_WITHIN_SECONDS: Final = 5
INHERITED_TMUX: Final = ("TMUX", "TMUX_PANE")
REACHED_BY: Final = "AGENT_REACHED_BY"
AWAY_SECONDS: Final = 300
GIT_WITH_HOOKS_FROM_SETTINGS: Final = (2, 54)
LOOK_AGAIN_THERE_SECONDS: Final = 15
NOBODY_AT_THE_TERMINAL: Final = "DISCORD_BLUE_SESSION_KIND=spawned"
SOCKETS: Final = Path("/tmp")  # noqa: S108 one fixed place every session of a seat finds, inside the 104-byte socket path limit
SHOWN_LINES: Final = 20
STARTED_FORMAT: Final = "#{session_id}\t#{pane_id}\t#{pane_pid}\t#{pid}\t#{start_time}"
SERVER: Final = "#{pid} #{start_time}"
PANES: Final = "#{server_sessions} #{session_windows} #{window_panes} #{pane_id}"
HAS_ENDED: Final = "#{!=:#{pane_dead_status}#{pane_dead_signal},}"
LEFT_ALONE: Final = "left alone"
TEXT_FIELDS: Final = ("name", "harness", "brief", "cwd", "socket", "started_at")
OPTIONAL_TEXT_FIELDS: Final = (
    "model",
    "session_id",
    "pane_id",
    "pid",
    "server_pid",
    "server_started",
    "boot",
    "closed_at",
    "issue",
    "seat",
    "conversation",
)
ACCOUNTS: Final = "AGENT_ACCOUNTS"
CONTEXT_PANEL: Final = "CONTEXT_PANEL"
CONTEXT_PANEL_APP: Final = "/Applications/Context Panel.app/Contents/MacOS/Context Panel"
CONTEXT_PANEL_SECONDS: Final = 60
PROVIDERS: Final = {"claude": "anthropic", "codex": "openai"}
PROFILE_VARIABLES: Final = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
CREDENTIAL_OVERRIDES: Final = {
    "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY"),
}
ENTRY_FIELDS: Final = ("provider", "configurationID", "profile")
OPTIONAL_ENTRY_FIELDS: Final = ("label",)
SNAPSHOT_MAXIMUM_AGE: Final = timedelta(minutes=15)
CLOCK_SKEW: Final = timedelta(minutes=1)
RECEIPT_LAUNCHER: Final = "agentcatalog"
OVERALL_DIRECTION: Final = "cbusillo/direction"
GITHUB_SECONDS: Final = 20
MERGED_DIRECTION: Final = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { object(expression: "HEAD:DIRECTION.md") { ... on Blob { text } } }
}"""


class RefusedError(Exception):
    pass


class NoPickError(RefusedError):
    pass


class FailedError(Exception):
    pass


class UnknownError(Exception):
    pass


class NothingStartedError(UnknownError):
    pass


class AwayError(UnknownError):
    pass


class UnavailableError(Exception):
    pass


@dataclass(frozen=True)
class Account:
    profile: Path | None = None
    provider: str = ""
    account_id: str = ""
    label: str = ""
    why: str = ""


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
    exit_code: int = 0


def say(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def leave_the_environment_uv_made_for_this_script() -> None:
    made = os.environ.pop("VIRTUAL_ENV", None)
    if made:
        kept = [folder for folder in os.environ["PATH"].split(os.pathsep) if folder != f"{made}/bin"]
        os.environ["PATH"] = os.pathsep.join(kept)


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
    except subprocess.TimeoutExpired as error:
        waited = f"tmux {operation_of(arguments)} did not answer within {TMUX_SECONDS} seconds"
        message = f"{waited}, so the session's state is unknown; run the command again"
        raise UnknownError(message) from error
    except OSError as error:
        message = f"tmux could not be run ({error.strerror}), so the session's state is unknown; run the command again"
        raise UnknownError(message) from error


def operation_of(arguments: tuple[str, ...]) -> str:
    separators = [index for index, word in enumerate(arguments) if word == ";"]
    return arguments[separators[-1] + 1] if separators else arguments[0]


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


@cache
def boot_id() -> str | None:
    try:
        if sys.platform == "darwin":
            value = said_by("the boot identifier", ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], TMUX_SECONDS)
        else:
            value = Path("/proc/sys/kernel/random/boot_id").read_text()
        return str(uuid.UUID(value.strip()))
    except OSError, UnavailableError, ValueError:
        return None


def has_restarted(record: dict[str, Any]) -> bool:
    if not record.get("boot"):
        return False
    try:
        then = str(uuid.UUID(record["boot"]))
    except ValueError:
        return False
    return bool((now := boot_id()) and now != then)


def is_recorded_server(record: dict[str, Any]) -> bool:
    if has_restarted(record):
        return False
    said = answer(record, "display-message", "-p", SERVER)
    return said is not None and said.split() == [record["server_pid"], record["server_started"]]


def attach_command(record: dict[str, Any]) -> str:
    attach = f"tmux -S {record['socket']} attach -t '{record['session_id']}'"
    reached_by = os.environ.get(REACHED_BY)
    return f"ssh -t {reached_by} {shlex.quote(attach)}" if reached_by else attach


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


def require_unrecorded(root: Path, name: str) -> None:
    if record_path(root, name).exists():
        message = (
            f"a session named {name} was already launched (its record is {record_path(root, name)}); "
            "choose another name, or check that one with status"
        )
        raise RefusedError(message)


def said_by(asked: str, command: list[str], seconds: int, given: str = "") -> str:
    try:
        done = subprocess.run(  # noqa: S603 a program this launcher names, or the stand-in the seat names
            command, input=given, capture_output=True, text=True, timeout=seconds, check=False
        )
    except subprocess.TimeoutExpired as error:
        message = f"{asked} did not answer within {seconds} seconds"
        raise UnavailableError(message) from error
    except OSError as error:
        message = f"{asked} could not be run ({error.strerror})"
        raise UnavailableError(message) from error
    if done.returncode != 0:
        said = " ".join(done.stderr.split())[:300] or "nothing"
        message = f"{asked} exited {done.returncode} ({said})"
        raise UnavailableError(message)
    return done.stdout


def context_panel(*arguments: str, given: str = "", seconds: int = CONTEXT_PANEL_SECONDS) -> str:
    program = os.environ.get(CONTEXT_PANEL) or CONTEXT_PANEL_APP
    return said_by(f"Context Panel {arguments[0]}", [program, *arguments], seconds, given)


def without_context_panel(reason: str) -> NoPickError:
    return NoPickError(
        f"{reason}, so Use next cannot choose the account. Open Context Panel, check its accounts, and run "
        f"'{CONTEXT_PANEL_APP}' --refresh-now, then start again"
    )


def is_json_list(value: object) -> TypeGuard[list[Any]]:
    return isinstance(value, list)


def objects_in(value: object) -> list[dict[str, Any]]:
    return [item for item in value if is_json_object(item)] if is_json_list(value) else []


def moment(value: object) -> datetime | None:
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


def require_fresh(snapshot: dict[str, Any]) -> None:
    saved = moment(snapshot.get("savedAt"))
    if saved is None:
        reason = "Context Panel's snapshot says nothing about when its readings were saved"
        raise without_context_panel(reason)
    age = datetime.now(UTC) - saved
    if not -CLOCK_SKEW <= age <= SNAPSHOT_MAXIMUM_AGE:
        minutes = SNAPSHOT_MAXIMUM_AGE.seconds // 60
        reason = f"Context Panel's readings were saved {round(age.total_seconds() / 60)} minutes ago, not within {minutes}"
        raise without_context_panel(reason)


def account_snapshot(seconds: int = CONTEXT_PANEL_SECONDS) -> dict[str, Any]:
    try:
        said = context_panel("--account-snapshot", seconds=seconds)
    except UnavailableError as error:
        raise without_context_panel(str(error)) from error
    try:
        snapshot = json.loads(said)
    except ValueError as error:
        reason = "Context Panel's account snapshot is not JSON"
        raise without_context_panel(reason) from error
    if not is_json_object(snapshot) or snapshot.get("schemaVersion") != 1:
        reason = "Context Panel's account snapshot is not schema version 1"
        raise without_context_panel(reason)
    require_fresh(snapshot)
    return snapshot


def use_next_row(snapshot: dict[str, Any], provider: str) -> tuple[dict[str, Any], str]:
    answers = snapshot.get("answers")
    picks = [
        pick for pick in objects_in(answers.get("useNext") if is_json_object(answers) else None) if pick.get("provider") == provider
    ]
    if len(picks) != 1:
        reason = f"Context Panel's Use next names no {provider} account now"
        raise without_context_panel(reason)
    rows = [row for row in objects_in(snapshot.get("accounts")) if row.get("id") == picks[0].get("accountID")]
    if len(rows) != 1 or not is_account_row(rows[0], provider):
        named = picks[0].get("accountID")
        reason = f"Context Panel's Use next names {provider} account {named!r}, which its account list does not describe"
        raise without_context_panel(reason)
    return rows[0], str(picks[0].get("reason") or "Context Panel gives no reason")


def is_account_row(row: dict[str, Any], provider: str) -> bool:
    return (
        all(isinstance(row.get(key), str) for key in ("id", "provider", "configurationID", "label"))
        and row["provider"] == provider
        and bool(row["id"])
    )


def accounts_file() -> Path:
    value = os.environ[ACCOUNTS]
    if not Path(value).is_absolute():
        message = (
            f"{ACCOUNTS} is not the absolute path of the seat's account file, so no profile folder is known "
            "for Use next's account; set it to a private file outside every checkout, as docs/launch.md shows"
        )
        raise RefusedError(message)
    return Path(value)


def is_private_file(found: os.stat_result) -> bool:
    return stat.S_ISREG(found.st_mode) and found.st_uid == os.getuid() and not found.st_mode & 0o077


def is_inside_a_checkout(path: Path) -> bool:
    return any((folder / ".git").exists() for folder in path.resolve().parents)


def is_seat_entry(value: object) -> TypeGuard[dict[str, str]]:
    return (
        is_json_object(value)
        and set(value) <= {*ENTRY_FIELDS, *OPTIONAL_ENTRY_FIELDS}
        and all(isinstance(value.get(key), str) and value[key] for key in ENTRY_FIELDS)
        and all(isinstance(value.get(key), str | None) for key in OPTIONAL_ENTRY_FIELDS)
        and value["provider"] in PROVIDERS.values()
        and Path(value["profile"]).is_absolute()
    )


THE_ACCOUNT_FILE: Final = f"the account file {ACCOUNTS} names"


def unreadable(error: Exception, file: str = THE_ACCOUNT_FILE) -> RefusedError:
    return RefusedError(f"{file} could not be read ({error.__class__.__name__}); fix it")


def private_text(path: Path, file: str = THE_ACCOUNT_FILE) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as error:
        raise unreadable(error, file) from error
    with os.fdopen(descriptor) as handle:
        if not is_private_file(os.fstat(descriptor)) or is_inside_a_checkout(path):
            message = f"{file} must be a file only you can read, outside every checkout; move it, or run chmod 600 on it"
            raise RefusedError(message)
        try:
            return handle.read()
        except (OSError, ValueError) as error:
            raise unreadable(error, file) from error


def seat_entries() -> list[dict[str, str]]:
    path = accounts_file()
    try:
        found = json.loads(private_text(path))
    except ValueError as error:
        raise unreadable(error) from error
    if not is_json_list(found) or not found:
        message = f"the account file {ACCOUNTS} names must hold a JSON list of accounts, as docs/launch.md shows"
        raise RefusedError(message)
    wrong = [str(number) for number, entry in enumerate(found, 1) if not is_seat_entry(entry)]
    if wrong:
        message = (
            f"account {', '.join(wrong)} in the file {ACCOUNTS} names is not an entry: each holds only provider "
            "(anthropic or openai), configurationID, an absolute profile and, for a shared source, label"
        )
        raise RefusedError(message)
    return found


def described(row: dict[str, Any]) -> str:
    return f"{row['provider']} account {row['label']!r} (configurationID {row['configurationID']})"


def entries_for(entries: list[dict[str, str]], row: dict[str, Any]) -> list[dict[str, str]]:
    source = (row["provider"], row["configurationID"])
    return [
        entry
        for entry in entries
        if (entry["provider"], entry["configurationID"]) == source and entry.get("label") in {None, row["label"]}
    ]


def require_member_named(matching: list[dict[str, str]], row: dict[str, Any], members: list[dict[str, Any]]) -> None:
    unnamed = any(entry.get("label") is None for entry in matching)
    if unnamed or [member.get("label") for member in members].count(row["label"]) > 1:
        message = (
            f"Use next chose {described(row)}, whose source {len(members)} accounts share, and no entry in the file "
            f"{ACCOUNTS} names that member alone; give its entry the label {row['label']!r}, "
            "and keep that label unique among them in Context Panel"
        )
        raise RefusedError(message)


def only_entry(matching: list[dict[str, str]], row: dict[str, Any], *, shared: bool) -> dict[str, str]:
    if len(matching) == 1:
        return matching[0]
    problem = "no entry" if not matching else f"{len(matching)} entries"
    label = {"label": row["label"]} if shared else {}
    wanted = json.dumps(
        {"provider": row["provider"], "configurationID": row["configurationID"], **label, "profile": "/absolute/profile"}
    )
    message = f"Use next chose {described(row)}, and {problem} in the file {ACCOUNTS} names match it; keep exactly one: {wanted}"
    raise RefusedError(message)


def existing_folder(value: str, named_by: str) -> Path:
    folder = Path(value)
    if not folder.is_absolute() or not folder.is_dir():
        message = f"the profile {named_by} names is not an existing absolute folder; fix it, or name another"
        raise RefusedError(message)
    return folder


def startable_by_room(snapshot: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    answers = snapshot.get("answers")
    rooms = objects_in(answers.get("providersByRoom") if is_json_object(answers) else None)
    usable = {pick.get("provider") for pick in objects_in(answers.get("useNext") if is_json_object(answers) else None)}
    harnesses = {provider: harness for harness, provider in PROVIDERS.items() if provider in usable}
    startable = [(harnesses[room["provider"]], room) for room in rooms if room.get("provider") in harnesses]
    if not startable:
        reason = "Context Panel ranks no provider this launcher can start that has an account to use now"
        raise without_context_panel(reason)
    return startable


def capacity_note(startable: list[tuple[str, dict[str, Any]]]) -> str:
    if all(room.get("state") == "short" for _, room in startable):
        return "\nEvery provider this launcher can start is short on quota. Tell Chris before starting more."
    return ""


def chosen_by_use_next(snapshot: dict[str, Any], entries: list[dict[str, str]], harness: str) -> Account:
    row, why = use_next_row(snapshot, PROVIDERS[harness])
    members = [member for member in objects_in(snapshot.get("accounts")) if member.get("configurationID") == row["configurationID"]]
    matching = entries_for(entries, row)
    if len(members) > 1:
        require_member_named(matching, row, members)
    entry = only_entry(matching, row, shared=len(members) > 1)
    profile = existing_folder(entry["profile"], f"the entry for {described(row)} in {ACCOUNTS}")
    return Account(profile, row["provider"], row["id"], row["label"], why)


@dataclass(frozen=True)
class Choice:
    harness: str
    account: Account
    why: str
    capacity: str = ""


def chosen(options: argparse.Namespace) -> Choice:
    if options.model and not options.harness:
        message = f"--model {options.model} belongs to one agent; name that agent with --harness, or leave the model out"
        raise RefusedError(message)
    if options.because and not options.harness:
        message = "--because says why you chose an agent; name that agent with --harness, or leave the reason out"
        raise RefusedError(message)
    if options.profile is not None or not os.environ.get(ACCOUNTS):
        return named_choice(options)
    if options.harness and not options.because:
        message = (
            f"--harness {options.harness} sets aside the provider Context Panel says has room; add --because with the reason, "
            "or leave --harness out"
        )
        raise RefusedError(message)
    try:
        return chosen_by_context_panel(options)
    except NoPickError as error:
        message = f"{error}; or start with --harness and --profile FOLDER to name the profile yourself"
        raise RefusedError(message) from error


def chosen_by_context_panel(options: argparse.Namespace) -> Choice:
    entries = seat_entries()
    snapshot = account_snapshot()
    startable = startable_by_room(snapshot)
    harness = options.harness or startable[0][0]
    why = options.because or "Context Panel ranks its provider first for quota room"
    return Choice(harness, chosen_by_use_next(snapshot, entries, harness), why, capacity_note(startable))


def named_choice(options: argparse.Namespace) -> Choice:
    if not options.harness:
        reason = "--profile names one agent's profile" if options.profile is not None else f"{ACCOUNTS} is not set"
        message = f"{reason}, so nothing here chooses the agent; name it with --harness"
        raise RefusedError(message)
    account = Account() if options.profile is None else Account(existing_folder(options.profile, "--profile"))
    return Choice(options.harness, account, options.because or "--harness names it")


def login_settings(profile: Path, harness: str, parse: Callable[[str], object]) -> dict[str, Any]:
    name = SETTINGS_FILES[harness]
    try:
        found = parse((profile / name).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        message = f"the login's {name} could not be read ({error.__class__.__name__}), so what its worker may do is unknown; fix it"
        raise RefusedError(message) from error
    if not is_json_object(found):
        message = f"the login's {name} does not hold settings, so what its worker may do is unknown; fix it"
        raise RefusedError(message)
    return found


def claude_worker_settings(profile: Path) -> str:
    login = login_settings(profile, "claude", json.loads)
    kept = {key: login[key] for key in CLAUDE_WORK_SETTINGS if key in login}
    return json.dumps(kept | CLAUDE_SETTINGS | {"autoMemoryEnabled": False}, indent=2) + "\n"


def personal_codex_skills() -> list[Path]:
    return sorted((Path.home() / ".agents" / "skills").glob("**/SKILL.md", recurse_symlinks=True))


def toml_text(key: str, value: str) -> str:
    return f"{key} = {json.dumps(value, ensure_ascii=False)}\n"


def require_codex_login(profile: Path) -> None:
    if not (profile / CODEX_LOGIN).is_file():
        message = f"the Codex profile has no {CODEX_LOGIN}, so there is no login to run on; sign in to it with codex login"
        raise RefusedError(message)


def codex_reader_settings(profile: Path, program: str) -> str:
    require_codex_login(profile)
    login = login_settings(profile, "codex", tomllib.loads)
    kept = "".join(toml_text(key, login[key]) for key in CODEX_READER_SETTINGS if isinstance(login.get(key), str))
    return f'{kept}{CODEX_READS_NOTHING_ELSE}{json.dumps(program)} = "read"\n'


def codex_worker_settings(profile: Path) -> str:
    require_codex_login(profile)
    login = login_settings(profile, "codex", tomllib.loads)
    kept = {key: login[key] for key in CODEX_WORK_SETTINGS if key in login}
    unpassed = [key for key in CODEX_UNPASSED_LIMITS if key in login]
    unpassed += [key for key, value in kept.items() if not isinstance(value, str)]
    if unpassed:
        message = (
            f"the login's config.toml limits its worker with {', '.join(unpassed)}, which the launcher cannot pass on, "
            "so the worker would run under other limits; use a login without it"
        )
        raise RefusedError(message)
    skills = "".join(f"\n[[skills.config]]\n{toml_text('path', str(skill))}enabled = false\n" for skill in personal_codex_skills())
    return "".join(toml_text(key, value) for key, value in kept.items()) + "\n[features]\napps = false\n" + skills


def worker_settings(harness: str, account: Account) -> str:
    if account.profile is None:
        return ""
    return {"claude": claude_worker_settings, "codex": codex_worker_settings}[harness](account.profile)


@dataclass(frozen=True)
class Direction:
    repository: str
    text: str = ""
    problem: str = ""


def repository_at(cwd: Path) -> str:
    origin = said_by("git remote get-url origin", ["git", "-C", str(cwd), "remote", "get-url", "origin"], GITHUB_SECONDS).strip()
    command = ["gh", "repo", "view", origin, "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
    return said_by("gh repo view", command, GITHUB_SECONDS).strip()


def merged_direction(repository: str) -> Direction:
    owner, _, name = repository.partition("/")
    fields = ["-f", f"query={MERGED_DIRECTION}", "-f", f"owner={owner}", "-f", f"name={name}"]
    command = ["gh", "api", "graphql", *fields, "--jq", ".data.repository.object.text"]
    try:
        return Direction(repository, said_by("gh api graphql", command, GITHUB_SECONDS).strip())
    except UnavailableError as error:
        return Direction(repository, problem=str(error))


def directions(cwd: Path) -> list[Direction]:
    try:
        own = repository_at(cwd)
    except UnavailableError as error:
        return [merged_direction(OVERALL_DIRECTION), Direction(f"the repository at {cwd}", problem=str(error))]
    return [merged_direction(repository) for repository in dict.fromkeys((OVERALL_DIRECTION, own))]


def directions_for(options: argparse.Namespace, cwd: Path) -> list[Direction]:
    if options.directions:
        return [Direction(**handed_over) for handed_over in json.loads(Path(options.directions).read_text())]
    return directions(cwd)


def told_to_the_worker(direction: Direction) -> str:
    if direction.problem:
        return (
            f"# DIRECTION.md of {direction.repository} is MISSING\n\n"
            f"The launcher could not read it: {direction.problem}. Read it yourself before you rely on what it decides. "
            "If you cannot, say in your result that you worked without it.\n"
        )
    if not direction.text:
        return f"{direction.repository} has no DIRECTION.md.\n"
    return (
        f"# DIRECTION.md of {direction.repository}\n\nThis is the whole file on its default branch when this session started.\n\n"
        f"{direction.text}\n"
    )


def told_where_evidence_goes() -> str:
    root = os.environ.get(EVIDENCE)
    if not root:
        return ""
    return (
        f"Put evidence, such as logs, measurements and screenshots, in `${EVIDENCE}/REPOSITORY/TASK`, never in a checkout. "
        f"{EVIDENCE} is `{root}`.\n"
    )


def told_what_to_keep() -> str:
    root = os.environ.get(KEEP)
    if not root:
        return ""
    return (
        "Evidence may be cleared after 21 quiet days. What an open issue or a document relies on, or the only copy of something, "
        f"goes in `${KEEP}/REPOSITORY/TASK` instead, and nothing else does, each with a note saying why and until when. "
        f"{KEEP} is `{root}`.\n"
    )


def told_where_it_acts() -> str:
    return AWAY_FROM_THE_SEAT if os.environ.get(REACHED_BY) else ACTS_AS_THE_BOT


def instructions(role: str, given: list[Direction]) -> str:
    return "\n".join(
        (f"{role}\n{told_where_it_acts()}\n{told_where_evidence_goes()}{told_what_to_keep()}", *map(told_to_the_worker, given))
    )


def instructions_with_the_skill_reminder(role: str, given: list[Direction]) -> str:
    return f"{instructions(role, given)}\n{USING_SKILLS.read_text()}"


def seat_root() -> Path:
    return Path(os.environ.get(SEAT_ROOT) or Path.home() / ".agent-seat").resolve()


def is_environment(value: object) -> TypeGuard[dict[str, str]]:
    return is_json_object(value) and bool(value) and all(isinstance(text, str) for text in value.values())


def environment_in(settings: Path) -> dict[str, str]:
    environment = json.loads(settings.read_text())["env"]
    if not is_environment(environment):
        message = f"{settings} names no environment"
        raise ValueError(message)
    return environment


def blockers() -> list[Path]:
    return sorted(SKILLS.glob("*/scripts/refuse-*.py"))


def blocker_command(script: Path) -> str:
    return f'uv run --script --quiet "{script}"'


def blocker_hooks() -> dict[str, Any]:
    commands = [{"type": "command", "command": blocker_command(script)} for script in blockers()]
    return {"PreToolUse": [{"matcher": "Bash", "hooks": commands}]}


def skill_reminders() -> dict[str, Any]:
    after_a_summary = {"type": "command", "command": shlex.join(["cat", str(USING_SKILLS)])}
    with_each_prompt = {"type": "command", "command": shlex.join(["echo", WITH_EACH_PROMPT])}
    return {
        "SessionStart": [{"matcher": "compact", "hooks": [after_a_summary]}],
        "UserPromptSubmit": [{"hooks": [with_each_prompt]}],
    }


def plugin_files() -> dict[str, str]:
    return {".claude-plugin/plugin.json": json.dumps({"name": PLUGIN}) + "\n"}


def link_skills(link: Path) -> None:
    if not link.is_symlink() or link.readlink() != SKILLS:
        link.unlink(missing_ok=True)
        link.symlink_to(SKILLS)


@dataclass(frozen=True)
class Equipment:
    has_the_catalog: bool = False
    bot: dict[str, str] = field(default_factory=dict[str, str])
    missing: tuple[str, ...] = ()
    hears: bool = False


def bot_of_a_builder() -> dict[str, str]:
    settings = seat_root() / BOT_SETTINGS
    try:
        return environment_in(settings)
    except (OSError, ValueError, KeyError, TypeError) as error:
        message = (
            f"the bot's settings {settings} could not be read ({error.__class__.__name__}), so the session would act as "
            f"whoever started it. Start a seat once, as the catalog's docs/seat.md shows, to set the bot up, "
            f"or name its folder in {SEAT_ROOT}"
        )
        raise RefusedError(message) from error


def git_runs_hooks_from_settings() -> bool:
    found = re.search(r"(\d+)\.(\d+)", said_by("git version", ["git", "version"], GITHUB_SECONDS))
    return found is not None and (int(found[1]), int(found[2])) >= GIT_WITH_HOOKS_FROM_SETTINGS


def equipment() -> Equipment:
    missing: list[str] = []
    has_the_catalog = USING_SKILLS.is_file()
    if not has_the_catalog:
        missing.append(
            "this catalog's skills, skill reminder and blockers: this launcher is a copy that runs alone, without the rest "
            "of the catalog beside it. Start from a checkout of the catalog to give them"
        )
    if os.environ.get(REACHED_BY):
        missing.append("a GitHub login, so put what it needs from GitHub into its brief")
        missing.append("the folder for what must be kept: it has only its evidence folder")
        if not git_runs_hooks_from_settings():
            missing.append("the check for AI credits in its commits: the Git there is older than 2.54")
    if not HEAR.is_file():
        missing.append(f"a way to be told anything while it runs: {HEAR.name} is not beside this launcher")
    return Equipment(has_the_catalog, bot_of_a_builder(), tuple(missing), HEAR.is_file())


def told_to_a_builder(given: list[Direction], equipped: Equipment) -> str:
    told = instructions_with_the_skill_reminder if equipped.has_the_catalog else instructions
    role = f"{TOLD_IT_IS_A_BUILDER}\n{TOLD_HOW_IT_HEARS_AND_ASKS}" if equipped.hears else TOLD_IT_IS_A_BUILDER
    return told(role, given)


def hearing_command(folder: Path) -> str:
    return f'uv run --script --quiet "{HEAR}" "{folder}"'


def only_when_told_something(folder: Path) -> str:
    return f'[ -z "$(ls "{folder / TOLD}" 2>/dev/null)" ] || {hearing_command(folder)}'


def hearing_hooks(folder: Path) -> dict[str, Any]:
    after_a_step = {"type": "command", "command": only_when_told_something(folder)}
    as_a_turn_ends = {"type": "command", "command": hearing_command(folder)}
    return {"PostToolUse": [{"hooks": [after_a_step]}], "Stop": [{"hooks": [as_a_turn_ends]}]}


def hooks_of(folder: Path, equipped: Equipment) -> dict[str, Any]:
    return (blocker_hooks() if equipped.has_the_catalog else {}) | (hearing_hooks(folder) if equipped.hears else {})


def equipped_claude_settings(settings: str, folder: Path, equipped: Equipment) -> str:
    hooks = hooks_of(folder, equipped) | (skill_reminders() if equipped.has_the_catalog else {})
    added = {"env": equipped.bot} | ({"hooks": hooks} if hooks else {})
    return json.dumps(json.loads(settings) | added, indent=2, ensure_ascii=False) + "\n"


def claude_plugin_words(folder: Path, equipped: Equipment) -> tuple[str, ...]:
    if not equipped.has_the_catalog:
        return ()
    for name, text in plugin_files().items():
        (folder / name).parent.mkdir(mode=0o700, exist_ok=True)
        (folder / name).write_text(text)
    link_skills(folder / "skills")
    return "--plugin-dir", str(folder)


def codex_hook_group(event: str, group: dict[str, Any]) -> str:
    matcher = toml_text("matcher", group["matcher"]) if "matcher" in group else ""
    commands = "".join(
        f'\n[[hooks.{event}.hooks]]\ntype = "command"\n{toml_text("command", hook["command"])}' for hook in group["hooks"]
    )
    return f"\n[[hooks.{event}]]\n{matcher}{commands}"


def codex_equipment(home: Path, equipped: Equipment) -> str:
    hooks = "".join(codex_hook_group(event, group) for event, groups in hooks_of(home, equipped).items() for group in groups)
    values = "".join(toml_text(json.dumps(name), value) for name, value in equipped.bot.items())
    return f"{hooks}\n[shell_environment_policy.set]\n{values}"


def codex_skill_words(home: Path, equipped: Equipment) -> tuple[str, ...]:
    if equipped.has_the_catalog:
        (home / "skills").mkdir(mode=0o700)
        link_skills(home / "skills" / PLUGIN)
    return (RUNS_THE_HOOKS_THE_LAUNCHER_WROTE,) if hooks_of(home, equipped) else ()


def told_of_the_equipment(choice: Choice, equipped: Equipment) -> str:
    if choice.account.profile is None:
        return ""
    has = [
        *(["this catalog's skills, skill reminder and blockers"] if equipped.has_the_catalog else []),
        "the bot's name on its commits" if os.environ.get(REACHED_BY) else "the bot's git and gh",
    ]
    return "".join(
        (
            f"\nIts worker has {' and '.join(has)}.",
            *(f"\nIts worker is MISSING {problem}." for problem in equipped.missing),
            *(["\nIts worker takes what launch.py tell gives it."] if equipped.hears else []),
        )
    )


def told_at_the_start(direction: Direction) -> str:
    if direction.problem:
        return f"\nIts worker is MISSING the DIRECTION.md of {direction.repository}: {direction.problem}."
    if not direction.text:
        return f"\n{direction.repository} has no DIRECTION.md."
    return f"\nIts worker has the DIRECTION.md of {direction.repository}."


def link_codex_login(home: Path, profile: Path) -> None:
    (home / CODEX_LOGIN).symlink_to(profile / CODEX_LOGIN)


@dataclass(frozen=True)
class Worker:
    words: tuple[str, ...] = ()
    environment: tuple[str, ...] = ()
    folder: Path | None = None


def session_folder(root: Path, name: str, account: Account) -> Path | None:
    return None if account.profile is None else Path(tempfile.mkdtemp(prefix=f"{name}-", dir=root))


def prepared_worker(folder: Path | None, choice: Choice, settings: str, given: list[Direction], equipped: Equipment) -> Worker:
    harness, account = choice.harness, choice.account
    if folder is None or account.profile is None:
        return Worker(("--settings", json.dumps(CLAUDE_SETTINGS)) if harness == "claude" else ())
    file = folder / SETTINGS_FILES[harness]
    told = told_to_a_builder(given, equipped)
    if harness == "claude":
        (folder / "projects").symlink_to(account.profile / "projects")
        file.write_text(equipped_claude_settings(settings, folder, equipped))
        prompt = folder / "DIRECTION.md"
        prompt.write_text(told)
        files = ("--settings", str(file), "--append-system-prompt-file", str(prompt))
        words = (*CLAUDE_REPOSITORY_FILES_ONLY, *files, *claude_plugin_words(folder, equipped))
        return Worker(words, ("-e", f"{PROFILE_VARIABLES[harness]}={account.profile}"), folder)
    file.write_text(toml_text("developer_instructions", told) + settings + codex_equipment(folder, equipped))
    link_codex_login(folder, account.profile)
    return Worker(codex_skill_words(folder, equipped), ("-e", f"{PROFILE_VARIABLES[harness]}={folder}"), folder)


def settings_of(options: argparse.Namespace, choice: Choice, program: str) -> str:
    if options.only_reads and choice.account.profile is not None:
        return codex_reader_settings(choice.account.profile, program)
    return worker_settings(choice.harness, choice.account)


def require_a_codex_reader(options: argparse.Namespace, choice: Choice) -> None:
    if choice.harness != "codex" or choice.account.profile is None:
        message = "--only-reads holds only for Codex on a profile. Name --harness codex, and set AGENT_ACCOUNTS or name --profile"
        raise RefusedError(message)
    if not (options.form and options.answer):
        message = "--only-reads leaves one answer and nothing else: name its JSON schema with --form and its file with --answer"
        raise RefusedError(message)


def prepared_reader(folder: Path | None, profile: Path | None, settings: str, options: argparse.Namespace) -> Worker:
    if folder is None or profile is None:
        message = "a session that only reads needs a profile"
        raise RefusedError(message)
    (folder / SETTINGS_FILES["codex"]).write_text(settings)
    link_codex_login(folder, profile)
    files = ("--output-schema", str(Path(options.form).resolve()), "--output-last-message", str(Path(options.answer).resolve()))
    return Worker(("--skip-git-repo-check", "--ignore-rules", *files), ("-e", f"{PROFILE_VARIABLES['codex']}={folder}"), folder)


def where_it_runs(account: Account) -> str:
    if account.account_id:
        return f"the {account.provider} account {account.label!r} Use next chose"
    if account.profile is not None:
        return "the profile --profile names"
    return f"your own environment, with no account chosen, since {ACCOUNTS} is not set"


def receipt_problem(account: Account, launched_at: datetime) -> str | None:
    receipt = {
        "schemaVersion": 1,
        "provider": account.provider,
        "accountID": account.account_id,
        "launchedAt": launched_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        context_panel("--record-launch", "--launcher", RECEIPT_LAUNCHER, given=json.dumps(receipt))
    except UnavailableError as error:
        return str(error)
    return None


def installed_agent(harness: str) -> str:
    program = HARNESSES[harness][0]
    found = shutil.which(program)
    if found is None:
        message = f"{program} is not on this session's PATH, so there is no {harness} agent to start"
        raise RefusedError(message)
    return found


def agent_words(program: str, how: list[str], model: str | None, worker: Worker) -> list[str]:
    return [program, *how[1:], *worker.words, *(["--model", model] if model else [])]


def reading(prompt: Path, agent: list[str], overrides: tuple[str, ...]) -> list[str]:
    unset = [word for variable in (*INHERITED_TMUX, WATCH, *overrides) for word in ("-u", variable)]
    return ["/usr/bin/env", *unset, NOBODY_AT_THE_TERMINAL, "/bin/sh", "-c", 'exec "$@" < "$0"', str(prompt), *agent]


def conversation_words(harness: str, conversation: str | None, *, continuing: bool) -> list[str]:
    if harness != "claude" or conversation is None:
        return []
    return ["--resume" if continuing else "--session-id", conversation]


def overrides_of(harness: str, account: Account) -> tuple[str, ...]:
    return () if account.profile is None else CREDENTIAL_OVERRIDES[harness]


def issue_named(given: str | None) -> str | None:
    if given is None:
        return None
    found = ISSUE.fullmatch(given)
    if found is None:
        message = f"{given!r} names no issue: give --issue a number, such as 215, or OWNER/REPOSITORY#215 for another repository"
        raise RefusedError(message)
    return f"{found['repository'] or ''}#{found['number']}"


def seat_of(folder: Path) -> str | None:
    command = ["git", "-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"]
    try:
        return said_by("git rev-parse --git-common-dir", command, GITHUB_SECONDS).strip() or None
    except UnavailableError:
        return None


def seat_that_starts() -> str | None:
    return seat_of(Path(os.environ.get(STARTED_BY) or Path.cwd()))


def started_ids(path: Path, name: str, command: list[str], cwd: Path, environment: tuple[str, ...]) -> dict[str, Any]:
    chained = ["start-server", ";", "set-option", "-g", "remain-on-exit", "on", ";"]
    session = ["new-session", "-d", "-s", name, "-c", str(cwd), *environment, "-P", "-F", STARTED_FORMAT]
    try:
        done = tmux(path, *chained, *session, *command)
    except UnknownError as error:
        if isinstance(error.__cause__, OSError):
            raise NothingStartedError(str(error)) from error
        raise
    if done.stderr.startswith((f"error creating {path} (", f"error connecting to {path} (")):
        message = f"tmux started nothing: {done.stderr.strip()}"
        raise NothingStartedError(message)
    fields = done.stdout.strip().split("\t")
    if done.returncode != 0 or len(fields) != len(STARTED_FORMAT.split("\t")):
        message = f"tmux gave no clear answer to the start ({' '.join(done.stderr.split()) or done.stdout.strip() or 'nothing'})"
        raise UnknownError(message)
    session_id, pane_id, pid, server_pid, server_started = fields
    return {
        "boot": boot_id(),
        "session_id": session_id,
        "pane_id": pane_id,
        "pid": pid,
        "server_pid": server_pid,
        "server_started": server_started,
    }


def require_tmux() -> None:
    if shutil.which("tmux") is None:
        message = "tmux is not on this session's PATH, so there is nothing to run the session in"
        raise RefusedError(message)


def require_working_folder(record: dict[str, Any]) -> None:
    if not Path(record["cwd"]).is_dir():
        problem = f"{record['name']} cannot continue in {record['cwd']}. Restore its working folder first"
        raise RefusedError(problem)


def brief_named(given: str) -> Path:
    brief = Path(given).resolve()
    if not brief.is_file():
        message = f"there is no brief at {brief}; write the task for the session into a file and name it with --brief"
        raise RefusedError(message)
    return brief


def start(options: argparse.Namespace) -> Outcome:
    if options.on:
        return start_there(options)
    root = session_root()
    require_name(options.name)
    require_unrecorded(root, options.name)
    issue = issue_named(options.issue)
    brief = brief_named(options.brief)
    require_tmux()
    cwd = Path(options.cwd or Path.cwd()).resolve()
    choice = chosen(options)
    harness, account = choice.harness, choice.account
    program = installed_agent(harness)
    if options.only_reads:
        program = os.path.realpath(program)
    if options.only_reads:
        require_a_codex_reader(options, choice)
    is_a_builder = account.profile is not None and not options.only_reads
    given = directions_for(options, cwd) if is_a_builder else []
    equipped = equipment() if is_a_builder else Equipment()
    settings = settings_of(options, choice, program)
    with held(root, options.name):
        path = socket_for(root, options.name)
        require_unrecorded(root, options.name)
        require_unused(path)
        folder = session_folder(root, options.name, account)
        worker = (
            prepared_reader(folder, account.profile, settings, options)
            if options.only_reads
            else prepared_worker(folder, choice, settings, given, equipped)
        )
        conversation = str(uuid.uuid4()) if worker.folder else None
        begins = agent_words(program, HARNESSES[harness], options.model, worker)
        continues = agent_words(program, CONTINUES[harness], options.model, worker)
        command = reading(
            brief, begins + conversation_words(harness, conversation, continuing=False), overrides_of(harness, account)
        )
        record: dict[str, Any] = {
            "name": options.name,
            "harness": harness,
            "why": choice.why,
            "model": options.model,
            "brief": str(brief),
            "cwd": str(cwd),
            "issue": issue,
            "seat": seat_that_starts(),
            "command": command,
            "continues": continues + conversation_words(harness, conversation, continuing=True) if worker.folder else None,
            "conversation": conversation,
            "files": str(worker.folder) if worker.folder else None,
            "socket": str(path),
            "started_at": datetime.now(UTC).isoformat(),
        }
        written(root, options.name, record)
        try:
            record |= started_ids(path, options.name, command, cwd, worker.environment)
        except UnknownError as error:
            message = f"{error}. The session may be running: check it with launch.py status {options.name}"
            raise UnknownError(message) from error
        written(root, options.name, record)
    message = (
        f"started {options.name}: {harness} works on {brief} in {cwd}, on {where_it_runs(account)}."
        f"{''.join(map(told_at_the_start, given))}"
        f"{ONLY_READS if options.only_reads else told_of_the_equipment(choice, equipped)}\n"
        f"Why {harness}: {choice.why}.\n"
        f"Watch it with: {attach_command(record)}\n"
        f"When it has ended, close it with: launch.py close {options.name}{choice.capacity}"
    )
    unsent = receipt_problem(account, datetime.fromisoformat(record["started_at"])) if account.account_id else None
    if unsent:
        message += (
            f"\nIts launch receipt was not sent: {unsent}. The session runs, so do not start it again; "
            "Use next will count it once Context Panel next reads that account"
        )
    started = Outcome("start", "started", options.name, message, record["pid"], record["started_at"], program_of(record))
    return replace(started, exit_code=2) if unsent else started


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
    if has_restarted(record):
        return None
    left = [pid for pid in (record["pid"], record["server_pid"]) if may_run(pid)]
    if not left:
        return None
    return (
        f"unknown: its tmux server does not answer at {record['socket']}, but process {', '.join(left)}, "
        "which it recorded, still exists"
    )


def question_of(record: dict[str, Any]) -> str:
    try:
        return (Path(record["files"]) / QUESTION).read_text() if record.get("files") else ""
    except FileNotFoundError:
        return ""


def limit_report(line: bytes) -> bool | None:
    match json.loads(line):
        case {"type": "event_msg", "payload": {"type": "task_complete", "error": error}}:
            return is_json_object(error) and error.get("codex_error_info") == "usage_limit_exceeded"
        case {"type": "event_msg", "payload": {"type": "task_complete" | "task_started" | "turn_aborted"}}:
            return False
        case {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "quotaLimits": {"status": "rejected"}}:
            return True
        case {"type": "assistant" | "user"}:
            return False
        case _:
            return None


def ran_out(record: dict[str, Any]) -> bool:
    if not record.get("files"):
        return False
    for path in transcripts_of(record):
        limited = False
        try:
            with path.open("rb") as transcript:
                for line in transcript:
                    if not limited and b"usage_limit_exceeded" not in line and b"quotaLimits" not in line:
                        continue
                    if (report := limit_report(line)) is not None:
                        limited = report
        except OSError, ValueError:
            return False
        if limited:
            return True
    return False


def need_of(record: dict[str, Any]) -> str:
    if record.get("on"):
        return heard_from(record)[0]
    state = state_of(record)
    if state != "ended":
        return state
    if ran_out(record):
        return "limited"
    return "asks" if question_of(record) else state


def moment_left(message: Path) -> float:
    try:
        return message.stat().st_mtime
    except FileNotFoundError:
        return 0


def untaken(record: dict[str, Any]) -> list[Path]:
    if not record.get("files"):
        return []
    return sorted(Path(record["files"]).glob(f"{TOLD}/*.md"), key=moment_left)


def state_said(record: dict[str, Any]) -> tuple[str, str]:
    if record.get("on"):
        return heard_from(record)
    name = record["name"]
    state = need_of(record)
    message = f"{name}: {state}"
    if waiting := len(untaken(record)):
        message += f"\n{waiting} of the messages it was told are not taken yet: it takes them after its step, or when told again"
    if state == "ended" and is_recorded_server(record):
        message += f"\nIts last lines:\n{last_lines(output_of(record))}"
    if state == "limited":
        ways = (
            "with --same-account after a reset" if os.environ.get(REACHED_BY) else "for Use next or add --same-account after a reset"
        )
        message += f"\nLogin limit. Run launch.py tell {name} FILE {ways}"
    if state == "asks":
        message += f"\nIts last answer:\n{last_lines(question_of(record))}\nAnswer it with: launch.py tell {name} FILE"
    if state == "ended":
        message += f"\nClose it with: launch.py close {name}"
    if state == "running" and is_recorded_server(record):
        message += f"\nWatch it with: {attach_command(record)}"
    return state.split(":")[0].split(" ")[0], message


def status(options: argparse.Namespace) -> Outcome:
    root = session_root()
    require_name(options.name)
    record = recorded(root, options.name)
    if record is None:
        raise RefusedError(unrecorded(root, options.name))
    decision, message = state_said(record)
    return Outcome("status", decision, options.name, message)


def profile_of(record: dict[str, Any]) -> Path:
    if record.get("files") and (link := Path(record["files"]) / "projects").is_symlink():
        return link.readlink().parent
    if not is_recorded_server(record):
        return Path.home() / ".claude"
    variable = PROFILE_VARIABLES["claude"]
    for scope in (("-t", record["session_id"]), ("-g",)):
        said = answer(record, "show-environment", *scope, variable)
        if said and said.startswith(f"{variable}="):
            return Path(said.strip().partition("=")[2])
    return Path.home() / ".claude"


def transcripts_of(record: dict[str, Any]) -> list[Path]:
    if record["harness"] == "codex":
        return sorted(Path(record["files"]).glob("sessions/**/*.jsonl"))[:1]
    return sorted(profile_of(record).glob(f"projects/*/{record['conversation']}.jsonl"))


def opening_of(message: str) -> str:
    return f"{FROM_THE_SEAT} ({message}):"


def is_in_its_transcript(record: dict[str, Any], message: str) -> bool:
    return any(opening_of(message).encode() in transcript.read_bytes() for transcript in transcripts_of(record))


def message_name(text: str) -> str:
    return f"tell-{hashlib.sha256(text.encode()).hexdigest()[:8]}"


def message_from(file: Path) -> str:
    try:
        text = file.read_text().strip()
    except (OSError, ValueError) as error:
        message = f"the message {file} could not be read ({error.__class__.__name__}); write what to tell the builder into a file"
        raise RefusedError(message) from error
    if not text or len(text) > LONGEST_MESSAGE:
        message = (
            f"the message {file} holds {len(text)} characters, and a builder takes 1 to {LONGEST_MESSAGE} whole; "
            "put longer material in a file it can read and name that file in the message"
        )
        raise RefusedError(message)
    return text


def tellable(root: Path, name: str) -> dict[str, Any]:
    record = recorded(root, name)
    if record is None:
        raise RefusedError(unrecorded(root, name))
    if record.get("closed_at"):
        message = f"{name} was closed at {record['closed_at']}, and a closed builder is not reopened; start a new one for the work"
        raise RefusedError(message)
    if not (record.get("files") and record.get("continues")):
        message = (
            f"{name} has no folder of its own to be told in: it was started with no account chosen, or by a launcher "
            "from before tell. Let it end and start the next one on a profile"
        )
        raise RefusedError(message)
    return record


def moment_written(file: Path) -> str | None:
    try:
        return datetime.fromtimestamp(file.stat().st_mtime, UTC).isoformat(timespec="seconds")
    except FileNotFoundError:
        return None


def when_told_before(folder: Path, message: str) -> str | None:
    return next(filter(None, (moment_written(folder / kept / f"{message}.md") for kept in (TOLD, HEARD))), None)


def left_for_it(folder: Path, message: str, text: str) -> None:
    for kept in (TOLD, HEARD):
        (folder / kept).mkdir(mode=0o700, exist_ok=True)
    partial = folder / f".{message}.partial"
    partial.write_text(f"{opening_of(message)}\n\n{text}\n")
    partial.replace(folder / TOLD / f"{message}.md")


def continuing_words(record: dict[str, Any]) -> list[str]:
    if record["harness"] == "claude":
        return record["continues"]
    conversations = [named for path in transcripts_of(record) for named in CODEX_CONVERSATION.findall(path.stem)]
    if not conversations:
        message = f"{record['name']} left no transcript, so there is no conversation to continue; start a new builder"
        raise RefusedError(message)
    return [*record["continues"], conversations[0]]


def continuation_account(record: dict[str, Any], *, choice: str | None) -> Account:
    harness = record["harness"]
    if choice == "next" or (choice is None and ran_out(record)):
        if not os.environ.get(ACCOUNTS):
            problem = f"set {ACCOUNTS} to the seat's account file before continuing on Use next"
            raise RefusedError(problem)
        return chosen_by_use_next(account_snapshot(), seat_entries(), harness)
    if harness == "codex":
        return Account()
    if not (Path(record["files"]) / "projects").is_symlink() and not is_recorded_server(record):
        problem = f"{record['name']} lost its server and has no profile link. Use tell with --use-next"
        raise RefusedError(problem)
    return Account(profile_of(record))


def continuation_environment(record: dict[str, Any], account: Account, link: Path) -> tuple[str, ...]:
    folder = Path(record["files"])
    harness = record["harness"]
    profile = account.profile
    if harness == "claude":
        if profile is None or not any((profile / "projects").glob(f"*/{record['conversation']}.jsonl")):
            problem = f"{record['name']} has no transcript on that profile. Check its shared projects folder or use --use-next"
            raise RefusedError(problem)
        target = profile / "projects"
        home = profile
    else:
        home = folder
        target = profile / CODEX_LOGIN if profile else link
        if not target.is_file():
            problem = "the Codex login is missing. Check the profile or use --use-next"
            raise RefusedError(problem)
    if link.exists() and not link.is_symlink():
        problem = f"the profile link of {record['name']} is a file or folder. Check the builder's folder before continuing"
        raise RefusedError(problem)
    if link != target:
        point_to(link, target)
    return "-e", f"{PROFILE_VARIABLES[harness]}={home}"


def point_to(link: Path, target: Path | None) -> None:
    if target is None:
        link.unlink(missing_ok=True)
    elif not link.is_symlink() or link.readlink() != target:
        partial = link.with_name(f".{link.name}.partial")
        if partial.is_symlink():
            partial.unlink()
        partial.symlink_to(target)
        partial.replace(link)


def respawned_ids(record: dict[str, Any], command: list[str], environment: tuple[str, ...]) -> dict[str, Any]:
    pane = record["pane_id"]
    done = tmux(Path(record["socket"]), "respawn-pane", "-t", pane, "-c", record["cwd"], *environment, *command)
    if done.returncode and done.stderr.startswith(("respawn pane failed:", "can't find pane:")):
        problem = f"tmux refused to continue {record['name']}. Check its pane and run tell again"
        raise FailedError(problem)
    if done.returncode == 0 and is_recorded_server(record):
        pid = (answer(record, "display-message", "-p", "-t", pane, "#{pane_pid}") or "").strip()
        if pid.isdigit():
            return {"pid": pid, "boot": boot_id()}
    problem = f"tmux did not confirm the new process for {record['name']}. Check it with {attach_command(record)}"
    raise UnknownError(problem)


def can_reuse_server(root: Path, record: dict[str, Any]) -> bool:
    if is_recorded_server(record):
        return True
    if still := not_gone(record):
        raise UnknownError(still)
    path = Path(record["socket"])
    if socket_for(root, record["name"]) != path:
        problem = f"the socket for {record['name']} has moved. Check {ROOT} before continuing"
        raise RefusedError(problem)
    require_unused(path)
    return False


def continued_with(root: Path, record: dict[str, Any], message: Path, *, choice: str | None) -> None:
    name = record["name"]
    folder = Path(record["files"])
    path = Path(record["socket"])
    same_server = can_reuse_server(root, record)
    words = continuing_words(record)
    require_working_folder(record)
    link = folder / ("projects" if record["harness"] == "claude" else CODEX_LOGIN)
    before = link.readlink() if link.is_symlink() else None
    try:
        account = continuation_account(record, choice=choice)
        environment = continuation_environment(record, account, link)
    except RefusedError as error:
        if choice == "same":
            raise
        problem = f"{error}. To keep its login after the limit resets, tell it with --same-account"
        raise RefusedError(problem) from error
    prompt = folder / HEARD / message.name
    if account.account_id and record["harness"] == "claude" and "--allow-account-switch" not in words:
        words = [*words, "--allow-account-switch"]
    command = reading(prompt, words, CREDENTIAL_OVERRIDES[record["harness"]])
    message.replace(prompt)
    written(root, name, record | {"pid": None})
    began = datetime.now(UTC)
    try:
        ids = (
            respawned_ids(record, command, environment)
            if same_server
            else started_ids(path, name, command, Path(record["cwd"]), environment)
        )
    except (FailedError, NothingStartedError) as error:
        point_to(link, before)
        prompt.replace(message)
        written(root, name, record)
        problem = f"{name} was not continued, and its message still waits. {error}"
        raise FailedError(problem) from error
    if record["harness"] == "claude":
        ids["continues"] = words
    written(root, name, record | ids | {"started_at": began.isoformat()})
    (folder / QUESTION).unlink(missing_ok=True)
    if account.account_id:
        say(f"Continued {name} on {where_it_runs(account)}.")
        if unsent := receipt_problem(account, began):
            problem = f"{name} continued, but its launch receipt was not sent: {unsent}. Check status before telling it again"
            raise UnknownError(problem)


def given_back(folder: Path, message: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        (folder / HEARD / f"{message}.md").replace(folder / TOLD / f"{message}.md")


def moved_along(root: Path, name: str, message: str, *, may_give_back: bool, choice: str | None) -> bool:
    with held(root, name):
        record = tellable(root, name)
        state = state_of(record)
        if state.startswith("unknown"):
            problem = f"whether {name} runs is unknown ({state.removeprefix('unknown: ')}), so nothing shows it has {message}"
            raise UnknownError(problem)
        if state != "ended" or is_in_its_transcript(record, message):
            return False
        if may_give_back:
            given_back(Path(record["files"]), message)
        waiting = untaken(record)
        if not waiting:
            return False
        try:
            continued_with(root, record, waiting[0], choice=choice)
        except RefusedError:
            if not may_give_back:
                (Path(record["files"]) / TOLD / f"{message}.md").unlink(missing_ok=True)
            raise
        return True


def left_once(root: Path, name: str, text: str, *, choice: str | None) -> tuple[str, str]:
    with held(root, name):
        record = tellable(root, name)
        require_tmux()
        state = state_of(record)
        if state.startswith("unknown"):
            problem = f"{name} was told nothing, because whether it runs is unknown ({state.removeprefix('unknown: ')})"
            raise UnknownError(problem)
        if choice == "next" and state == "running":
            problem = f"{name} is running. Let it end before changing accounts, or tell it without --use-next"
            raise RefusedError(problem)
        message = message_name(text)
        if state == "ended":
            require_working_folder(record)
            if is_in_its_transcript(record, message) and (choice == "next" or question_of(record) or ran_out(record)):
                message = message_name(record["started_at"] + "\0" + text)
        before = when_told_before(Path(record["files"]), message)
        if before is None:
            left_for_it(Path(record["files"]), message, text)
            return message, ""
        return message, f"{name} was already told this text at {before}, so it was not told again. "


def undelivered(record: dict[str, Any], message: str, within: int) -> Outcome:
    name = record["name"]
    if (Path(record["files"]) / TOLD / f"{message}.md").is_file():
        said = (
            f"not delivered yet: {name} is in the middle of a step and takes {message} when that step ends. "
            "look counts it until then; run the same tell again to see whether it has it"
        )
        return Outcome("tell", "undelivered", name, said, exit_code=3)
    if state_of(record) == "ended":
        said = f"not delivered: {name} took {message} and ended, and its transcript does not show it. Read what it did first.\n"
        return Outcome("tell", "undelivered", name, said + state_said(record)[1], exit_code=3)
    problem = (
        f"{message} was handed to {name}, but its transcript did not show it within {within} seconds. "
        f"Run the same tell again; if it still does not show, read launch.py status {name}"
    )
    raise UnknownError(problem)


def tell(options: argparse.Namespace) -> Outcome:
    root = session_root()
    require_name(options.name)
    text = message_from(Path(options.file))
    record = recorded(root, options.name)
    if record is not None and record.get("on"):
        return tell_there(root, record, text, options)
    message, again = left_once(root, options.name, text, choice=options.choice)
    deadline = time.monotonic() + options.within
    was_continued = False
    while True:
        record = tellable(root, options.name)
        if is_in_its_transcript(record, message):
            how = "; it had ended, and continues with it" if was_continued else ""
            said = f"{again}delivered {message} to {options.name}: its own transcript shows the message{how}"
            return Outcome("tell", "delivered", options.name, said)
        was_continued = was_continued or moved_along(root, options.name, message, may_give_back=bool(again), choice=options.choice)
        if time.monotonic() >= deadline:
            late = undelivered(tellable(root, options.name), message, options.within)
            return replace(late, message=again + late.message)
        time.sleep(1)


def is_this_seats(record: dict[str, Any], seat: str | None) -> bool:
    return seat is None or record.get("seat") in {None, seat}


def open_records(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    found: list[dict[str, Any]] = []
    problems: list[str] = []
    for path in sorted(path for path in root.iterdir() if path.suffix == ".json"):
        try:
            record = recorded(root, path.stem)
        except FailedError as error:
            problems.append(str(error))
            continue
        if record is not None and not record.get("closed_at"):
            found.append(record)
    return found, problems


def waited_for(root: Path, names: list[str], seat: str | None) -> tuple[list[dict[str, Any]], list[str]]:
    found, problems = open_records(root)
    if not names:
        return [record for record in found if is_this_seats(record, seat)], problems
    missing = sorted(set(names) - {record["name"] for record in found})
    if missing:
        message = f"{', '.join(missing)} is no open builder in {root}, so there is nothing to wait for; look with look.py"
        raise RefusedError(message)
    return [record for record in found if record["name"] in names], []


def what_it_needs(record: dict[str, Any], away_since: dict[str, float]) -> str | None:
    try:
        decision, said = state_said(record)
        away_since.pop(record["name"], None)
    except AwayError as error:
        if time.monotonic() - away_since.setdefault(record["name"], time.monotonic()) < AWAY_SECONDS:
            return None
        decision, said = "unknown", f"{record['name']}: unknown: {error}"
    except UnknownError as error:
        decision, said = "unknown", f"{record['name']}: unknown: {error}"
    if decision == "running":
        return None
    why = {"asks": "it asks", "ended": "it ended", "limited": "its login ran out"}.get(decision, "it cannot be read")
    return f"{record['name']} needs you: {why}.\n{said}"


def is_locked(file: Path) -> bool:
    try:
        with file.open() as probe:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def wakes_by_itself_for(builders: list[dict[str, Any]], seat: str | None) -> bool:
    watch = os.environ.get(WATCH)
    return bool(watch and seat) and all(is_this_seats(builder, seat) for builder in builders) and is_locked(Path(str(watch)))


def wait(options: argparse.Namespace) -> Outcome:
    root = session_root()
    for name in options.names:
        require_name(name)
    seat = seat_that_starts()
    if seat is None and not options.names:
        message = "this folder names no seat, so which builders are yours is unknown. Name them, or run wait in the seat's checkout"
        raise RefusedError(message)
    away_since: dict[str, float] = {}
    while True:
        builders, problems = waited_for(root, options.names, seat)
        needs = [
            *(f"UNKNOWN: {problem}" for problem in problems),
            *filter(None, (what_it_needs(builder, away_since) for builder in builders)),
        ]
        if needs:
            return Outcome("wait", "needed", "", "\n\n".join(needs))
        if not builders:
            return Outcome("wait", "nothing", "", "no builder of this seat is open, so there is nothing to wait for")
        if wakes_by_itself_for(builders, seat):
            names = ", ".join(builder["name"] for builder in builders)
            message = (
                f"still running: {names}. This seat's own watch is running and wakes it when one ended, asks or cannot be read, "
                "once its turn has ended. Nothing is left to wait for in this turn, so it can end now"
            )
            return Outcome("wait", "watched", "", message)
        time.sleep(LOOK_AGAIN_THERE_SECONDS if any(builder.get("on") for builder in builders) else LOOK_AGAIN_SECONDS)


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
        if record.get("on"):
            return close_there(root, record)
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
        "name": outcome.name or getattr(options, "name", None) or "",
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
    starting.add_argument("--harness", choices=sorted(HARNESSES), help="the agent to run (default: Context Panel's most room)")
    starting.add_argument("--because", help="why --harness, when Context Panel could choose the provider")
    starting.add_argument("--model", help="the model the agent runs, as its harness names it")
    starting.add_argument("--cwd", help="the folder the session works in (default the current folder)")
    starting.add_argument("--issue", help="the issue the session works for: a number, or OWNER/REPOSITORY#NUMBER")
    starting.add_argument("--profile", help="the profile folder to run on, instead of the account Context Panel's Use next chooses")
    starting.add_argument("--on", metavar="MACHINE", help="run it on this machine instead of here, as docs/launch.md shows")
    starting.add_argument("--directions", help=argparse.SUPPRESS)
    starting.add_argument("--only-reads", action="store_true", help="Codex reads --cwd and nothing else, and leaves one answer")
    starting.add_argument("--form", help="with --only-reads: the file with the JSON schema of the answer")
    starting.add_argument("--answer", help="with --only-reads: the file the answer goes to")
    checking = actions.add_parser("status", help="say whether a recorded session is running, ended or closed")
    checking.add_argument("name")
    closing = actions.add_parser("close", help="close a recorded session that has ended, keeping its output")
    closing.add_argument("name")
    telling = actions.add_parser("tell", help="give a builder a message in its conversation, and say whether it has it")
    telling.add_argument("name")
    telling.add_argument("file", help="the file holding the message")
    accounts = telling.add_mutually_exclusive_group()
    accounts.add_argument("--use-next", dest="choice", action="store_const", const="next", help="use the account Use next picks now")
    accounts.add_argument(
        "--same-account", dest="choice", action="store_const", const="same", help="retry on its own login after a limit"
    )
    telling.add_argument("--within", type=int, default=TOLD_WITHIN_SECONDS, help="seconds to wait for its transcript to show it")
    waiting = actions.add_parser("wait", help="return when a builder of this seat needs it; at once in a Codex seat that watches")
    waiting.add_argument("names", nargs="*", help="wait for these builders only (default: every open one of this seat)")
    return parser.parse_args(arguments)


def outcome_of(options: argparse.Namespace) -> Outcome:
    actions = {"start": start, "status": status, "close": close, "tell": tell, "wait": wait}
    name = getattr(options, "name", None) or ""
    try:
        return actions[options.action](options)
    except RefusedError as error:
        return Outcome(options.action, "refused", name, f"refused: {error}")
    except FailedError as error:
        return Outcome(options.action, "failed", name, f"failed: {error}")
    except UnknownError as error:
        return Outcome(options.action, "unknown", name, f"UNKNOWN: {error}")


def main() -> int:
    options = parsed(sys.argv[1:])
    leave_the_environment_uv_made_for_this_script()
    outcome = outcome_of(options)
    say(outcome.message)
    log_run(outcome, options)
    return {"refused": 1, "failed": 2, "unknown": 2}.get(outcome.decision, outcome.exit_code)


if __name__ == "__main__":
    sys.modules["launch"] = sys.modules[__name__]
    sys.exit(main())

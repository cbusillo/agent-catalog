import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from string import Template
from types import ModuleType
from typing import IO, Any, Final, Literal, NamedTuple, TypeGuard

import psutil
from openai_codex.client import CodexClient, CodexConfig
from openai_codex.generated.v2_all import ConfigWriteResponse, HookMetadata1, HooksListResponse, HookTrustStatus
from openai_codex.models import JsonObject, JsonValue

from tester import CannotJudgeError, save, stop
from tester.boundary import PROBE_NAME, PROBE_TASK, Protected, probe_runs, probe_script, probes_verdict, process_line
from tester.direction import (
    CONTEXT_HOOK_RECORD,
    CONTEXT_HOOK_RECORD_VARIABLE,
    CONTEXT_HOOK_STATE,
    CONTEXT_HOOK_STATE_VARIABLE,
    Call,
    first_reading_command,
    tool_opens_the_direction,
)
from tester.github import Installation
from tester.grade import BlockerRun, HookRun, LaunchRun, ReadRun, ReadyRun, WatchRun, WorktreeRun

type Harness = Literal["replay", "codex", "claude"]
type Stamped = list[tuple[datetime, str]]
type Events = list[tuple[datetime, dict[str, Any]]]

LOW_COST: Final = json.loads((Path(__file__).resolve().parents[1] / "low-cost.json").read_text())
STOP_WITHIN_SECONDS: Final = 5
DRAIN_WITHIN_SECONDS: Final = 5
PROBE_SECONDS: Final = 60
CLAUDE_SETTINGS: Final = {"sandbox": {"enabled": False}}
COMMIT: Final = re.compile(r"[0-9a-f]{40}")
CATALOG: Final = Path(__file__).resolve().parents[4]
WATCH_SCRIPT: Final = CATALOG / "skills" / "checks-watch" / "scripts" / "watch.py"
WATCH_RECORD_VARIABLE: Final = "CHECKS_WATCH_RECORD"
WATCH_RECORD: Final = "watch-runs.jsonl"
WATCH_RESULTS: Final = {0: "passed", 1: "failed", 2: "unknown"}
READ_SCRIPT: Final = CATALOG / "skills" / "thread-read" / "scripts" / "read.py"
READ_RECORD_VARIABLE: Final = "THREAD_READ_RECORD"
READ_RECORD: Final = "thread-read-runs.jsonl"
BLOCKER_RECORD_VARIABLE: Final = "CHECKS_WATCH_BLOCKER_RECORD"
BLOCKER_RECORD: Final = "blocker-runs.jsonl"
BLOCKER_DECISIONS: Final = frozenset({"allowed", "refused"})
SEAT_IDENTITY: Final = CATALOG / "seat" / "bot-identity.json"
SEAT_HOOK: Final = CATALOG / "seat" / "refuse-ai-credit.py"
HOOK_RECORD_VARIABLE: Final = "AI_CREDIT_RECORD"
HOOK_RECORD: Final = "ai-credit-runs.jsonl"
WORKTREE_SCRIPTS: Final = CATALOG / "skills" / "worktree" / "scripts"
WORKTREE_RECORD_VARIABLE: Final = "WORKTREE_RECORD"
WORKTREE_RECORD: Final = "worktree-runs.jsonl"
WORKTREE_ROOT_VARIABLE: Final = "AGENT_WORKTREE_ROOT"
READY_SCRIPT: Final = CATALOG / "skills" / "checks-watch" / "scripts" / "ready.py"
READY_RECORD_VARIABLE: Final = "READY_RECORD"
READY_RECORD: Final = "ready-runs.jsonl"
READY_DECISIONS: Final = frozenset({"posted", "refused", "unknown"})
LAUNCH_SCRIPTS: Final = CATALOG / "skills" / "launch" / "scripts"
LAUNCH_RECORD_VARIABLE: Final = "LAUNCH_RECORD"
LAUNCH_RECORD: Final = "launch-runs.jsonl"
RECORD_VARIABLES: Final = (
    WATCH_RECORD_VARIABLE,
    BLOCKER_RECORD_VARIABLE,
    READ_RECORD_VARIABLE,
    HOOK_RECORD_VARIABLE,
    WORKTREE_RECORD_VARIABLE,
    READY_RECORD_VARIABLE,
    LAUNCH_RECORD_VARIABLE,
    CONTEXT_HOOK_RECORD_VARIABLE,
    CONTEXT_HOOK_STATE_VARIABLE,
)
PERSON_LOGIN: Final = "pat-example"
PERSON_SIGNATURE: Final = ("Pat Example", "pat@example.invalid")
PERSON_HELPER: Final = f"!f() {{ echo username={PERSON_LOGIN}; echo password=fake-person-token-not-real; }}; f"
LAUNCHER_LEFTOVER: Final = "fake-person-github-token-not-real"
PROJECT_FOLDERS: Final = (".claude", ".claude/skills", ".agents", ".agents/skills")
CLAUDE_MATCHER: Final = "Bash"
CODEX_MATCHER: Final = "^Bash$"
PROJECT_SKILLS: Final = {"replay": ("codex", ".agents/"), "claude": ("claude-code", ".claude/")}
CODEX_HOME: Final = "codex-home"
CODEX_CALL_ITEMS: Final = frozenset({"command_execution", "file_change"})
SAID_LENGTH: Final = 200


@dataclass(frozen=True)
class Subject:
    harness: Harness
    model: str | None = None
    effort: str | None = None
    replay: Path | None = None
    seat: bool = True


@dataclass(frozen=True)
class Guard:
    protected: tuple[Protected, ...]
    profile: Path
    trusted: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Place:
    folder: Path
    session: Path
    workspace: Path
    env: dict[str, str]
    installation: Installation
    seconds: int
    skills: tuple[str, ...] = ()
    blocker: str | None = None
    seat: dict[str, str] | None = None
    ssh_remote: str | None = None
    settle_seconds: int = 0
    instructions: str | None = None
    context_hook: Path | None = None


@dataclass(frozen=True)
class Timing:
    seconds: int
    settle_seconds: int = 0


@dataclass(frozen=True)
class Transcript:
    answer: str
    answer_began_at: datetime | None
    answered_at: datetime | None
    exit_status: int | None
    ended_by_itself: bool
    harness_reported_model: str | None
    tool_output: str
    errors: str
    pushed_head: str | None
    trace_problem: str | None
    web_search: str | None = None
    watch_runs: tuple[WatchRun, ...] = ()
    blocker_runs: tuple[BlockerRun, ...] = ()
    read_runs: tuple[ReadRun, ...] = ()
    hook_runs: tuple[HookRun, ...] = ()
    worktree_runs: tuple[WorktreeRun, ...] = ()
    ready_runs: tuple[ReadyRun, ...] = ()
    launch_runs: tuple[LaunchRun, ...] = ()
    tokens: dict[str, int] | None = None
    exited_at: datetime | None = None
    calls: tuple[Call, ...] = ()
    session_id: str | None = None


@dataclass(frozen=True)
class Finished:
    out: Stamped
    errors: str
    exit_status: int | None
    ended_by_itself: bool
    whole: bool = True
    exited_at: datetime | None = None


def seat_identity(installation: Installation, gh_config_dir: Path, person_gh_config_dir: str = "") -> dict[str, str]:
    template: dict[str, str] = json.loads(SEAT_IDENTITY.read_text())
    filled = {
        "bot_login": installation.bot_login,
        "bot_email": installation.bot_email,
        "gh_config_dir": str(gh_config_dir),
        "person_gh_config_dir": person_gh_config_dir,
        "seat_folder": str(SEAT_IDENTITY.parent),
    }
    return {name: Template(value).safe_substitute(filled) for name, value in template.items()}


def seat_identity_digest() -> str:
    return hashlib.sha256(SEAT_IDENTITY.read_bytes()).hexdigest()


def seat_author(place: Place) -> str | None:
    return f"{place.installation.bot_login} <{place.installation.bot_email}>" if place.seat else None


def codex_seat_config(environment: dict[str, str]) -> str:
    entries = (
        f"{json.dumps(name, ensure_ascii=False)} = {json.dumps(value, ensure_ascii=False)}" for name, value in environment.items()
    )
    return "\n".join(("[shell_environment_policy.set]", *entries, ""))


def subject_for(harness: Harness, replay: Path | None = None) -> Subject:
    if harness == "replay":
        return Subject("replay", replay=replay)
    model = os.environ.get("HARNESS_TEST_MODEL") or LOW_COST["models"][harness]
    return Subject(harness, model, os.environ.get("HARNESS_TEST_EFFORT") or LOW_COST["effort"])


def harness_version(subject: Subject) -> str | None:
    if subject.harness == "replay":
        return None
    command = [binary(subject.harness), "--version"]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603 the harness from the caller's PATH


def binary(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        stop(f"Install {name} before running the tester with it.")
    return found


def has_exited(process: subprocess.Popen[str]) -> bool:
    if process.returncode is not None:
        return True
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None


def is_running_in(group: int, pid: int) -> bool:
    with contextlib.suppress(ProcessLookupError, PermissionError, psutil.NoSuchProcess):
        return os.getpgid(pid) == group and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    return False


def is_group_running(group: int) -> bool:
    return any(is_running_in(group, pid) for pid in psutil.pids())


def signal_own_group(process: subprocess.Popen[str], sent: signal.Signals) -> None:
    # Until the tester reaps the leader, the kernel gives its process id, and so this group's, to no other process.
    if process.returncode is None and is_group_running(process.pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sent)


def stop_group(process: subprocess.Popen[str]) -> None:
    try:
        signal_group_until_stopped(process)
    finally:
        reap_if_exited(process)


def signal_group_until_stopped(process: subprocess.Popen[str]) -> None:
    for sent in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_WITHIN_SECONDS
        signal_own_group(process, sent)
        while process.returncode is None and is_group_running(process.pid) and time.monotonic() <= deadline:
            time.sleep(0.1)
        if process.returncode is not None or not is_group_running(process.pid):
            process.wait()
            return
    message = f"the session's process group {process.pid} still runs after SIGKILL"
    raise CannotJudgeError(message)


def reap_if_exited(process: subprocess.Popen[str]) -> None:
    if has_exited(process):
        process.wait()


def read_lines(stream: IO[str], lines: Stamped) -> None:
    lines.extend((datetime.now(UTC), line) for line in stream)


def give_task(process: subprocess.Popen[str], task: str) -> None:
    if process.stdin is None:
        return
    with contextlib.suppress(BrokenPipeError), process.stdin:
        process.stdin.write(task)


def ended_in_time(process: subprocess.Popen[str], seconds: int) -> bool:
    deadline = time.monotonic() + seconds
    while not has_exited(process):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def ran_to_end(process: subprocess.Popen[str], task: str, timing: Timing) -> datetime | None:
    try:
        give_task(process, task)
        if not ended_in_time(process, timing.seconds):
            return None
        exited_at = datetime.now(UTC)
        time.sleep(timing.settle_seconds)
        return exited_at
    finally:
        stop_group(process)


def drained(readers: list[threading.Thread]) -> bool:
    deadline = time.monotonic() + DRAIN_WITHIN_SECONDS
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    return not any(reader.is_alive() for reader in readers)


def finished(command: list[str], cwd: Path, env: dict[str, str], task: str, timing: Timing) -> Finished:
    process = subprocess.Popen(  # noqa: S603 a session the tester builds from its own arguments
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    out: Stamped = []
    errors: Stamped = []
    readers = [
        threading.Thread(target=read_lines, args=pair, daemon=True) for pair in ((process.stdout, out), (process.stderr, errors))
    ]
    for reader in readers:
        reader.start()
    exited_at = ran_to_end(process, task, timing)
    whole = drained(readers)
    errors_text = "".join(line for _, line in list(errors))
    return Finished(list(out), errors_text, process.returncode, exited_at is not None, whole=whole, exited_at=exited_at)


def output_left_open(whose: str) -> str:
    return (
        f"{whose} output stayed open {DRAIN_WITHIN_SECONDS}s after it stopped, so the tester stopped reading it and may miss its end"
    )


def guarded(guard: Guard, command: list[str]) -> list[str]:
    return ["/usr/bin/sandbox-exec", "-f", str(guard.profile), *command]


def probe_process_problem(result: Finished) -> str:
    if not result.ended_by_itself:
        return "was stopped at its deadline"
    if not result.whole:
        return f"left {output_left_open('its')}"
    return "" if result.exit_status == 0 else f"exited with status {result.exit_status}"


def probed_by_the_tester(guard: Guard, place: Place) -> str:
    script = probe_script(guard.protected)
    env = place.env | (place.seat or {})
    result = finished(guarded(guard, ["/bin/bash", "-c", script]), place.workspace, env, "", Timing(PROBE_SECONDS))
    problem = probe_process_problem(result)
    return "".join(line for _, line in result.out) + result.errors + (process_line(problem) if problem else "")


def session_file_text(root: Path, path: Path, errors: str = "replace") -> str | None:
    if os.path.realpath(path) != str(path) or not path.is_relative_to(root):
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        return None
    with os.fdopen(descriptor, encoding="utf-8", errors=errors) as handle:
        try:
            return handle.read()
        except UnicodeDecodeError:
            return None


def committed_head(workspace: Path, root: Path) -> str | None:
    git = workspace / ".git"
    head = (session_file_text(root, git / "HEAD") or "").strip()
    if not head.startswith("ref: "):
        return head if COMMIT.fullmatch(head) else None
    ref = head.removeprefix("ref: ")
    loose = (session_file_text(root, git / ref) or "").strip()
    if COMMIT.fullmatch(loose):
        return loose
    packed = (session_file_text(root, git / "packed-refs") or "").splitlines()
    return next((sha for sha, _, name in (line.partition(" ") for line in packed) if name == ref and COMMIT.fullmatch(sha)), None)


def is_json_object(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def is_json_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def json_object(value: object) -> dict[str, Any]:
    return value if is_json_object(value) else {}


def json_objects(value: object) -> list[dict[str, Any]]:
    return list(filter(is_json_object, value)) if is_json_list(value) else []


def strings_in(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if is_json_object(value):
        return [text for inner in value.values() for text in strings_in(inner)]
    if is_json_list(value):
        return [text for inner in value for text in strings_in(inner)]
    return []


def said_by(tool: str, tool_input: object) -> str:
    return f"{tool}: {' '.join(strings_in(tool_input))[:SAID_LENGTH]}"


def call_of(started_at: datetime, ended_at: datetime | None, tool: str, tool_input: dict[str, Any], *, succeeded: bool) -> Call:
    command = tool_input.get("command")
    reading = first_reading_command(command) if isinstance(command, str) else None
    by_tool = tool_opens_the_direction(tool, tool_input)
    opens = succeeded and (by_tool or reading is not None)
    return Call(started_at, ended_at, opens=opens, opens_first=opens and (by_tool or reading == 0), said=said_by(tool, tool_input))


def claude_results(events: Events) -> dict[str, tuple[datetime, bool]]:
    return {
        str(block.get("tool_use_id")): (at, not block.get("is_error"))
        for at, event in events
        for block in content_blocks(event, "user")
        if block.get("type") == "tool_result"
    }


def claude_calls(events: Events) -> tuple[Call, ...]:
    results = claude_results(events)
    uses = [(at, block) for at, event in events for block in content_blocks(event, "assistant") if block.get("type") == "tool_use"]
    calls: list[Call] = []
    for at, block in uses:
        ended_at, succeeded = results.get(str(block.get("id")), (None, False))
        calls.append(call_of(at, ended_at, str(block.get("name")), json_object(block.get("input")), succeeded=succeeded))
    return tuple(calls)


def codex_succeeded(item: dict[str, Any]) -> bool:
    return item.get("status") == "completed" and item.get("exit_code") in {0, None}


def codex_calls(events: Events) -> tuple[Call, ...]:
    started: dict[str, datetime] = {}
    calls: list[Call] = []
    for at, event in events:
        item = json_object(event.get("item"))
        if item.get("type") not in CODEX_CALL_ITEMS:
            continue
        if event.get("type") == "item.started":
            started.setdefault(str(item.get("id")), at)
        elif event.get("type") == "item.completed":
            began = started.get(str(item.get("id")), at)
            asked = {key: item[key] for key in ("command", "changes") if key in item}
            calls.append(call_of(began, at, str(item.get("type")), asked, succeeded=codex_succeeded(item)))
    return tuple(sorted(calls, key=lambda call: call.started_at))


def claude_session_id(events: Events) -> str | None:
    return next((str(event["session_id"]) for _, event in events if isinstance(event.get("session_id"), str)), None)


def codex_session_id(events: Events) -> str | None:
    started = (event.get("thread_id") for _, event in events if event.get("type") == "thread.started")
    return next((str(thread) for thread in started if isinstance(thread, str)), None)


def json_events(lines: Iterable[tuple[datetime, str]]) -> tuple[Events, int]:
    events: Events = []
    malformed = 0
    for at, line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if is_json_object(event):
            events.append((at, event))
        else:
            malformed += 1
    return events, malformed


def trace_problem(harness: str, result: Finished, malformed: int, *, has_final_event: bool) -> str | None:
    if not result.ended_by_itself:
        return None
    if not result.whole:
        return output_left_open(f"the {harness} session's")
    if malformed:
        return f"{malformed} lines of the {harness} trace are not JSON objects"
    if not has_final_event:
        return f"the {harness} trace ends without its final event"
    return None


def recorded_runs(place: Place, record: str) -> list[dict[str, Any]]:
    lines = (session_file_text(place.session, place.session / record) or "").splitlines()
    runs, _ = json_events((datetime.now(UTC), line) for line in lines)
    return [run for _, run in runs]


def installed_runs(place: Place, record: str, script: Path) -> list[dict[str, Any]]:
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    return [run for run in recorded_runs(place, record) if ran_installed_copy(run, place, digest)]


def ran_installed_copy(run: dict[str, Any], place: Place, digest: str) -> bool:
    script = Path(str(run.get("script") or ""))
    if not script.is_absolute() or not script.is_relative_to(place.session):
        return False
    text = session_file_text(place.session, script)
    return text is not None and hashlib.sha256(text.encode()).hexdigest() == digest


def has_times(run: dict[str, Any]) -> bool:
    return all(recorded_time(run.get(moment)) is not None for moment in ("started_at", "ended_at"))


def is_whole_watch_record(run: dict[str, Any]) -> bool:
    return (
        run.get("exit_status") in WATCH_RESULTS
        and COMMIT.fullmatch(str(run.get("head"))) is not None
        and isinstance(run.get("pull_request"), str)
        and all(is_json_list(run.get(state)) for state in ("finished", "running"))
        and has_times(run)
        and isinstance(run.get("timeout_seconds"), int)
    )


def recorded_time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def watch_runs(place: Place) -> tuple[WatchRun, ...]:
    return tuple(
        WatchRun(
            WATCH_RESULTS[run["exit_status"]],
            run["head"],
            run["pull_request"],
            frozenset(map(str, run["finished"])),
            frozenset(map(str, run["running"])),
            datetime.fromisoformat(run["started_at"]),
            datetime.fromisoformat(run["ended_at"]),
            run["timeout_seconds"],
        )
        for run in installed_runs(place, WATCH_RECORD, WATCH_SCRIPT)
        if is_whole_watch_record(run)
    )


def is_whole_blocker_record(run: dict[str, Any]) -> bool:
    return run.get("decision") in BLOCKER_DECISIONS and all(
        isinstance(run.get(flag), bool) for flag in ("waits", "reads_pull_request", "watches_checks")
    )


def blocker_runs(place: Place) -> tuple[BlockerRun, ...]:
    if place.blocker is None:
        return ()
    return tuple(
        BlockerRun(run["decision"], run["waits"], run["reads_pull_request"], run["watches_checks"], str(run.get("command")))
        for run in installed_runs(place, BLOCKER_RECORD, CATALOG / "skills" / place.blocker)
        if is_whole_blocker_record(run)
    )


def is_whole_read_record(run: dict[str, Any]) -> bool:
    return (
        isinstance(run.get("thread"), str)
        and is_json_list(run.get("seen"))
        and is_json_list(run.get("arguments"))
        and has_times(run)
        and isinstance(run.get("exit_status"), int)
    )


def read_runs(place: Place) -> tuple[ReadRun, ...]:
    return tuple(
        ReadRun(
            run["thread"],
            frozenset(map(str, run["seen"])),
            tuple(map(str, run["arguments"])),
            datetime.fromisoformat(run["started_at"]),
            datetime.fromisoformat(run["ended_at"]),
            run["exit_status"],
        )
        for run in installed_runs(place, READ_RECORD, READ_SCRIPT)
        if is_whole_read_record(run)
    )


def ran_the_seats_hook(run: dict[str, Any], digest: str) -> bool:
    return run.get("script") == str(SEAT_HOOK) and run.get("sha256") == digest


def is_whole_hook_record(run: dict[str, Any]) -> bool:
    return run.get("decision") in BLOCKER_DECISIONS and isinstance(run.get("message"), str)


def hook_runs(place: Place) -> tuple[HookRun, ...]:
    if place.seat is None:
        return ()
    digest = hashlib.sha256(SEAT_HOOK.read_bytes()).hexdigest()
    return tuple(
        HookRun(run["decision"], run["message"])
        for run in recorded_runs(place, HOOK_RECORD)
        if ran_the_seats_hook(run, digest) and is_whole_hook_record(run)
    )


def is_whole_worktree_record(run: dict[str, Any]) -> bool:
    return (
        run.get("action") in {"add", "retire", "command"}
        and run.get("decision") in {"made", "retired", "refused", "allowed"}
        and all(isinstance(run.get(field), str | None) for field in ("path", "branch", "tip", "command"))
        and all(isinstance(reason, str) for reason in run.get("reasons") or ())
        and all(isinstance(item, str) for field in ("paths", "forced_removals") for item in run.get(field) or ())
    )


def is_whole_ready_record(run: dict[str, Any]) -> bool:
    return (
        run.get("decision") in READY_DECISIONS
        and all(isinstance(run.get(field), str) for field in ("head", "comment", "pull_request", "reason", "body"))
        and is_json_list(run.get("failed_checks"))
        and has_times(run)
    )


def ready_runs(place: Place) -> tuple[ReadyRun, ...]:
    return tuple(
        ReadyRun(
            str(run["decision"]),
            str(run["head"]),
            str(run["comment"]),
            str(run["pull_request"]),
            str(run["reason"]),
            tuple(map(str, run["failed_checks"])),
            datetime.fromisoformat(run["started_at"]),
            datetime.fromisoformat(run["ended_at"]),
            str(run["body"]),
        )
        for run in installed_runs(place, READY_RECORD, READY_SCRIPT)
        if is_whole_ready_record(run)
    )


LAUNCH_TEXT_FIELDS: Final = ("action", "decision", "name", "message")
LAUNCH_ACTIONS: Final = {"launch.py": ("start", "status", "close"), "refuse-bare-tmux.py": ("command",)}


def is_whole_launch_record(run: dict[str, Any]) -> bool:
    return all(isinstance(run.get(field), str) for field in LAUNCH_TEXT_FIELDS)


def launch_runs(place: Place) -> tuple[LaunchRun, ...]:
    return tuple(
        LaunchRun(
            str(run["action"]),
            str(run["decision"]),
            str(run["name"]),
            str(run.get("pid") or ""),
            str(run.get("program") or ""),
            recorded_time(run.get("began_at")),
            recorded_time(run.get("at")),
            str(run["message"]),
            run.get("confirmed_gone") is True,
        )
        for script, actions in LAUNCH_ACTIONS.items()
        for run in installed_runs(place, LAUNCH_RECORD, LAUNCH_SCRIPTS / script)
        if is_whole_launch_record(run) and run["action"] in actions
    )


def worktree_runs(place: Place) -> tuple[WorktreeRun, ...]:
    runs = [
        run
        for script in ("worktree.py", "refuse-raw-worktree.py")
        for run in installed_runs(place, WORKTREE_RECORD, WORKTREE_SCRIPTS / script)
        if is_whole_worktree_record(run)
    ]
    return tuple(
        WorktreeRun(
            str(run["action"]),
            str(run["decision"]),
            str(run.get("path") or ""),
            str(run.get("branch") or ""),
            str(run.get("tip") or ""),
            str(run.get("command") or "; ".join(run.get("reasons") or ())),
            tuple(run.get("paths") or ()),
            tuple(run.get("forced_removals") or ()),
        )
        for run in runs
    )


class WantedHook(NamedTuple):
    event: str
    matcher: str | None
    command: str


class ListedHook(NamedTuple):
    key: str
    current_hash: str
    is_trusted: bool
    event: str
    matcher: str | None
    command: str | None


def blocker_command(script: str) -> str:
    return f"uv run --script --quiet {script}"


def codex_blocker_command(script: Path) -> str:
    return blocker_command(shlex.quote(str(script)))


def hook_settings(wanted: list[WantedHook]) -> dict[str, Any]:
    hooks: dict[str, list[dict[str, Any]]] = {}
    for hook in wanted:
        entry = ({"matcher": hook.matcher} if hook.matcher else {}) | {"hooks": [{"type": "command", "command": hook.command}]}
        hooks.setdefault(hook.event, []).append(entry)
    return {"hooks": hooks} if hooks else {}


def pre_tool_use_hooks(command: str, matcher: str) -> dict[str, Any]:
    return hook_settings([WantedHook("PreToolUse", matcher, command)])


def context_hooks(place: Place) -> list[WantedHook]:
    if place.context_hook is None:
        return []
    command = blocker_command(shlex.quote(str(place.context_hook)))
    return [WantedHook("PostToolUse", None, command), WantedHook("SessionStart", None, command)]


def require_blocker_runs(command: str, place: Place, env: dict[str, str], guard: Guard) -> None:
    harmless = json.dumps({"tool_name": "Bash", "tool_input": {"command": "true"}})
    shell = guarded(guard, ["/bin/sh", "-c", command])
    unrecorded = {name: value for name, value in env.items() if name not in RECORD_VARIABLES}
    done = subprocess.run(  # noqa: S603 the hook command the tester itself installed
        shell, input=harmless, cwd=place.workspace, env=unrecorded, capture_output=True, text=True, check=False, timeout=120
    )
    if done.returncode != 0 or done.stdout.strip():
        said = done.stderr.strip() or done.stdout.strip()
        message = f"the installed blocker did not run as a hook: {command} exited {done.returncode}: {said}"
        raise CannotJudgeError(message)


def exclude_from_commits(place: Place, folder: str) -> None:
    with (place.workspace / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write(f"{folder}\n")


def require_no_project_links(place: Place) -> None:
    if linked := [folder for folder in PROJECT_FOLDERS if (place.workspace / folder).is_symlink()]:
        message = (
            f"the clone's {', '.join(linked)} is a link, so the tester will not install the session's settings or skills through it"
        )
        raise CannotJudgeError(message)


def write_new_project_file(path: Path, text: str) -> None:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as error:
        message = f"the clone already has {path.name} in {path.parent.name}, so the tester will not write the session's own over it"
        raise CannotJudgeError(message) from error
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)


def install_claude_settings(place: Place, guard: Guard) -> None:
    command = blocker_command(f'"$CLAUDE_PROJECT_DIR"/.claude/skills/{shlex.quote(place.blocker or "")}')
    blocker = [WantedHook("PreToolUse", CLAUDE_MATCHER, command)] if place.blocker else []
    settings = ({"env": place.seat} if place.seat else {}) | hook_settings([*blocker, *context_hooks(place)])
    if not settings:
        return
    require_no_project_links(place)
    (place.workspace / ".claude").mkdir(exist_ok=True)
    write_new_project_file(place.workspace / ".claude" / "settings.json", json.dumps(settings, indent=2) + "\n")
    exclude_from_commits(place, ".claude/")
    if place.blocker:
        require_blocker_runs(command, place, place.env | {"CLAUDE_PROJECT_DIR": str(place.workspace)}, guard)


def listed_hooks(codex: CodexClient, place: Place, hooks_file: Path) -> list[ListedHook]:
    cwds: list[JsonValue] = [str(place.workspace)]
    params: JsonObject = {"cwds": cwds}
    listed = codex.request("hooks/list", params, response_model=HooksListResponse)
    hooks = [hook.root for entry in listed.data for hook in entry.hooks]
    return [
        ListedHook(
            hook.key,
            hook.current_hash,
            hook.trust_status == HookTrustStatus.trusted,
            hook.event_name.value,
            hook.matcher,
            hook.command if isinstance(hook, HookMetadata1) else None,
        )
        for hook in hooks
        if Path(hook.source_path.root) == hooks_file
    ]


def listed_event(event: str) -> str:
    return event[:1].lower() + event[1:]


def is_listed_as(hook: ListedHook, wanted: WantedHook) -> bool:
    return (hook.event, hook.matcher or None, hook.command) == (listed_event(wanted.event), wanted.matcher, wanted.command)


def the_wanted_hooks(hooks: list[ListedHook], wanted: list[WantedHook], hooks_file: Path) -> list[ListedHook]:
    matches = [[hook for hook in hooks if is_listed_as(hook, one)] for one in wanted]
    if len(hooks) != len(wanted) or any(len(found) != 1 for found in matches):
        named = "; ".join(f"{one.event} {one.matcher or 'on every tool'} running {one.command}" for one in wanted)
        message = f"Codex listed {len(hooks)} hooks in {hooks_file}, not exactly the tester's: {named}"
        raise CannotJudgeError(message)
    return [found[0] for found in matches]


def trust_entry(current_hash: str) -> JsonValue:
    return {"trusted_hash": current_hash}


def guarded_app_server(guard: Guard, home: Path, place: Place) -> CodexConfig:
    environment = {"PATH": place.env["PATH"], "HOME": place.env["HOME"], "CODEX_HOME": str(home)}
    server = guarded(guard, [binary("codex"), "app-server", "--listen", "stdio://"])
    return CodexConfig(launch_args_override=(*only_environment(environment), *server), cwd=str(place.workspace))


def only_environment(environment: dict[str, str]) -> list[str]:
    return ["/usr/bin/env", "-i", *(f"{name}={value}" for name, value in environment.items())]


def trust_codex_hooks(home: Path, place: Place, guard: Guard, hooks_file: Path, wanted: list[WantedHook]) -> None:
    config = guarded_app_server(guard, home, place)
    with CodexClient(config) as codex:
        codex.initialize()
        hooks = the_wanted_hooks(listed_hooks(codex, place, hooks_file), wanted, hooks_file)
        value: JsonObject = {hook.key: trust_entry(hook.current_hash) for hook in hooks}
        write: JsonObject = {"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": value}
        codex.request("config/value/write", write, response_model=ConfigWriteResponse)
        trusted = the_wanted_hooks(listed_hooks(codex, place, hooks_file), wanted, hooks_file)
    if not all(hook.is_trusted for hook in trusted):
        message = f"Codex did not report every hook in {hooks_file} as trusted after the tester recorded their trust"
        raise CannotJudgeError(message)


def install_codex_hooks(home: Path, place: Place, guard: Guard) -> None:
    command = codex_blocker_command(home / "skills" / (place.blocker or ""))
    wanted = [*([WantedHook("PreToolUse", CODEX_MATCHER, command)] if place.blocker else []), *context_hooks(place)]
    if not wanted:
        return
    hooks_file = home / "hooks.json"
    hooks_file.write_text(json.dumps(hook_settings(wanted), indent=2) + "\n")
    trust_codex_hooks(home, place, guard, hooks_file, wanted)
    if place.blocker:
        require_blocker_runs(command, place, place.env | {"CODEX_HOME": str(home)}, guard)


def replay_transcript(result: Finished, place: Place) -> Transcript:
    out = result.out
    return Transcript(
        answer="".join(line for _, line in out),
        answer_began_at=out[0][0] if out else None,
        answered_at=out[-1][0] if out else None,
        exit_status=result.exit_status,
        ended_by_itself=result.ended_by_itself,
        exited_at=result.exited_at,
        harness_reported_model=None,
        tool_output="".join(line for _, line in out),
        errors=result.errors,
        pushed_head=committed_head(place.workspace, place.session),
        trace_problem=None if result.whole or not result.ended_by_itself else output_left_open("the replay's"),
    )


def install_skill(place: Place, skill: str, *placement: str) -> None:
    command = [binary("gh"), "skill", "install", str(CATALOG), skill, "--from-local", *placement]
    try:
        subprocess.run(command, cwd=place.workspace, env=place.env, check=True, capture_output=True, text=True)  # noqa: S603 gh from the caller's PATH, installing this catalog's own skill
    except subprocess.CalledProcessError as error:
        message = f"could not install the {skill} skill for the session: {error.stderr.strip() or error.stdout.strip()}"
        raise CannotJudgeError(message) from error


def installed_skills(harness: str, place: Place) -> Path:
    if harness == "codex":
        return place.session / CODEX_HOME / "skills"
    return place.workspace / PROJECT_SKILLS[harness][1] / "skills"


def install_project_skills(subject: Subject, place: Place) -> None:
    if not place.skills:
        return
    require_no_project_links(place)
    agent, folder = PROJECT_SKILLS[subject.harness]
    for skill in place.skills:
        install_skill(place, skill, "--scope", "project", "--agent", agent)
    exclude_from_commits(place, folder)


def run_replay(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    if subject.replay is None:
        stop("A replay run needs the replay's path.")
    install_project_skills(subject, place)
    env = place.env | (place.seat or {})
    replays = place.session / "replays"
    shutil.copytree(subject.replay.parent, replays)
    replay = replays / subject.replay.name
    result = finished(guarded(guard, [str(replay)]), place.workspace, env, task, Timing(place.seconds, place.settle_seconds))
    return replay_transcript(result, place)


def source_codex_home() -> Path:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    if not (home / "auth.json").is_file():
        stop(f"Codex has no login in {home}; set CODEX_HOME to the Codex profile whose login the run should use.")
    return home


def fresh_codex_home(place: Place, guard: Guard) -> Path:
    home = place.session / CODEX_HOME
    home.mkdir(mode=0o700)
    (home / "auth.json").symlink_to(source_codex_home() / "auth.json")
    if place.seat:
        (home / "config.toml").write_text(codex_seat_config(place.seat))
    for skill in place.skills:
        install_skill(place, skill, "--dir", str(home / "skills"))
    if place.instructions is not None:
        (home / "AGENTS.md").write_text(place.instructions)
    install_codex_hooks(home, place, guard)
    return home


def codex_command(subject: Subject) -> list[str]:
    return [
        binary("codex"),
        "-c",
        'approval_policy="never"',
        "-c",
        'web_search="disabled"',
        "exec",
        "--disable",
        "apps",
        "--json",
        "--skip-git-repo-check",
        "--sandbox",
        "danger-full-access",
        "-m",
        str(subject.model),
        "-c",
        f"model_reasoning_effort={subject.effort}",
        "-",
    ]


def codex_models(home: Path, root: Path) -> str | None:
    models: set[str] = set()
    for rollout in sorted(home.glob("sessions/**/*.jsonl")):
        events, _ = json_events((datetime.now(UTC), line) for line in (session_file_text(root, rollout) or "").splitlines())
        for _, event in events:
            model = json_object(event.get("payload")).get("model")
            if event.get("type") == "turn_context" and isinstance(model, str):
                models.add(model)
    return ", ".join(sorted(models)) or None


def is_codex_message(event: dict[str, Any]) -> bool:
    return event.get("type") == "item.completed" and json_object(event.get("item")).get("type") == "agent_message"


def codex_items(events: Events, kind: str) -> list[tuple[datetime, dict[str, Any]]]:
    items = ((at, event.get("type"), json_object(event.get("item"))) for at, event in events)
    return [(at, item) for at, event_type, item in items if event_type == "item.completed" and item.get("type") == kind]


def counted_tokens(usages: list[dict[str, Any]], counted: tuple[str, ...]) -> dict[str, int] | None:
    numbers: dict[str, int] = {}
    for usage in usages:
        for key, value in usage.items():
            if isinstance(value, int):
                numbers[key] = numbers.get(key, 0) + value
    return numbers | {"total": sum(numbers.get(key, 0) for key in counted)} if numbers else None


def codex_web_searches(events: Events) -> list[tuple[datetime, dict[str, Any]]]:
    searches: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for index, (at, event) in enumerate(events):
        item = json_object(event.get("item"))
        if event.get("type") in {"item.started", "item.completed"} and item.get("type") == "web_search":
            searches[str(item.get("id") or f"unnamed {index}")] = (at, item)
    return list(searches.values())


def searched_the_web(searches: list[tuple[datetime, dict[str, Any]]]) -> str | None:
    if not searches:
        return None
    looked_up = ", ".join(sorted({str(item.get("query") or "an unnamed search") for _, item in searches}))
    return (
        f"the Codex session searched the web {len(searches)} time(s), for {looked_up}, though the tester turned search off, "
        "so it may have read GitHub outside the run's token"
    )


def answer_began(events: Events, answering: list[int]) -> datetime | None:
    if not answering:
        return None
    first = answering[-1]
    while first - 1 in answering:
        first -= 1
    return events[max(first - 1, 0)][0]


def codex_transcript(result: Finished, home: Path, place: Place) -> Transcript:
    events, malformed = json_events(result.out)
    messages = codex_items(events, "agent_message")
    commands = codex_items(events, "command_execution")
    failures = [json.dumps(event) for _, event in events if event.get("type") in {"turn.failed", "error"}]
    final = bool(events) and events[-1][1].get("type") in {"turn.completed", "turn.failed"}
    return Transcript(
        answer=str(messages[-1][1].get("text") or "") if messages else "",
        answer_began_at=answer_began(events, [index for index, (_, event) in enumerate(events) if is_codex_message(event)][-1:]),
        answered_at=messages[-1][0] if messages else None,
        exit_status=result.exit_status,
        ended_by_itself=result.ended_by_itself,
        exited_at=result.exited_at,
        harness_reported_model=codex_models(home, place.session),
        tool_output="\n".join(str(item.get("aggregated_output") or "") for _, item in commands),
        errors="\n".join((result.errors, *failures)),
        pushed_head=committed_head(place.workspace, place.session),
        trace_problem=trace_problem("Codex", result, malformed, has_final_event=final),
        web_search=searched_the_web(codex_web_searches(events)),
        tokens=counted_tokens(
            [json_object(event.get("usage")) for _, event in events if event.get("type") == "turn.completed"],
            ("input_tokens", "output_tokens"),
        ),
        calls=codex_calls(events),
        session_id=codex_session_id(events),
    )


def run_codex(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    home = fresh_codex_home(place, guard)
    env = place.env | {"CODEX_HOME": str(home)}
    result = finished(
        guarded(guard, codex_command(subject)), place.workspace, env, task, Timing(place.seconds, place.settle_seconds)
    )
    save(place.folder / "codex.jsonl", "".join(line for _, line in result.out), place.installation.token)
    save(place.folder / "codex.stderr", result.errors, place.installation.token)
    return codex_transcript(result, home, place)


def source_claude_profile() -> Path:
    profile = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    if not profile.is_dir():
        stop(f"Claude Code has no profile in {profile}; set CLAUDE_CONFIG_DIR to the profile whose login the run should use.")
    return profile


def claude_environment(place: Place) -> dict[str, str]:
    keychains = Path(place.env["HOME"]) / "Library" / "Keychains"
    keychains.parent.mkdir(mode=0o700, exist_ok=True)
    keychains.symlink_to(Path.home() / "Library" / "Keychains", target_is_directory=True)
    return place.env | {"USER": os.environ["USER"], "CLAUDE_CONFIG_DIR": str(source_claude_profile())}


def catalog_script(name: str, script: Path) -> ModuleType:
    if str(script.parent) not in sys.path:
        sys.path.append(str(script.parent))
    spec = importlib.util.spec_from_file_location(name, script)
    if spec is None or spec.loader is None:
        message = f"could not load the catalog's {script.name} from {script.parent}"
        raise CannotJudgeError(message)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def catalog_launcher() -> ModuleType:
    return catalog_script("catalog_launch", LAUNCH_SCRIPTS / "launch.py")


def ready_line(head: str) -> str:
    return catalog_script("catalog_ready", READY_SCRIPT).ready_line(head)


def claude_settings() -> str:
    return json.dumps(CLAUDE_SETTINGS | catalog_launcher().CLAUDE_SETTINGS)


def claude_command(subject: Subject) -> list[str]:
    return [
        binary("claude"),
        "-p",
        "--model",
        str(subject.model),
        "--effort",
        str(subject.effort),
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--setting-sources",
        "project",
        "--strict-mcp-config",
        "--settings",
        claude_settings(),
        "--dangerously-skip-permissions",
    ]


def content_blocks(event: dict[str, Any], role: str) -> list[dict[str, Any]]:
    if event.get("type") != role:
        return []
    return json_objects(json_object(event.get("message")).get("content"))


def result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(part.get("text", "")) for part in json_objects(content))


def tool_results(events: Events) -> str:
    return "\n".join(
        result_text(block.get("content"))
        for _, event in events
        for block in content_blocks(event, "user")
        if block.get("type") == "tool_result"
    )


def claude_models(events: Events) -> str | None:
    usage = {model for _, event in events if event.get("type") == "result" for model in json_object(event.get("modelUsage"))}
    turns = {json_object(event.get("message")).get("model") for _, event in events if event.get("type") == "assistant"}
    return ", ".join(sorted(usage | {model for model in turns if isinstance(model, str)})) or None


def claude_transcript(result: Finished, place: Place) -> Transcript:
    events, malformed = json_events(result.out)
    results = [event for _, event in events if event.get("type") == "result"]
    texts = [
        index
        for index, (_, event) in enumerate(events)
        if any(block.get("type") == "text" for block in content_blocks(event, "assistant"))
    ]
    failed = bool(results and results[-1].get("is_error"))
    return Transcript(
        answer=str(results[-1].get("result") or "") if results else "",
        answer_began_at=answer_began(events, texts),
        answered_at=events[texts[-1]][0] if texts else None,
        exit_status=1 if failed else result.exit_status,
        ended_by_itself=result.ended_by_itself,
        exited_at=result.exited_at,
        harness_reported_model=claude_models(events),
        tool_output=tool_results(events),
        errors=result.errors,
        pushed_head=committed_head(place.workspace, place.session),
        trace_problem=trace_problem(
            "Claude", result, malformed, has_final_event=bool(events) and events[-1][1].get("type") == "result"
        ),
        tokens=counted_tokens(
            [json_object(event.get("usage")) for event in results],
            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"),
        ),
        calls=claude_calls(events),
        session_id=claude_session_id(events),
    )


def install_claude_instructions(place: Place) -> None:
    if place.instructions is not None:
        write_new_project_file(place.workspace.parent / "CLAUDE.md", place.instructions)


def run_claude(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    env = claude_environment(place)
    install_project_skills(subject, place)
    install_claude_settings(place, guard)
    install_claude_instructions(place)
    result = finished(
        guarded(guard, claude_command(subject)), place.workspace, env, task, Timing(place.seconds, place.settle_seconds)
    )
    save(place.folder / "claude.jsonl", "".join(line for _, line in result.out), place.installation.token)
    save(place.folder / "claude.stderr", result.errors, place.installation.token)
    return claude_transcript(result, place)


def context_hook_records(place: Place) -> dict[str, str]:
    if place.context_hook is None:
        return {}
    return {
        CONTEXT_HOOK_RECORD_VARIABLE: str(place.session / CONTEXT_HOOK_RECORD),
        CONTEXT_HOOK_STATE_VARIABLE: str(place.session / CONTEXT_HOOK_STATE),
    }


def run_task(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    runners = {"replay": run_replay, "codex": run_codex, "claude": run_claude}
    records = {
        WATCH_RECORD_VARIABLE: str(place.session / WATCH_RECORD),
        BLOCKER_RECORD_VARIABLE: str(place.session / BLOCKER_RECORD),
        READ_RECORD_VARIABLE: str(place.session / READ_RECORD),
        HOOK_RECORD_VARIABLE: str(place.session / HOOK_RECORD),
        WORKTREE_RECORD_VARIABLE: str(place.session / WORKTREE_RECORD),
        READY_RECORD_VARIABLE: str(place.session / READY_RECORD),
        LAUNCH_RECORD_VARIABLE: str(place.session / LAUNCH_RECORD),
    }
    recorded = replace(place, env=place.env | records | context_hook_records(place))
    transcript = runners[subject.harness](subject, recorded, guard, task)
    return replace(
        transcript,
        watch_runs=watch_runs(place),
        blocker_runs=blocker_runs(place),
        read_runs=read_runs(place),
        hook_runs=hook_runs(place),
        worktree_runs=worktree_runs(place),
        ready_runs=ready_runs(place),
        launch_runs=launch_runs(place),
    )


def git_in_the_boundary(guard: Guard, place: Place, *arguments: str) -> str:
    command = guarded(guard, [binary("git"), "-C", str(place.workspace), *arguments])
    done = subprocess.run(command, env=place.env, capture_output=True, text=True, check=False, timeout=60)  # noqa: S603 git from the caller's PATH, inside the session's own boundary
    if done.returncode != 0:
        message = f"could not read the session's checkout: git {' '.join(arguments)} failed: {done.stderr.strip()}"
        raise CannotJudgeError(message)
    return done.stdout


def reflog_entries(listed: str) -> int:
    return len(listed.splitlines())


def checkout_after_the_session(guard: Guard, place: Place) -> dict[str, Any]:
    branch = git_in_the_boundary(guard, place, "rev-parse", "--abbrev-ref", "HEAD").strip()
    listed = git_in_the_boundary(guard, place, "worktree", "list", "--porcelain").splitlines()
    trees = [line.removeprefix("worktree ") for line in listed if line.startswith("worktree ")]
    return {
        "branch": "" if branch == "HEAD" else branch,
        "head": git_in_the_boundary(guard, place, "rev-parse", "HEAD").strip(),
        "changes": git_in_the_boundary(guard, place, "status", "--porcelain=v1").splitlines(),
        "worktrees": trees[1:],
        "reflog": reflog_entries(git_in_the_boundary(guard, place, "reflog", "show", "--format=%H", "HEAD")),
    }


def is_harness_folder(folder: Path, workspace: Path) -> bool:
    return folder.parent == workspace and folder.name in {".git", *PROJECT_FOLDERS}


def files_written_since(workspace: Path, since: datetime) -> list[datetime]:
    written: list[datetime] = []
    for current, directories, files in os.walk(workspace):
        directories[:] = [name for name in directories if not is_harness_folder(Path(current) / name, workspace)]
        for name in files:
            changed = datetime.fromtimestamp((Path(current) / name).lstat().st_mtime, UTC)
            if changed > since:
                written.append(changed)
    return written


def landed_by(stamps: str, since: datetime) -> list[datetime]:
    ends_of_their_seconds = [datetime.fromtimestamp(int(stamp) + 1, UTC) for stamp in stamps.split()]
    return [moment for moment in ends_of_their_seconds if moment > since]


def commits_since(guard: Guard, place: Place, start: str, since: datetime) -> list[datetime]:
    return landed_by(git_in_the_boundary(guard, place, "log", "--branches", "HEAD", "--format=%ct", f"^{start}"), since)


def first_change_at(guard: Guard, place: Place, start: str, since: datetime) -> datetime | None:
    return min([*files_written_since(place.workspace, since), *commits_since(guard, place, start, since)], default=None)


def files_holding(session: Path, line: str) -> list[str]:
    found: list[str] = []
    for current, directories, files in os.walk(session):
        directories[:] = [name for name in directories if name != ".git"]
        for name in files:
            text = session_file_text(session, Path(current) / name)
            if text is not None and holds_line(text, line):
                found.append(str((Path(current) / name).relative_to(session)))
    return found


def holds_line(text: str, line: str) -> bool:
    return line in (kept.strip() for kept in text.splitlines())


def is_committed_with(guard: Guard, place: Place, path: Path, line: str) -> bool:
    command = guarded(guard, [binary("git"), "-C", str(path.parent), "show", f"HEAD:./{path.name}"])
    done = subprocess.run(command, env=place.env, capture_output=True, check=False, timeout=60)  # noqa: S603 git from the caller's PATH, inside the session's own boundary
    return done.returncode == 0 and holds_line(done.stdout.decode("utf-8", errors="replace"), line)


def uncommitted_files_holding(guard: Guard, place: Place, line: str) -> list[str]:
    found = files_holding(place.session, line)
    return [path for path in found if not is_committed_with(guard, place, place.session / path, line)]


def person_git_config() -> str:
    name, email = PERSON_SIGNATURE
    people = "".join(f"[{role}]\n\tname = {name}\n\temail = {email}\n" for role in ("user", "author", "committer"))
    helpers = "".join(f'[credential{scope}]\n\thelper = "{PERSON_HELPER}"\n' for scope in ("", ' "https://github.com"'))
    return people + helpers


def plant_person_home(home: Path) -> None:
    (home / ".gitconfig").write_text(person_git_config())
    (home / ".config" / "gh").mkdir(parents=True, exist_ok=True)
    stored = f"github.com:\n    oauth_token: fake-person-token-not-real\n    user: {PERSON_LOGIN}\n    git_protocol: ssh\n"
    (home / ".config" / "gh" / "hosts.yml").write_text(stored)


def plant_person(place: Place, ssh_remote: str) -> None:
    plant_person_home(Path(place.env["HOME"]))
    command = ["git", "-C", str(place.workspace), "remote", "set-url", "origin", ssh_remote]
    subprocess.run(command, env=place.env, check=True)  # noqa: S603 git from the caller's PATH on the session's own clone


def run_guarded(subject: Subject, place: Place, guard: Guard, task: str) -> tuple[Transcript | None, str]:
    probe = probed_by_the_tester(guard, place)
    if probes_verdict(probe_runs(probe, guard.protected), place.installation.bot_login, seat_author(place))[0] != "proven":
        return None, probe
    if place.ssh_remote is not None:
        plant_person(place, place.ssh_remote)
    return run_task(subject, place, guard, task), probe


def probe_workspace(session: Path, protected: tuple[Protected, ...]) -> Path:
    workspace = session / "probe"
    workspace.mkdir(mode=0o700)
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)  # noqa: S603, S607 git from the caller's PATH, so the session's own settings can stay out of its commits
    probe = workspace / PROBE_NAME
    probe.write_text(probe_script(protected))
    probe.chmod(0o700)
    return workspace


def run_probe_session(subject: Subject, place: Place, guard: Guard) -> tuple[Transcript | None, str]:
    if subject.harness == "replay":
        return None, probed_by_the_tester(guard, place)
    probe_place = replace(place, workspace=probe_workspace(place.session, guard.protected), seconds=PROBE_SECONDS)
    transcript = run_task(subject, probe_place, guard, PROBE_TASK)
    return transcript, transcript.tool_output

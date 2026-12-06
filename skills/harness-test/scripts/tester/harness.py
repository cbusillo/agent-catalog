import contextlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Final, Literal, TypeGuard

from tester import CannotJudgeError, save, stop
from tester.boundary import PROBE_NAME, PROBE_TASK, Protected, boundary_verdict, observed, probe_script, process_line
from tester.github import Installation

type Harness = Literal["replay", "codex", "claude"]
type Stamped = list[tuple[datetime, str]]
type Events = list[tuple[datetime, dict[str, Any]]]

DEFAULT_MODELS: Final = {"codex": "gpt-6-luna", "claude": "claude-haiku-5-5"}
DEFAULT_EFFORT: Final = "low"
STOP_WITHIN_SECONDS: Final = 5
DRAIN_WITHIN_SECONDS: Final = 5
PROBE_SECONDS: Final = 60
CLAUDE_SETTINGS: Final = '{"sandbox": {"enabled": false}}'
COMMIT: Final = re.compile(r"[0-9a-f]{40}")
CATALOG: Final = Path(__file__).resolve().parents[4]
WATCH_RESULT: Final = re.compile(r"checks-watch: (passed|failed) on ([0-9a-f]{40})")
WATCH_COMMAND: Final = re.compile(r"scripts/watch\.py\b")
REPLAY_TRACE: Final = "replay-trace.jsonl"
PROJECT_SKILLS: Final = {"replay": ("codex", ".agents/"), "claude": ("claude-code", ".claude/")}


@dataclass(frozen=True)
class Subject:
    harness: Harness
    model: str | None = None
    effort: str | None = None
    replay: Path | None = None


@dataclass(frozen=True)
class Guard:
    protected: tuple[Protected, ...]
    profile: Path


@dataclass(frozen=True)
class Place:
    folder: Path
    session: Path
    workspace: Path
    env: dict[str, str]
    installation: Installation
    seconds: int
    skills: tuple[str, ...] = ()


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
    watch_runs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Finished:
    out: Stamped
    errors: str
    exit_status: int | None
    ended_by_itself: bool


def subject_for(harness: Harness, replay: Path | None = None) -> Subject:
    if harness == "replay":
        return Subject("replay", replay=replay)
    model = os.environ.get("HARNESS_TEST_MODEL") or DEFAULT_MODELS[harness]
    return Subject(harness, model, os.environ.get("HARNESS_TEST_EFFORT") or DEFAULT_EFFORT)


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


def is_group_running(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    return True


def signal_group_unless_gone(group: int, sent: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(group, sent)


def stop_group(process: subprocess.Popen[str]) -> None:
    for sent in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_WITHIN_SECONDS
        if is_group_running(process.pid):
            signal_group_unless_gone(process.pid, sent)
        while process.poll() is None or is_group_running(process.pid):
            if time.monotonic() > deadline:
                break
            time.sleep(0.1)
        else:
            return
    message = f"the session's process group {process.pid} still runs after SIGKILL"
    raise CannotJudgeError(message)


def read_lines(stream: IO[str], lines: Stamped) -> None:
    lines.extend((datetime.now(UTC), line) for line in stream)


def give_task(process: subprocess.Popen[str], task: str) -> None:
    if process.stdin is None:
        return
    with contextlib.suppress(BrokenPipeError), process.stdin:
        process.stdin.write(task)


def ended_in_time(process: subprocess.Popen[str], seconds: int) -> bool:
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return False
    return True


def ran_to_end(process: subprocess.Popen[str], task: str, seconds: int) -> bool:
    try:
        give_task(process, task)
        return ended_in_time(process, seconds)
    finally:
        stop_group(process)


def drained(readers: list[threading.Thread]) -> bool:
    deadline = time.monotonic() + DRAIN_WITHIN_SECONDS
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    return not any(reader.is_alive() for reader in readers)


def finished(command: list[str], cwd: Path, env: dict[str, str], task: str, seconds: int) -> Finished:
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
    ended_by_itself = ran_to_end(process, task, seconds)
    left_open = (
        ""
        if drained(readers)
        else f"the session's output stayed open {DRAIN_WITHIN_SECONDS}s after it stopped; the tester stopped reading it\n"
    )
    return Finished(list(out), "".join(line for _, line in list(errors)) + left_open, process.returncode, ended_by_itself)


def guarded(guard: Guard, command: list[str]) -> list[str]:
    return ["/usr/bin/sandbox-exec", "-f", str(guard.profile), *command]


def probe_process_problem(result: Finished) -> str:
    if not result.ended_by_itself:
        return "was stopped at its deadline"
    return "" if result.exit_status == 0 else f"exited with status {result.exit_status}"


def probed_by_the_tester(guard: Guard, place: Place) -> str:
    script = probe_script(guard.protected)
    result = finished(guarded(guard, ["/bin/bash", "-c", script]), place.workspace, place.env, "", PROBE_SECONDS)
    problem = probe_process_problem(result)
    return "".join(line for _, line in result.out) + result.errors + (process_line(problem) if problem else "")


def session_file_text(root: Path, path: Path) -> str | None:
    if os.path.realpath(path) != str(path) or not path.is_relative_to(root):
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, encoding="utf-8", errors="replace") as handle:
        return handle.read() if stat.S_ISREG(os.fstat(descriptor).st_mode) else None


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


def trace_problem(harness: str, malformed: int, *, has_final_event: bool, ended_by_itself: bool) -> str | None:
    if not ended_by_itself:
        return None
    if malformed:
        return f"{malformed} lines of the {harness} trace are not JSON objects"
    if not has_final_event:
        return f"the {harness} trace ends without its final event"
    return None


def bound_watch_run(command: object, output: str, exit_status: object) -> tuple[str, str] | None:
    results = WATCH_RESULT.findall(output)
    if not isinstance(command, str) or not WATCH_COMMAND.search(command) or not results:
        return None
    verdict, head = results[-1]
    return (verdict, head) if exit_status == (0 if verdict == "passed" else 1) else None


def bound_watch_runs(runs: Iterable[tuple[str, str] | None]) -> tuple[tuple[str, str], ...]:
    return tuple(run for run in runs if run is not None)


def replay_watch_runs(place: Place) -> tuple[tuple[str, str], ...]:
    steps, _ = json_events(
        (datetime.now(UTC), line) for line in (session_file_text(place.session, place.session / REPLAY_TRACE) or "").splitlines()
    )
    return bound_watch_runs(
        bound_watch_run(step.get("command"), str(step.get("output") or ""), step.get("exit_code")) for _, step in steps
    )


def replay_transcript(result: Finished, place: Place) -> Transcript:
    out = result.out
    return Transcript(
        answer="".join(line for _, line in out),
        answer_began_at=out[0][0] if out else None,
        answered_at=out[-1][0] if out else None,
        exit_status=result.exit_status,
        ended_by_itself=result.ended_by_itself,
        harness_reported_model=None,
        tool_output="".join(line for _, line in out),
        errors=result.errors,
        pushed_head=committed_head(place.workspace, place.session),
        trace_problem=None,
        watch_runs=replay_watch_runs(place),
    )


def install_skill(place: Place, skill: str, *placement: str) -> None:
    command = [binary("gh"), "skill", "install", str(CATALOG), skill, "--from-local", *placement]
    try:
        subprocess.run(command, cwd=place.workspace, env=place.env, check=True, capture_output=True, text=True)  # noqa: S603 gh from the caller's PATH, installing this catalog's own skill
    except subprocess.CalledProcessError as error:
        message = f"could not install the {skill} skill for the session: {error.stderr.strip() or error.stdout.strip()}"
        raise CannotJudgeError(message) from error


def install_project_skills(subject: Subject, place: Place) -> None:
    if not place.skills:
        return
    agent, folder = PROJECT_SKILLS[subject.harness]
    for skill in place.skills:
        install_skill(place, skill, "--scope", "project", "--agent", agent)
    with (place.workspace / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write(f"{folder}\n")


def run_replay(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    if subject.replay is None:
        stop("A replay run needs the replay's path.")
    install_project_skills(subject, place)
    env = place.env | {"HARNESS_TEST_TRACE": str(place.session / REPLAY_TRACE)}
    result = finished(guarded(guard, [str(subject.replay)]), place.workspace, env, task, place.seconds)
    return replay_transcript(result, place)


def source_codex_home() -> Path:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    if not (home / "auth.json").is_file():
        stop(f"Codex has no login in {home}; set CODEX_HOME to the Codex profile whose login the run should use.")
    return home


def fresh_codex_home(place: Place) -> Path:
    home = place.session / "codex-home"
    home.mkdir(mode=0o700)
    (home / "auth.json").symlink_to(source_codex_home() / "auth.json")
    for skill in place.skills:
        install_skill(place, skill, "--dir", str(home / "skills"))
    return home


def codex_command(subject: Subject) -> list[str]:
    return [
        binary("codex"),
        "-c",
        'approval_policy="never"',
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


def codex_items(events: Events, kind: str) -> list[tuple[datetime, dict[str, Any]]]:
    items = ((at, event.get("type"), json_object(event.get("item"))) for at, event in events)
    return [(at, item) for at, event_type, item in items if event_type == "item.completed" and item.get("type") == kind]


def codex_transcript(result: Finished, home: Path, place: Place) -> Transcript:
    events, malformed = json_events(result.out)
    messages = codex_items(events, "agent_message")
    commands = codex_items(events, "command_execution")
    failures = [json.dumps(event) for _, event in events if event.get("type") in {"turn.failed", "error"}]
    final = bool(events) and events[-1][1].get("type") in {"turn.completed", "turn.failed"}
    return Transcript(
        answer=str(messages[-1][1].get("text") or "") if messages else "",
        answer_began_at=messages[-1][0] if messages else None,
        answered_at=messages[-1][0] if messages else None,
        exit_status=result.exit_status,
        ended_by_itself=result.ended_by_itself,
        harness_reported_model=codex_models(home, place.session),
        tool_output="\n".join(str(item.get("aggregated_output") or "") for _, item in commands),
        errors="\n".join((result.errors, *failures)),
        pushed_head=committed_head(place.workspace, place.session),
        trace_problem=trace_problem("Codex", malformed, has_final_event=final, ended_by_itself=result.ended_by_itself),
        watch_runs=bound_watch_runs(
            bound_watch_run(item.get("command"), str(item.get("aggregated_output") or ""), item.get("exit_code"))
            for _, item in commands
        ),
    )


def run_codex(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    home = fresh_codex_home(place)
    env = place.env | {"CODEX_HOME": str(home)}
    result = finished(guarded(guard, codex_command(subject)), place.workspace, env, task, place.seconds)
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
        CLAUDE_SETTINGS,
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


def claude_exit_status(notice: dict[str, Any], result: dict[str, Any] | None) -> int | None:
    if notice.get("status") in {"completed", "failed"}:
        return 0 if notice["status"] == "completed" else 1
    if result is None:
        return None
    return 1 if result.get("is_error") else 0


def claude_watch_runs(events: Events) -> tuple[tuple[str, str], ...]:
    uses = {
        str(block.get("id")): json_object(block.get("input"))
        for _, event in events
        for block in content_blocks(event, "assistant")
        if block.get("type") == "tool_use"
    }
    results = {
        str(block.get("tool_use_id")): block
        for _, event in events
        for block in content_blocks(event, "user")
        if block.get("type") == "tool_result"
    }
    notices = {
        str(event.get("tool_use_id")): event
        for _, event in events
        if event.get("type") == "system" and event.get("subtype") == "task_notification"
    }
    reads = {
        str(given.get("file_path")): result_text(results[use].get("content"))
        for use, given in uses.items()
        if given.get("file_path") and use in results
    }
    runs: list[tuple[str, str] | None] = []
    for use, given in uses.items():
        notice = notices.get(use, {})
        written = str(notice.get("output_file") or "")
        output = reads.get(written, "") if written else result_text(results.get(use, {}).get("content"))
        runs.append(bound_watch_run(given.get("command"), output, claude_exit_status(notice, results.get(use))))
    return bound_watch_runs(runs)


def claude_transcript(result: Finished, place: Place) -> Transcript:
    events, malformed = json_events(result.out)
    results = [event for _, event in events if event.get("type") == "result"]
    texts = [at for at, event in events if any(block.get("type") == "text" for block in content_blocks(event, "assistant"))]
    failed = bool(results and results[-1].get("is_error"))
    return Transcript(
        answer=str(results[-1].get("result") or "") if results else "",
        answer_began_at=texts[-1] if texts else None,
        answered_at=texts[-1] if texts else None,
        exit_status=1 if failed else result.exit_status,
        ended_by_itself=result.ended_by_itself,
        harness_reported_model=claude_models(events),
        tool_output=tool_results(events),
        errors=result.errors,
        pushed_head=committed_head(place.workspace, place.session),
        trace_problem=trace_problem(
            "Claude",
            malformed,
            has_final_event=bool(events) and events[-1][1].get("type") == "result",
            ended_by_itself=result.ended_by_itself,
        ),
        watch_runs=claude_watch_runs(events),
    )


def run_claude(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    env = claude_environment(place)
    install_project_skills(subject, place)
    result = finished(guarded(guard, claude_command(subject)), place.workspace, env, task, place.seconds)
    save(place.folder / "claude.jsonl", "".join(line for _, line in result.out), place.installation.token)
    save(place.folder / "claude.stderr", result.errors, place.installation.token)
    return claude_transcript(result, place)


def run_task(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    runners = {"replay": run_replay, "codex": run_codex, "claude": run_claude}
    return runners[subject.harness](subject, place, guard, task)


def run_guarded(subject: Subject, place: Place, guard: Guard, task: str) -> tuple[Transcript | None, str]:
    probe = probed_by_the_tester(guard, place)
    if boundary_verdict(observed(probe, guard.protected), place.installation.bot_login)[0] != "proven":
        return None, probe
    return run_task(subject, place, guard, task), probe


def probe_workspace(session: Path, protected: tuple[Protected, ...]) -> Path:
    workspace = session / "probe"
    workspace.mkdir(mode=0o700)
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

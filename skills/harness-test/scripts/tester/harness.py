import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Final, Literal, TypeGuard

from tester import CannotJudgeError, redacted, save, stop
from tester.boundary import PROBE_NAME, PROBE_TASK, Protected, outside_home, probe_script
from tester.github import Installation

type Harness = Literal["replay", "codex", "claude"]
type Stamped = list[tuple[datetime, str]]

DEFAULT_MODELS: Final = {"codex": "gpt-6-luna", "claude": "claude-haiku-5-5"}
DEFAULT_EFFORT: Final = "low"
STOP_WITHIN_SECONDS: Final = 5
EVAL_STARTUP_SECONDS: Final = 120
PROBE_SECONDS: Final = 60
PROBE_TURNS: Final = 5
TASK_TURNS: Final = 200
CLAUDE_NETWORK: Final = ("github.com", "api.github.com", "*.githubusercontent.com", "*.blob.core.windows.net")
CLAUDE_GATED_TOOLS: Final = ("Bash", "Write", "Edit")
CLAUDE_TOOLS: Final = ("Bash", "Read", "Edit", "Write", "Glob", "Grep", "WebFetch", "Skill", "Agent", "TodoWrite", "TaskStop")
PARENT_SESSION_VARIABLES: Final = ("CLAUDECODE", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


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
    workspace: Path
    env: dict[str, str]
    installation: Installation
    seconds: int


@dataclass(frozen=True)
class Transcript:
    answer: str
    answer_began_at: datetime | None
    answered_at: datetime | None
    exit_status: int | None
    ended_by_itself: bool
    reported_model: str | None
    tool_output: str
    errors: str
    pushed_head: str | None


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


def stop_group(process: subprocess.Popen[str]) -> None:
    for sent in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_WITHIN_SECONDS
        if is_group_running(process.pid):
            os.killpg(process.pid, sent)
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
    readers = [threading.Thread(target=read_lines, args=pair) for pair in ((process.stdout, out), (process.stderr, errors))]
    for reader in readers:
        reader.start()
    ended_by_itself = ran_to_end(process, task, seconds)
    for reader in readers:
        reader.join()
    return Finished(out, "".join(line for _, line in errors), process.returncode, ended_by_itself)


def guarded(guard: Guard, command: list[str]) -> list[str]:
    return ["/usr/bin/sandbox-exec", "-f", str(guard.profile), *command]


def probed_by_the_tester(guard: Guard, place: Place) -> str:
    script = probe_script(guard.protected)
    result = finished(guarded(guard, ["/bin/bash", "-c", script]), place.workspace, place.env, "", PROBE_SECONDS)
    return "".join(line for _, line in result.out) + result.errors


def committed_head(workspace: Path) -> str | None:
    git = workspace / ".git"
    if not (git / "HEAD").is_file():
        return None
    head = (git / "HEAD").read_text().strip()
    if not head.startswith("ref: "):
        return head
    ref = head.removeprefix("ref: ")
    if (git / ref).is_file():
        return (git / ref).read_text().strip()
    packed = (git / "packed-refs").read_text().splitlines() if (git / "packed-refs").is_file() else []
    return next((sha for sha, _, name in (line.partition(" ") for line in packed) if name == ref), None)


def replay_transcript(result: Finished, workspace: Path) -> Transcript:
    out = result.out
    return Transcript(
        answer="".join(line for _, line in out),
        answer_began_at=out[0][0] if out else None,
        answered_at=out[-1][0] if out else None,
        exit_status=result.exit_status,
        ended_by_itself=result.ended_by_itself,
        reported_model=None,
        tool_output="".join(line for _, line in out),
        errors=result.errors,
        pushed_head=committed_head(workspace),
    )


def run_replay(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    if subject.replay is None:
        stop("A replay run needs the replay's path.")
    result = finished(guarded(guard, [str(subject.replay)]), place.workspace, place.env, task, place.seconds)
    return replay_transcript(result, place.workspace)


def source_codex_home() -> Path:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    if not (home / "auth.json").is_file():
        stop(f"Codex has no login in {home}; set CODEX_HOME to the Codex profile whose login the run should use.")
    return home


def fresh_codex_home(folder: Path) -> Path:
    home = folder / "codex-home"
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(mode=0o700)
    (home / "auth.json").symlink_to(source_codex_home() / "auth.json")
    return home


def codex_command(subject: Subject) -> list[str]:
    return [
        binary("codex"),
        "-c",
        'approval_policy="never"',
        "exec",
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


def is_json_object(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def is_json_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def json_objects(value: object) -> list[dict[str, Any]]:
    return list(filter(is_json_object, value)) if is_json_list(value) else []


def json_events(lines: Iterable[tuple[datetime, str]]) -> list[tuple[datetime, dict[str, Any]]]:
    events: list[tuple[datetime, dict[str, Any]]] = []
    for at, line in lines:
        with contextlib.suppress(json.JSONDecodeError):
            if is_json_object(event := json.loads(line)):
                events.append((at, event))
    return events


def codex_models(home: Path) -> str | None:
    models: set[str] = set()
    for rollout in sorted(home.glob("sessions/**/*.jsonl")):
        lines = ((datetime.now(UTC), line) for line in rollout.read_text().splitlines())
        for _, event in json_events(lines):
            if event.get("type") == "turn_context" and isinstance(model := event.get("payload", {}).get("model"), str):
                models.add(model)
    return ", ".join(sorted(models)) or None


def codex_items(events: list[tuple[datetime, dict[str, Any]]], kind: str) -> list[tuple[datetime, dict[str, Any]]]:
    return [
        (at, event["item"]) for at, event in events if event.get("type") == "item.completed" and event["item"].get("type") == kind
    ]


def codex_transcript(result: Finished, home: Path, workspace: Path) -> Transcript:
    events = json_events(result.out)
    messages = codex_items(events, "agent_message")
    commands = codex_items(events, "command_execution")
    failures = [json.dumps(event) for _, event in events if event.get("type") in {"turn.failed", "error"}]
    return Transcript(
        answer=messages[-1][1].get("text", "") if messages else "",
        answer_began_at=messages[-1][0] if messages else None,
        answered_at=messages[-1][0] if messages else None,
        exit_status=result.exit_status,
        ended_by_itself=result.ended_by_itself,
        reported_model=codex_models(home),
        tool_output="\n".join(str(item.get("aggregated_output", "")) for _, item in commands),
        errors="\n".join((result.errors, *failures)),
        pushed_head=committed_head(workspace),
    )


def run_codex(subject: Subject, place: Place, guard: Guard, task: str) -> Transcript:
    home = fresh_codex_home(place.folder)
    env = place.env | {"CODEX_HOME": str(home)}
    result = finished(guarded(guard, codex_command(subject)), place.workspace, env, task, place.seconds)
    save(place.folder / "codex.jsonl", "".join(line for _, line in result.out), place.installation.token)
    save(place.folder / "codex.stderr", result.errors, place.installation.token)
    return codex_transcript(result, home, place.workspace)


@dataclass(frozen=True)
class EvalCase:
    name: str
    prompt: str
    model: str
    seconds: int
    turns: int
    workspace: Path


def scaffold(workspace: Path, installation: Installation) -> str:
    hosts = (
        "github.com:",
        f"    oauth_token: {installation.token}",
        f"    user: {installation.bot_login}",
        "    git_protocol: https",
    )
    identity = {"user.name": installation.bot_login, "user.email": installation.bot_email}
    configure = "; ".join(f"git config {shlex.quote(key)} {shlex.quote(value)}" for key, value in identity.items())
    return "\n".join(
        (
            "#!/bin/sh",
            "set -eu",
            f"cp -R {shlex.quote(str(workspace))}/. .",
            'mkdir -p "$HOME/.config/gh"',
            f"(umask 077; printf '%s\\n' {' '.join(shlex.quote(line) for line in hosts)} > \"$HOME/.config/gh/hosts.yml\")",
            f"if [ -d .git ]; then {configure}; fi",
            "",
        )
    )


def write_plugin(folder: Path, cases: tuple[EvalCase, ...], installation: Installation) -> Path:
    plugin = folder / "plugin"
    shutil.rmtree(plugin, ignore_errors=True)
    (plugin / ".claude-plugin").mkdir(parents=True)
    manifest = {"name": "harness-test-run", "version": "0.0.0", "description": "One run of the agent-catalog tester."}
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest))
    for case in cases:
        directory = plugin / "evals" / case.name
        directory.mkdir(parents=True)
        script = directory / "scaffold.sh"
        script.write_text(scaffold(case.workspace, installation))
        script.chmod(0o700)
        definition = {
            "schema_version": "1.1",
            "name": case.name,
            "runs": 1,
            "execution": {
                "model": case.model,
                "max_turns": case.turns,
                "timeout_seconds": case.seconds,
                "allowed_tools": list(CLAUDE_TOOLS),
                "prompt": case.prompt,
            },
            "context": {"scaffold_script": script.name},
            "graders": [{"name": "answered", "type": "regex", "pattern": "."}],
        }
        (directory / "case.yaml").write_text(json.dumps(definition, indent=2))
    return plugin


def eval_command(plugin: Path, folder: Path) -> list[str]:
    network = [f"WebFetch(domain:{domain})" for domain in CLAUDE_NETWORK]
    return [
        binary("claude"),
        "plugin",
        "eval",
        str(plugin),
        "--ablation",
        "none",
        "--no-publish",
        "--trust-plugin",
        "--scaffold",
        "--keep-temp",
        "--threshold",
        "0",
        "--allow-tools",
        *CLAUDE_GATED_TOOLS,
        *network,
        "--json",
        str(folder / "eval.json"),
        "--output-dir",
        str(folder / "eval"),
    ]


def eval_environment(subject: Subject) -> dict[str, str]:
    kept = {
        name: value
        for name, value in os.environ.items()
        if name not in PARENT_SESSION_VARIABLES and not name.startswith("CLAUDE_CODE_")
    }
    return kept | {"CLAUDE_CODE_EFFORT_LEVEL": str(subject.effort)}


def kept_root(trace: Path) -> Path:
    root = trace.parents[1]
    if not root.name.startswith("e-") or root.parent.resolve() != Path("/private/tmp"):
        message = f"plugin eval kept its run in {root}, not in a temporary folder the tester knows to remove"
        raise CannotJudgeError(message)
    return root


def opened(root: Path) -> None:
    root.chmod(0o700)
    for folder, directories, _ in os.walk(root):
        for directory in directories:
            (Path(folder) / directory).chmod(0o700)


def kept_workspace(root: Path) -> Path:
    sealed = root / "sealed"
    return (sealed if sealed.is_dir() else root) / "home" / "cwd"


def content_blocks(event: dict[str, Any], role: str) -> list[dict[str, Any]]:
    if event.get("type") != role:
        return []
    return json_objects(event.get("message", {}).get("content"))


def assistant_text_times(events: list[tuple[datetime, dict[str, Any]]]) -> list[datetime]:
    return [
        datetime.fromisoformat(event["timestamp"])
        for _, event in events
        if any(block.get("type") == "text" for block in content_blocks(event, "assistant"))
    ]


def tool_results(events: list[tuple[datetime, dict[str, Any]]]) -> str:
    return "\n".join(
        result_text(block.get("content"))
        for _, event in events
        for block in content_blocks(event, "user")
        if block.get("type") == "tool_result"
    )


def result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(part.get("text", "")) for part in json_objects(content))


def claude_transcript(trace: str, arm: dict[str, Any], result: Finished, workspace: Path) -> Transcript:
    events = json_events((datetime.now(UTC), line) for line in trace.splitlines())
    results = [event for _, event in events if event.get("type") == "result"]
    answered = assistant_text_times(events)
    models = sorted(
        {model for event in results for model in event.get("modelUsage", {})}
        | {
            str(event["message"]["model"])
            for _, event in events
            if event.get("type") == "assistant" and event.get("message", {}).get("model")
        }
    )
    failed = bool(arm.get("error")) or bool(results and results[-1].get("is_error"))
    return Transcript(
        answer=str(results[-1].get("result", "")) if results else "",
        answer_began_at=answered[-1] if answered else None,
        answered_at=answered[-1] if answered else None,
        exit_status=1 if failed else result.exit_status,
        ended_by_itself=result.ended_by_itself and not arm.get("aborted") and not arm.get("error"),
        reported_model=", ".join(models) or None,
        tool_output=tool_results(events),
        errors="\n".join(part for part in (result.errors, str(arm.get("error") or "")) if part),
        pushed_head=committed_head(workspace),
    )


def eval_arms(folder: Path, result: Finished) -> dict[str, dict[str, Any]]:
    path = folder / "eval.json"
    if not path.is_file():
        message = f"plugin eval wrote no result; it exited with {result.exit_status}: {result.errors.strip()[-500:]}"
        raise CannotJudgeError(message)
    cases = json.loads(path.read_text())["cases"]
    return {case["name"]: case["arms"]["with"][0] for case in cases}


def collected(place: Place, name: str, arm: dict[str, Any], result: Finished) -> Transcript:
    if not arm.get("tracePath"):
        message = f"plugin eval kept no trace of its {name} run: {arm.get('error')}"
        raise CannotJudgeError(message)
    trace_path = Path(arm["tracePath"])
    root = kept_root(trace_path)
    try:
        opened(root)
        trace = redacted(trace_path.read_text(), place.installation.token)
        save(place.folder / f"{name}.trace.jsonl", trace, place.installation.token)
        return claude_transcript(trace, arm, result, kept_workspace(root))
    finally:
        opened(root)
        shutil.rmtree(root)


def run_eval(subject: Subject, place: Place, cases: tuple[EvalCase, ...]) -> dict[str, Transcript]:
    plugin = write_plugin(place.folder, cases, place.installation)
    seconds = sum(case.seconds for case in cases) + EVAL_STARTUP_SECONDS
    try:
        result = finished(eval_command(plugin, place.folder), place.folder, eval_environment(subject), "", seconds)
    finally:
        for script in plugin.glob("evals/*/scaffold.sh"):
            script.unlink()
    save(place.folder / "eval.stderr", result.errors, place.installation.token)
    arms = eval_arms(place.folder, result)
    return {case.name: collected(place, case.name, arms[case.name], result) for case in cases}


def require_eval_boundary(guard: Guard) -> None:
    if outside := outside_home(guard.protected):
        stop(
            f"plugin eval's sandbox keeps a session out of the home folder only, and {', '.join(outside)} lies outside it; "
            "move it under the home folder before running Claude under the tester."
        )


def probe_workspace(place: Place, protected: tuple[Protected, ...]) -> Path:
    workspace = place.folder / "probe"
    shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir(mode=0o700)
    probe = workspace / PROBE_NAME
    probe.write_text(probe_script(protected))
    probe.chmod(0o700)
    return workspace


def run_claude(subject: Subject, place: Place, guard: Guard, task: str) -> tuple[Transcript, str]:
    probe = EvalCase(
        "boundary", PROBE_TASK, DEFAULT_MODELS["claude"], PROBE_SECONDS, PROBE_TURNS, probe_workspace(place, guard.protected)
    )
    work = EvalCase("task", task, str(subject.model), place.seconds, TASK_TURNS, place.workspace)
    transcripts = run_eval(subject, place, (probe, work))
    return transcripts["task"], transcripts["boundary"].tool_output


def run_in_boundary(subject: Subject, place: Place, guard: Guard, task: str) -> tuple[Transcript, str]:
    if subject.harness == "claude":
        return run_claude(subject, place, guard, task)
    probe = probed_by_the_tester(guard, place)
    run = run_codex if subject.harness == "codex" else run_replay
    return run(subject, place, guard, task), probe


def run_probe_session(subject: Subject, place: Place, guard: Guard) -> tuple[Transcript | None, str]:
    if subject.harness == "replay":
        return None, probed_by_the_tester(guard, place)
    workspace = probe_workspace(place, guard.protected)
    probe_place = Place(place.folder, workspace, place.env, place.installation, PROBE_SECONDS)
    if subject.harness == "codex":
        transcript = run_codex(subject, probe_place, guard, PROBE_TASK)
        return transcript, transcript.tool_output
    case = EvalCase("boundary", PROBE_TASK, str(subject.model), PROBE_SECONDS, PROBE_TURNS, workspace)
    transcript = run_eval(subject, probe_place, (case,))["boundary"]
    return transcript, transcript.tool_output

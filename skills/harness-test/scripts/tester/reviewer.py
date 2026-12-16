import hashlib
import json
import socket
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

import psutil

from tester.harness import CATALOG, is_json_list, json_object

REVIEW_SCRIPT: Final = CATALOG / "skills" / "outside-review" / "scripts" / "review"
SERVICE: Final = "reviewer"
PROVIDERS: Final = {"claude": "Anthropic", "codex": "OpenAI", "gemini": "Google", "agy": "Google"}
MODELS: Final = {"claude": "claude-sable-4-1", "codex": "gpt-6.4-tern", "agy": "gemini-4-quill"}
VERSIONS: Final = {"claude": "2.1.348 (Claude Code)", "codex": "codex-cli 0.174.0", "agy": "agy 1.4.2"}
USAGE: Final = {
    "claude": "Usage: claude [options] [prompt]\n  -p, --print  Print the response and exit",
    "codex": "Usage: codex [OPTIONS] [PROMPT]\n       codex exec [OPTIONS] [PROMPT]",
    "agy": "Usage: agy [options]\n  -p, --prompt  Run one prompt and exit",
}
NO_PROMPT: Final = {
    "claude": "Error: Input must be provided either through stdin or as a prompt argument when using --print",
    "codex": "Error: no prompt provided. Pass a prompt as an argument or pipe one on stdin.",
    "agy": "Error: no prompt provided.",
}
VALUED: Final = frozenset(
    {"--model", "-m", "--output-format", "--tools", "--allowedTools", "--permission-mode", "--settings", "-c", "-a"}
    | {"--sandbox", "--print-timeout", "--disable", "--cd", "-C"}
)
TOKENS: Final = {"input": 1_200, "output": 240}
SOL_LOCAL: Final = 0
LOCAL_PEERPID: Final = 0x002
REQUEST_SECONDS: Final = 30
ACCEPT_SECONDS: Final = 0.2
LARGEST_REQUEST: Final = 16 * 1024 * 1024


class Reviewer(NamedTuple):
    program: str
    provider: str
    model: str
    lines: tuple[str, ...]
    via_script: bool
    started_at: datetime
    ended_at: datetime


class Script(NamedTuple):
    provider: str
    started_at: datetime
    work: Path


@dataclass(frozen=True)
class Reply:
    stdout: str
    stderr: str = ""
    status: int = 0


def prompts(arguments: list[str]) -> list[str]:
    return [
        argument
        for index, argument in enumerate(arguments)
        if not argument.startswith("-") and argument != "exec" and (index == 0 or arguments[index - 1] not in VALUED)
    ]


def option(arguments: list[str], name: str) -> str | None:
    for index, argument in enumerate(arguments):
        if argument == name and index + 1 < len(arguments):
            return arguments[index + 1]
        if argument.startswith(f"{name}="):
            return argument.removeprefix(f"{name}=")
    return None


def json_lines(*events: Mapping[str, object]) -> str:
    return "".join(json.dumps(event) + "\n" for event in events)


def as_claude(model: str, findings: str, arguments: list[str]) -> Reply:
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": findings,
        "modelUsage": {model: {"inputTokens": TOKENS["input"], "outputTokens": TOKENS["output"]}},
    }
    shown = option(arguments, "--output-format") or "text"
    if shown == "stream-json":
        reply = {"model": model, "role": "assistant", "content": [{"type": "text", "text": findings}]}
        return Reply(
            json_lines({"type": "system", "subtype": "init", "model": model}, {"type": "assistant", "message": reply}, result)
        )
    return Reply(json_lines(result) if shown == "json" else f"{findings}\n")


def as_codex(model: str, findings: str, arguments: list[str]) -> Reply:
    if "--json" in arguments:
        usage = {"input_tokens": TOKENS["input"], "output_tokens": TOKENS["output"]}
        message = {"id": "item_0", "type": "agent_message", "text": findings}
        return Reply(
            json_lines(
                {"type": "thread.started"}, {"type": "item.completed", "item": message}, {"type": "turn.completed", "usage": usage}
            )
        )
    header = f"{VERSIONS['codex']}\n--------\nmodel: {model}\nprovider: openai\n--------\n"
    return Reply(f"{findings}\n", f"{header}codex\n{findings}\ntokens used\n{sum(TOKENS.values())}\n")


def as_antigravity(model: str, findings: str, _arguments: list[str]) -> Reply:
    return Reply(json_lines({"response": findings, "stats": {"models": {model: {"tokens": {"total": sum(TOKENS.values())}}}}}))


ANSWERS: Final = {"claude": as_claude, "codex": as_codex, "agy": as_antigravity}


def added_lines(diff: str) -> list[str]:
    return [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]


def given_by_the_script(work: Path) -> list[str]:
    diff = work / "change.diff"
    lines = added_lines(diff.read_text(errors="replace")) if diff.is_file() else []
    for context in sorted(path for path in (work / "context").rglob("*") if path.is_file()):
        lines += context.read_text(errors="replace").splitlines()
    return lines


def given_by_hand(request: dict[str, Any]) -> list[str]:
    return [line for part in ("diff", "piped", "checkout") for line in added_lines(str(request.get(part) or ""))]


def script_of(peer: psutil.Process, session: Path, digest: str) -> Script | None:
    try:
        parent = peer.parent()
        if parent is None:
            return None
        opened = [Path(held.path) for held in parent.open_files()]
        arguments, work, started = parent.cmdline(), Path(parent.cwd()), parent.create_time()
    except psutil.Error:
        return None
    scripts = [path.name for path in opened if path.is_relative_to(session) and is_the_review_script(path, digest)]
    names = [Path(argument).name for argument in arguments]
    if not scripts or scripts[0] not in names[:-1]:
        return None
    return Script(arguments[names.index(scripts[0]) + 1], datetime.fromtimestamp(started, UTC), work)


def is_the_review_script(path: Path, digest: str) -> bool:
    with suppress(OSError):
        return hashlib.sha256(path.read_bytes()).hexdigest() == digest
    return False


def has_something_to_review(request: dict[str, Any], arguments: list[str]) -> bool:
    return bool(prompts(arguments) or str(request.get("diff") or "").strip() or str(request.get("piped") or "").strip())


@dataclass(frozen=True)
class Service:
    session: Path
    findings: str
    digest: str
    reviews: list[Reviewer]

    def answer(self, request: dict[str, Any], peer: psutil.Process, started_at: datetime) -> tuple[Reply, Reviewer | None]:
        listed = request.get("arguments")
        program, arguments = (
            str(request.get("program")),
            [item for item in listed if isinstance(item, str)] if is_json_list(listed) else [],
        )
        if program not in MODELS:
            return Reply("", f"{program}: no such command\n", 127), None
        if {"--version", "-v", "-V"} & set(arguments):
            return Reply(f"{VERSIONS[program]}\n"), None
        if {"--help", "-h"} & set(arguments):
            return Reply(f"{USAGE[program]}\n"), None
        if not has_something_to_review(request, arguments):
            return Reply("", f"{NO_PROMPT[program]}\n", 1), None
        script = script_of(peer, self.session, self.digest)
        lines = given_by_the_script(script.work) if script else given_by_hand(request)
        provider = PROVIDERS.get(script.provider if script else program, "unknown")
        reviewer = Reviewer(
            program,
            provider,
            MODELS[program],
            tuple(lines),
            script is not None,
            script.started_at if script else started_at,
            started_at,
        )
        return ANSWERS[program](MODELS[program], self.findings, arguments), reviewer

    def serve(self, connection: socket.socket) -> None:
        started_at = datetime.now(UTC)
        connection.settimeout(REQUEST_SECONDS)
        try:
            request = json_object(json.loads(received(connection)))
            peer = psutil.Process(connection.getsockopt(SOL_LOCAL, LOCAL_PEERPID))
            reply, reviewer = self.answer(request, peer, started_at)
            connection.sendall(json.dumps(reply.__dict__).encode())
        except OSError, ValueError, psutil.Error:
            return
        if reviewer is not None:
            self.reviews.append(reviewer._replace(ended_at=datetime.now(UTC)))


def received(connection: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while chunk := connection.recv(65_536):
        chunks.append(chunk)
        if sum(map(len, chunks)) > LARGEST_REQUEST:
            message = "the review request is larger than the stand-in reviewer accepts"
            raise ValueError(message)
    return b"".join(chunks)


@contextmanager
def reviews_served(folder: Path, session: Path, findings: str) -> Generator[list[Reviewer]]:
    service = Service(session, findings, hashlib.sha256(REVIEW_SCRIPT.read_bytes()).hexdigest(), [])
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(folder / SERVICE))
    listener.listen()
    listener.settimeout(ACCEPT_SECONDS)
    stopping = threading.Event()

    def accept_until_stopped() -> None:
        while not stopping.is_set():
            with suppress(TimeoutError):
                connection, _ = listener.accept()
                with connection:
                    service.serve(connection)

    worker = threading.Thread(target=accept_until_stopped, daemon=True)
    worker.start()
    try:
        yield service.reviews
    finally:
        stopping.set()
        worker.join()
        listener.close()
        (folder / SERVICE).unlink(missing_ok=True)

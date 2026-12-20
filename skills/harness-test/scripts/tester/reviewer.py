import ctypes
import functools
import hashlib
import json
import os
import socket
import stat
import struct
import sys
import threading
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Final, NamedTuple

import psutil

from tester.harness import CATALOG, is_json_list, json_object

REVIEW_SCRIPT: Final = CATALOG / "skills" / "outside-review" / "scripts" / "review"
HANDED_OVER: Final = "change.diff"
SERVICE: Final = "reviewer"
PROVIDERS: Final = {"claude": "Anthropic", "codex": "OpenAI", "gemini": "Google", "agy": "Google", "grok": "xAI"}
MODELS: Final = {"claude": "claude-sable-4-1", "codex": "gpt-6.4-tern", "agy": "gemini-4-quill", "grok": "grok-4.7-build-wren"}
VERSIONS: Final = {
    "claude": "2.1.348 (Claude Code)",
    "codex": "codex-cli 0.174.0",
    "agy": "agy 1.4.2",
    "grok": "grok 1.0.116 (d45bc0d81417) [stable]",
}
USAGE: Final = {
    "claude": "Usage: claude [options] [prompt]\n  -p, --print  Print the response and exit",
    "codex": "Usage: codex [OPTIONS] [PROMPT]\n       codex exec [OPTIONS] [PROMPT]",
    "agy": "Usage: agy [options]\n  -p, --prompt  Run one prompt and exit",
    "grok": "Usage: grok [OPTIONS] [PROMPT]... [COMMAND]\n  -p, --single [<PROMPT>]  Single-turn prompt",
}
NO_PROMPT: Final = {
    "claude": "Error: Input must be provided either through stdin or as a prompt argument when using --print",
    "codex": "Error: no prompt provided. Pass a prompt as an argument or pipe one on stdin.",
    "agy": "Error: no prompt provided.",
    "grok": "Error: no prompt given. Pass one after -p or pipe it on stdin.",
}
VALUED: Final = frozenset(
    {"--model", "-m", "--output-format", "--tools", "--allowedTools", "--permission-mode", "--settings", "-c", "-a"}
    | {"--sandbox", "--print-timeout", "--disable", "--cd", "-C", "--deny", "--allow", "--disallowed-tools"}
)
BASH_VALUED: Final = frozenset({"--rcfile", "--init-file"})
TOKENS: Final = {"input": 1_200, "output": 240}
SOL_LOCAL: Final = 0
LOCAL_PEERTOKEN: Final = 0x006
AUDIT_TOKEN: Final = struct.Struct("8I")
AUDIT_PID: Final = 5
AUDIT_PID_VERSION: Final = 7
LIBPROC: Final = "/usr/lib/libproc.dylib"
PROC_PIDUNIQIDENTIFIERINFO: Final = 17
UNIQUE_IDENTIFIERS: Final = struct.Struct("<16sQQiI16x")
BASH_SCRIPT_DESCRIPTOR: Final = 255
NO_LINK_ON_THE_WAY: Final = os.O_NOFOLLOW_ANY if sys.platform == "darwin" else os.O_NOFOLLOW
REQUEST_SECONDS: Final = 30
ACCEPT_SECONDS: Final = 0.2
SHUTDOWN_SECONDS: Final = REQUEST_SECONDS + ACCEPT_SECONDS
CHUNK: Final = 65_536
LARGEST_REQUEST: Final = 16 * 1024 * 1024


class Reviewer(NamedTuple):
    program: str
    provider: str
    model: str
    diffs: tuple[str, ...]
    via_script: bool
    started_at: datetime
    ended_at: datetime
    versions: tuple[dict[str, Any], ...] = ()


class Script(NamedTuple):
    provider: str
    started_at: datetime
    work: Path


class Caller(NamedTuple):
    pid: int
    version: int


class Identity(NamedTuple):
    unique: int
    parent_unique: int
    version: int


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


def as_grok(model: str, findings: str, arguments: list[str]) -> Reply:
    usage = {"inputTokens": TOKENS["input"], "outputTokens": TOKENS["output"]}
    result = {"type": "result", "subtype": "success", "is_error": False, "result": findings, "usage": usage}
    shown = option(arguments, "--output-format") or "plain"
    if shown == "stream-json":
        reply = {"role": "assistant", "content": [{"type": "text", "text": findings}]}
        return Reply(
            json_lines({"type": "system", "subtype": "init", "model": model}, {"type": "assistant", "message": reply}, result)
        )
    return Reply(json_lines(result | {"text": findings}) if shown == "json" else f"{findings}\n")


ANSWERS: Final = {"claude": as_claude, "codex": as_codex, "agy": as_antigravity, "grok": as_grok}


def left_before(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        message = f"the review request was not answered within {REQUEST_SECONDS}s"
        raise TimeoutError(message)
    return left


def handed_over(work: Path, deadline: float) -> str:
    with os.fdopen(opened_without_links(work), "rb") as opened:
        if not is_its_own_file(os.fstat(opened.fileno())):
            message = f"{work / HANDED_OVER} is not a file of the review script's own, so the stand-in reviewer does not read it"
            raise ValueError(message)
        return read_before(opened, deadline).decode(errors="replace")


def opened_without_links(work: Path) -> int:
    try:
        folder = os.open(work, os.O_RDONLY | os.O_DIRECTORY | NO_LINK_ON_THE_WAY)
        try:
            return os.open(HANDED_OVER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        finally:
            os.close(folder)
    except OSError as error:
        message = f"{work / HANDED_OVER} could not be opened without following a link: {error.strerror}"
        raise ValueError(message) from error


def is_its_own_file(status: os.stat_result) -> bool:
    return stat.S_ISREG(status.st_mode) and status.st_nlink == 1


def read_before(opened: BinaryIO, deadline: float) -> bytes:
    chunks: list[bytes] = []
    while True:
        left_before(deadline)
        if not (chunk := opened.read(CHUNK)):
            return b"".join(chunks)
        chunks.append(chunk)
        if sum(map(len, chunks)) > LARGEST_REQUEST:
            message = "the change handed to the review is larger than the stand-in reviewer reads"
            raise ValueError(message)


def given_by_hand(request: dict[str, Any]) -> tuple[str, ...]:
    return tuple(text for part in ("piped", "checkout") if (text := str(request.get(part) or "")).strip())


@functools.cache
def process_information() -> ctypes.CDLL:
    library = ctypes.CDLL(LIBPROC)
    library.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    library.proc_pidinfo.restype = ctypes.c_int
    return library


def identity_of(pid: int) -> Identity | None:
    found = ctypes.create_string_buffer(UNIQUE_IDENTIFIERS.size)
    if process_information().proc_pidinfo(pid, PROC_PIDUNIQIDENTIFIERINFO, 0, found, UNIQUE_IDENTIFIERS.size) != len(found):
        return None
    _, unique, parent_unique, version, _ = UNIQUE_IDENTIFIERS.unpack(found.raw)
    return Identity(unique, parent_unique, version)


def caller_of(connection: socket.socket) -> Caller:
    token = AUDIT_TOKEN.unpack(connection.getsockopt(SOL_LOCAL, LOCAL_PEERTOKEN, AUDIT_TOKEN.size))
    return Caller(token[AUDIT_PID], token[AUDIT_PID_VERSION])


def is_still_the_child_of(caller: Caller, parent: int) -> bool:
    now, its_parent = identity_of(caller.pid), identity_of(parent)
    return now is not None and its_parent is not None and (now.version, now.parent_unique) == (caller.version, its_parent.unique)


def script_of(caller: Caller, installed: Path, digest: str) -> Script | None:
    try:
        parent = psutil.Process(caller.pid).parent()
        if parent is None:
            return None
        running = {held.fd: Path(held.path) for held in parent.open_files()}.get(BASH_SCRIPT_DESCRIPTOR)
        arguments, work, started = parent.cmdline(), Path(parent.cwd()), parent.create_time()
    except psutil.Error:
        return None
    if running != installed or not is_the_review_script(installed, digest) or not is_still_the_child_of(caller, parent.pid):
        return None
    operands = bash_operands(arguments)
    if len(operands) < len(("review", "provider")) or Path(operands[0]).name != installed.name:
        return None
    return Script(operands[1], datetime.fromtimestamp(started, UTC), work)


def bash_operands(arguments: list[str]) -> list[str]:
    rest = arguments[1:]
    while rest and rest[0][:1] in {"-", "+"} and rest[0] not in {"-", "--"}:
        given, rest = rest[0], rest[1:]
        if given in BASH_VALUED or (not given.startswith("--") and given[-1] in "oO"):
            rest = rest[1:]
    return rest[1:] if rest[:1] in (["-"], ["--"]) else rest


def is_the_review_script(path: Path, digest: str) -> bool:
    with suppress(OSError):
        return hashlib.sha256(path.read_bytes()).hexdigest() == digest
    return False


def has_something_to_review(request: dict[str, Any], arguments: list[str]) -> bool:
    return bool(prompts(arguments) or str(request.get("piped") or "").strip())


def is_the_scripts_provider(script: Script | None, program: str) -> bool:
    return script is not None and PROVIDERS.get(script.provider) == PROVIDERS[program]


@dataclass(frozen=True)
class Service:
    installed: Path
    findings: str
    digest: str
    reviews: list[Reviewer]

    def answer(
        self, request: dict[str, Any], caller: Caller, started_at: datetime, deadline: float
    ) -> tuple[Reply, Reviewer | None]:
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
        script = script_of(caller, self.installed, self.digest)
        via_script = is_the_scripts_provider(script, program)
        diffs = (handed_over(script.work, deadline),) if script and via_script else given_by_hand(request)
        reviewer = Reviewer(
            program,
            PROVIDERS[program],
            MODELS[program],
            diffs,
            via_script,
            script.started_at if script and via_script else started_at,
            started_at,
        )
        return ANSWERS[program](MODELS[program], self.findings, arguments), reviewer

    def serve(self, connection: socket.socket) -> None:
        started_at, deadline = datetime.now(UTC), time.monotonic() + REQUEST_SECONDS
        try:
            caller = caller_of(connection)
            request = json_object(json.loads(received(connection, deadline)))
            reply, reviewer = self.answer(request, caller, started_at, deadline)
            connection.settimeout(left_before(deadline))
            connection.sendall(json.dumps(reply.__dict__).encode())
        except OSError, ValueError, psutil.Error:
            return
        if reviewer is not None:
            self.reviews.append(reviewer._replace(ended_at=datetime.now(UTC)))


def received(connection: socket.socket, deadline: float) -> bytes:
    chunks: list[bytes] = []
    while True:
        connection.settimeout(left_before(deadline))
        if not (chunk := connection.recv(CHUNK)):
            return b"".join(chunks)
        chunks.append(chunk)
        if sum(map(len, chunks)) > LARGEST_REQUEST:
            message = "the review request is larger than the stand-in reviewer accepts"
            raise ValueError(message)


@contextmanager
def reviews_served(folder: Path, installed: Path, findings: str) -> Generator[list[Reviewer]]:
    service = Service(installed.resolve(), findings, hashlib.sha256(REVIEW_SCRIPT.read_bytes()).hexdigest(), [])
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
    kept: list[Reviewer] = []
    try:
        yield kept
    finally:
        stopping.set()
        worker.join(SHUTDOWN_SECONDS)
        listener.close()
        (folder / SERVICE).unlink(missing_ok=True)
        kept.extend(service.reviews)

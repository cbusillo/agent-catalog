# ruff: noqa: INP001 (seat.py loads this from its own folder, which is not a package)
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import psutil

START_BYTES: Final = 256 * 1024
END_BYTES: Final = 1024 * 1024
WRITTEN_IN_A_LINE_WORTH_READING: Final = (b'"timestamp":', b'"permissionMode":', b'Title":')
TYPED_IN_A_TERMINAL: Final = "cli"
HIS_WAY_OF_WORKING: Final = "bypassPermissions"
A_BRIEF_HAS_CHARACTERS: Final = 1000
TAKES_OVER: Final = "Opened with seat --new to take over from the session before it: the seat "
A_DAY: Final = timedelta(days=1)
CODEX_IN_A_TERMINAL: Final = "codex-tui"
CODEX_SOURCES: Final = ("cli", "vscode")
CODEX_PAGE: Final = 100
type AsksCodex = Callable[[dict[str, dict[str, Any]]], dict[str, Any]]


@dataclass(frozen=True)
class Conversation:
    id: str
    title: str
    began: datetime
    last_used: datetime
    looks_like_a_helpers: bool
    account: str | None = None
    takes_over: bool = False
    file: Path | None = None


def lines_at_both_ends(file: Path) -> tuple[list[bytes], list[bytes]]:
    size = file.stat().st_size
    with file.open("rb") as transcript:
        if size <= START_BYTES + END_BYTES:
            return transcript.read().splitlines(), []
        start = transcript.read(START_BYTES).splitlines()[:-1]
        transcript.seek(size - END_BYTES)
        return start, transcript.read().splitlines()[1:]


def records_in(lines: list[bytes]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if any(mark in line for mark in WRITTEN_IN_A_LINE_WORTH_READING):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def last_of(records: list[dict[str, Any]], key: str) -> str:
    return next((record[key] for record in reversed(records) if record.get(key)), "")


def text_of(prompt: dict[str, Any]) -> str:
    content = prompt["message"]["content"]
    return content if isinstance(content, str) else "".join(part.get("text", "") for part in content)


def first_prompt_in(records: list[dict[str, Any]]) -> str:
    prompts = (text_of(record) for record in records if record.get("type") == "user" and record.get("promptSource") == "typed")
    return next(prompts, "")


def claude_conversation(file: Path, account: str | None) -> Conversation | None:
    first_lines, last_lines = lines_at_both_ends(file)
    start = list(records_in(first_lines))
    records = [*start, *records_in(last_lines)]
    moments = [datetime.fromisoformat(record["timestamp"]) for record in records if record.get("timestamp")]
    if not moments or next((record["entrypoint"] for record in records if "entrypoint" in record), None) != TYPED_IN_A_TERMINAL:
        return None
    first_prompt = first_prompt_in(start)
    takes_over = first_prompt.startswith(TAKES_OVER)
    was_his_way = any(record.get("permissionMode") == HIS_WAY_OF_WORKING for record in records)
    return Conversation(
        id=file.stem,
        title=last_of(records, "customTitle") or last_of(records, "aiTitle"),
        began=moments[0],
        last_used=max(moments),
        looks_like_a_helpers=not (was_his_way or takes_over) and len(first_prompt) >= A_BRIEF_HAS_CHARACTERS,
        account=account,
        takes_over=takes_over,
        file=file,
    )


def name_claude_gives(folder: Path) -> str:
    return "".join(letter if letter.isascii() and letter.isalnum() else "-" for letter in str(folder))


def claude_conversations(accounts: dict[str, Path], folder: Path) -> list[Conversation]:
    names: dict[Path, str] = {}
    for name, profile in accounts.items():
        names.setdefault((profile / "projects").resolve(), name)
    read = (
        claude_conversation(file, None if len(names) == 1 else name)
        for projects, name in names.items()
        for file in (projects / name_claude_gives(folder)).glob("*.jsonl")
    )
    return [conversation for conversation in read if conversation is not None]


def codex_conversations(asks: AsksCodex, folder: Path, account: str) -> list[Conversation]:
    asked = {
        "cwd": str(folder),
        "currentAccountOnly": True,
        "sourceKinds": list(CODEX_SOURCES),
        "sortKey": "updated_at",
        "limit": CODEX_PAGE,
    }
    return [
        Conversation(
            id=thread["id"],
            title=thread["name"] or thread["preview"],
            began=datetime.fromtimestamp(thread["createdAt"], UTC),
            last_used=datetime.fromtimestamp(thread["updatedAt"], UTC),
            looks_like_a_helpers=len(thread["preview"]) >= A_BRIEF_HAS_CHARACTERS,
            account=account,
        )
        for thread in asks({"thread/list": asked})["thread/list"]["data"]
        if thread["originator"] == CODEX_IN_A_TERMINAL and not thread["parentThreadId"]
    ]


def transcripts_codex_has_open() -> Iterator[str]:
    for process in psutil.process_iter():
        try:
            if process.name().startswith("codex"):
                yield from (Path(file.path).name for file in process.open_files())
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue


def is_open_in_codex(conversation: str) -> bool:
    return any(conversation in name for name in transcripts_codex_has_open())


def newest_first(conversations: list[Conversation]) -> list[Conversation]:
    return sorted(conversations, key=lambda conversation: conversation.last_used, reverse=True)


def seats_before_helpers(conversations: list[Conversation]) -> list[Conversation]:
    return sorted(newest_first(conversations), key=lambda conversation: conversation.looks_like_a_helpers)


def could_be_the_seats(conversations: list[Conversation]) -> list[Conversation]:
    handed_over = max((conversation.began for conversation in conversations if conversation.takes_over), default=None)
    return newest_first(
        [
            conversation
            for conversation in conversations
            if not conversation.looks_like_a_helpers and (handed_over is None or conversation.began >= handed_over)
        ]
    )


def surely_the_last(newest: Conversation, older: list[Conversation]) -> bool:
    is_no_trial = newest.last_used - newest.began >= A_DAY
    return not older or (is_no_trial and all(newest.last_used - conversation.last_used >= A_DAY for conversation in older))

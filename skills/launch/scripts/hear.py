#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import json
import sys
from pathlib import Path
from typing import Final

TOLD: Final = "told"
HEARD: Final = "heard"
QUESTION: Final = "question.md"
ASKS: Final = "QUESTION:"
EMPHASIS: Final = " *_>`#"


def moment_left(message: Path) -> float:
    try:
        return message.stat().st_mtime
    except FileNotFoundError:
        return 0


def the_oldest_taken(folder: Path) -> str:
    heard = folder / HEARD
    heard.mkdir(mode=0o700, exist_ok=True)
    for message in sorted((folder / TOLD).glob("*.md"), key=moment_left):
        try:
            message.rename(heard / message.name)
        except FileNotFoundError:
            continue
        return (heard / message.name).read_text()
    return ""


def given_to_the_agent(event: str, text: str) -> dict[str, object]:
    if event == "Stop":
        return {"decision": "block", "reason": text}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def ends_on_a_question(answer: str) -> bool:
    lines = answer.strip().splitlines()
    return bool(lines) and lines[-1].lstrip(EMPHASIS).startswith(ASKS)


def note_how_the_turn_ended(folder: Path, answer: str) -> None:
    if ends_on_a_question(answer):
        (folder / QUESTION).write_text(answer.strip() + "\n")
    else:
        (folder / QUESTION).unlink(missing_ok=True)


def main() -> int:
    given = json.load(sys.stdin)
    event = given.get("hook_event_name")
    if event is None:
        return 0
    folder = Path(sys.argv[1])
    text = the_oldest_taken(folder)
    if event == "Stop":
        note_how_the_turn_ended(folder, "" if text else given.get("last_assistant_message") or "")
    if text:
        sys.stdout.write(json.dumps(given_to_the_agent(event, text)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

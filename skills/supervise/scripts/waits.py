# ruff: noqa: INP001 (stranger.py loads this module from its own folder, which is not a package)
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Final

from pydantic import BaseModel, BeforeValidator
from questions import NoAnswerError, RefusedError, filed, found, questions, take_back

__all__ = ["NoAnswerError", "RefusedError", "Silence", "open_questions", "settle", "where_it_says_it_waits_for_chris"]

OPEN: Final = ("you", "seat")
MOST_OF_A_LINE: Final = 300
CHRIS: Final = r"(?:Chris|(?:the )?Director)"
A_WAIT_ANYWHERE: Final = re.compile(
    rf"\bwait(?:s|ing) (?:for|on) {CHRIS}(?: to\b|['\u2019]s (?:answer|approval|choice|decision|look|word|yes)\b)"
    rf"|\b{CHRIS}['\u2019]s to decide\b",
    re.IGNORECASE,
)
NEXT_ACTION: Final = re.compile(r"\W*next action\b", re.IGNORECASE)
A_WAIT_AS_THE_NEXT_ACTION: Final = re.compile(
    rf"\bask {CHRIS}\b|\bto {CHRIS} for\b|\bwait(?:s|ing)? (?:for|on) {CHRIS}\b|\buntil {CHRIS}\b|\b{CHRIS}\b[^.]*\bdecides?\b",
    re.IGNORECASE,
)
NOT_SAID_BY_THE_ITEM: Final = re.compile(r"<!--.*?-->|```.*?```|^\s*>.*?$", re.DOTALL | re.MULTILINE)
SILENT_FOR: Final = timedelta(days=3)
THE_ROUND: Final = "The stranger's daily round"
LINKS_SHOWN: Final = 3

type Text = Annotated[str, BeforeValidator(lambda text: text or "")]


class OpenQuestion(BaseModel):
    id: int
    subject: Text
    why: Text
    senior: Text
    you_do: Text
    checked: Text
    step: Text
    conversation: Text


class AboutASilence(BaseModel):
    id: int
    waiting_on: str
    create_date: datetime

    @property
    def asked_on(self) -> date:
        return self.create_date.replace(tzinfo=UTC).astimezone().date()


@dataclass(frozen=True)
class Silence:
    seat: str
    waiting: tuple[tuple[date, str], ...]

    def overdue_on(self, day: date) -> list[tuple[date, str]]:
        return [(since, link) for since, link in self.waiting if since + SILENT_FOR <= day]


def where_it_says_it_waits_for_chris(text: str) -> str | None:
    for line in NOT_SAID_BY_THE_ITEM.sub("", text).splitlines():
        if A_WAIT_ANYWHERE.search(line) or (NEXT_ACTION.match(line) and A_WAIT_AS_THE_NEXT_ACTION.search(line)):
            return " ".join(line.split())[:MOST_OF_A_LINE]
    return None


def open_questions() -> dict[int, str]:
    asked = found(OpenQuestion, "question", ("waiting_on", "in", list(OPEN)))
    return {
        question.id: " ".join(str(value) for value in question.model_dump().values())
        for question in asked
        if question.step != THE_ROUND
    }


def question_about(silence: Silence, overdue: list[tuple[date, str]]) -> dict[str, object]:
    first = min(since for since, _ in overdue)
    count = "One open item waits" if len(overdue) == 1 else f"{len(overdue)} open items wait"
    return {
        "subject": subject_about(silence),
        "why": f"Every morning an agent that doesn't know the product asks why old items are still open. {count} for the "
        f"{silence.seat} seat's answer for three days or more, the first since {first:%B %-d}. The seat has not closed, corrected "
        "or commented on them.",
        "choices": [
            {
                "label": "Tell the seat",
                "outcome": f"The agent-catalog seat sends the {silence.seat} seat your answer: go through these now.",
                "recommended": True,
                "reason": "An old item often turns out to be done or to wait for nothing, and only that seat can tell.",
            },
            {
                "label": "Leave them",
                "outcome": "They stay open and on the seat's list. You are not asked about these again.",
                "recommended": False,
            },
        ],
        "senior": "The seat may not be running. Then telling it changes nothing until you open it.",
        "checked": f"The longest waiting: {' '.join(link for _, link in overdue[:LINKS_SHOWN])}",
        "step": THE_ROUND,
    }


def subject_about(silence: Silence) -> str:
    return f"Should the {silence.seat} seat be told to answer why its old items are still open?"


def taken_back(number: int, silence: Silence) -> str:
    mine = questions()
    if any(question.id == number and question.waits_for_the_seat for question in mine):
        return f"the seat has answered, and Chris wrote on Q{number}: agent-catalog's seat replies to him and withdraws it"
    take_back(number, f"The {silence.seat} seat has answered since.", mine)
    return f"the seat has answered, so Q{number} is taken back"


def settle(silence: Silence, today: date) -> str:
    asked = found(AboutASilence, "question", ("mine", "=", True), ("subject", "=", subject_about(silence)))
    if asked:
        newest = asked[-1]
        if silence.overdue_on(newest.asked_on):
            return f"Chris was already asked about this silence, in Q{newest.id}"
        if newest.waiting_on in OPEN:
            return taken_back(newest.id, silence)
    overdue = silence.overdue_on(today)
    if not overdue:
        return "nothing has waited three days for the seat's answer"
    question = question_about(silence, overdue)
    return f"Chris is asked about {len(overdue)} unanswered, in Q{filed(question, subject_about(silence))}"

#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "httpx2==2.18.1",
#     "pydantic==2.14.4",
# ]
# ///
import argparse
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, Any, Final
from xml.etree.ElementTree import ParseError, fromstring
from zoneinfo import ZoneInfo

from pydantic import BaseModel, BeforeValidator, Field, TypeAdapter, ValidationError

sys.path.append(str(Path(__file__).resolve().parents[2] / "people" / "scripts"))
from launchplane import REFUSALS, NoAnswerError, NoLoginError, response_to

DONE: Final = 0
REFUSED: Final = 3
NO_ANSWER: Final = 6
SECONDS_BEFORE_EACH_LOOK_FOR_A_LOST_ONE: Final = (1, 5)
CHRIS_READS_TIMES_IN: Final = ZoneInfo("America/New_York")
SAID_IN_THE_TERMINAL: Final = "Chris said in the terminal, word for word:"
COMMENT_PARTS: Final = 2
NOT_ALLOWED: Final = "this seat may not do that, or it named a product, a decision or a field that is not open to it"
WITHOUT_A_LOGIN: Final = (
    "Without one, write the question on its issue's next line first, then ask Chris in the terminal. Keep his exact words on the "
    "issue, typos too, with the question, its context and the date. Nothing goes on a public issue that a public place must not "
    "show, in the question or in his answer: say that part only in the terminal."
)


class RefusedError(Exception):
    pass


def number_of(link: object) -> object:
    return TypeAdapter(tuple[int, str | bool]).validate_python(link)[0] if isinstance(link, list) else link or None


type Link = Annotated[int | None, BeforeValidator(number_of)]
type Text = Annotated[str, BeforeValidator(lambda text: text or "")]


class Decision(BaseModel):
    question_id: Link
    reading: str
    message_id: Annotated[int, BeforeValidator(number_of)]
    retracted_message_id: Link


class Turn(BaseModel):
    question_id: Link
    entry: int
    text: str


class Choice(BaseModel):
    label: str
    outcome: str
    recommended: bool = False
    reason: str = ""


class Brief(BaseModel):
    subject: str
    why: str
    choices: list[Choice]
    senior: str
    you_do: Text = ""
    due: Text = ""
    checked: Text = ""
    replaces_why: Text = ""


class Question(Brief):
    id: int
    waiting_on: str
    since: datetime
    answer: Annotated[str | None, BeforeValidator(lambda text: text or None)]
    message_ids: list[int]
    conversation: Text
    answers: dict[int, str] = Field(default_factory=dict[int, str], exclude=True)
    words: dict[int, str] = Field(default_factory=dict[int, str], exclude=True)
    said: dict[int, str] = Field(default_factory=dict[int, str], exclude=True)
    reports: dict[int, str] = Field(default_factory=dict[int, str], exclude=True)
    retractions: dict[int, str] = Field(default_factory=dict[int, str], exclude=True)
    conversation_unknown: bool = Field(default=False, exclude=True)

    @property
    def last_from_chris(self) -> int:
        return max(self.answers | self.words | self.said | self.retractions, default=0)

    @property
    def waits_for_the_seat(self) -> bool:
        return self.conversation_unknown or self.last_from_chris > max(self.reports, default=0)

    @property
    def is_answered_in_the_terminal(self) -> bool:
        return self.waiting_on == "you" and max(self.said, default=0) > max(self.words, default=0)

    @property
    def waits_for_chris(self) -> bool:
        return self.waiting_on == "you" and not (self.conversation_unknown or self.is_answered_in_the_terminal)


class FormField(BaseModel):
    type: str
    string: str
    required: bool = False
    readonly: bool = False
    help: str | None = None


def say(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def on_one_line(text: str) -> str:
    return " ".join(text.split())


def indented(text: str) -> str:
    return "\n".join(f"    {line}" for line in text.splitlines())


def since(message: int, texts: dict[int, str]) -> list[str]:
    return [text for number, text in sorted(texts.items()) if number > message]


def called[T](
    kind: type[T], model: str, method: str, *, seconds: int | None = None, forbidden: str = NOT_ALLOWED, **arguments: object
) -> T:
    response = response_to("POST", f"/json/2/launchplane.{model}/{method}", arguments, seconds=seconds)
    try:
        if response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY:
            raise RefusedError(TypeAdapter(dict[str, str]).validate_json(response.content)["message"])
        if response.status_code != HTTPStatus.OK:
            reason = (REFUSALS | {HTTPStatus.FORBIDDEN: forbidden}).get(response.status_code, "it could not do that")
            message = f"{reason} (HTTP {response.status_code})"
            raise NoAnswerError(message)
        return TypeAdapter(kind).validate_json(response.content)
    except (ValidationError, KeyError) as error:
        message = "its answer was not one this script knows"
        raise NoAnswerError(message) from error


def found[T: BaseModel](kind: type[T], model: str, *domain: tuple[str, str, object]) -> list[T]:
    fields = [name for name, field in kind.model_fields.items() if not field.exclude]
    # noinspection PyTypeHints
    return called(list[kind], model, "search_read", domain=domain, fields=fields, order="id")


def seat_comments_and_notices(question: Question) -> tuple[dict[int, str], dict[int, str]]:
    comments: dict[int, str] = {}
    notices: dict[int, str] = {}
    message = f"the conversation on Q{question.id} was not one this script knows"
    try:
        lines = fromstring(f"<div>{question.conversation}</div>")  # noqa: S314 nothing can be declared inside an element
    except ParseError as error:
        raise NoAnswerError(message) from error
    if len(lines) != len(question.message_ids):
        raise NoAnswerError(message)
    for number, line in zip(sorted(question.message_ids), lines, strict=True):
        classes = line.get("class", "").split()
        if "text-center" in classes:
            notices[number] = "".join(line.itertext()).rpartition("\n")[0]
        elif len(line) != COMMENT_PARTS:
            raise NoAnswerError(message)
        elif "align-items-start" in classes and "align-items-end" not in classes:
            comments[number] = "".join(line[0].itertext())
        elif "align-items-end" not in classes or number not in question.words:
            raise NoAnswerError(message)
    return comments, notices


def record_conversation(question: Question, decisions: list[Decision]) -> None:
    comments, notices = seat_comments_and_notices(question)
    linked = {row.message_id for row in decisions}
    retracted = {row.retracted_message_id for row in decisions if row.retracted_message_id is not None}
    if (linked | retracted) - notices.keys() or question.words.keys() & comments.keys():
        message = f"the conversation on Q{question.id} did not match its answers, retractions or comments"
        raise NoAnswerError(message)
    question.retractions = {number: notices[number] for number in retracted}
    question.answers = {row.message_id: row.reading for row in decisions if row.retracted_message_id is None}
    for number, text in notices.items():
        if number not in linked and text.startswith("Answered: "):
            proposals = [
                entry
                for entry, answer in question.answers.items()
                if entry < number and (text == f"Answered: {answer}" or text.startswith(f"Answered: {answer}\n"))
            ]
            if proposal := max(proposals, default=0):
                question.answers[number] = question.answers.pop(proposal)
    last_retraction = max(retracted, default=0)
    for number, text in comments.items():
        if not text.startswith(SAID_IN_THE_TERMINAL):
            question.reports[number] = text
        elif number > last_retraction:
            question.said[number] = text.removeprefix(SAID_IN_THE_TERMINAL).strip()


def questions() -> list[Question]:
    mine = found(Question, "question", ("mine", "=", True), ("waiting_on", "!=", "withdrawn"))
    numbers = [question.id for question in mine]
    decisions = (
        found(Decision, "decision", ("question_id", "in", numbers), ("state", "in", ["decided", "retracted"])) if mine else []
    )
    turns = found(Turn, "turn", ("question_id", "in", numbers)) if mine else []
    for question in mine:
        question.words = {turn.entry: turn.text for turn in turns if turn.question_id == question.id}
        try:
            record_conversation(question, [row for row in decisions if row.question_id == question.id])
        except NoAnswerError:
            question.conversation_unknown = True
    return mine


def unfinished_with_subject(subject: str, mine: list[Question]) -> Question | None:
    unfinished = [question for question in mine if question.waiting_on == "you" or question.waits_for_the_seat]
    return next((question for question in unfinished if on_one_line(question.subject) == on_one_line(subject)), None)


def described(question: Question) -> str:
    if question.conversation_unknown:
        return f"Q{question.id}: its conversation holds a line this command does not know; look at its page"
    when = f"{question.since.replace(tzinfo=UTC).astimezone(CHRIS_READS_TIMES_IN):%b %-d, %-I:%M %p ET}"
    state = {"you": "waits for Chris", "seat": "Chris wrote back, which is no answer"}.get(question.waiting_on, "ANSWERED")
    if question.is_answered_in_the_terminal:
        state = "ANSWERED in the terminal, still open in Launchplane"
    outcome = [f"  Which means: {choice.outcome}" for choice in question.choices if choice.label == question.answer]
    answer = [indented(question.answer), *outcome] if question.answer else []
    last_report = max(question.reports, default=0)
    retracted = [indented(text) for text in since(last_report, question.retractions)]
    wrote = [indented(text) for text in since(last_report, question.words | question.said)]
    also = ["  He also wrote:"] if answer and wrote else []
    return "\n".join([f"Q{question.id} {state}, {when}: {question.subject}", *answer, *retracted, *also, *wrote])


def put_to_chris(number: int, brief: Brief) -> str:
    choices = [
        f"- {choice.label}{' (recommended)' if choice.recommended else ''}: "
        f"{on_one_line(f'{choice.outcome} {choice.reason if choice.recommended else ""}')}"
        for choice in brief.choices
    ]
    context = [
        f"{label}: {text}"
        for label, text in (
            ("You do", brief.you_do),
            ("By when", brief.due),
            ("What I checked", brief.checked),
            ("What changed", brief.replaces_why),
        )
        if text
    ]
    return "\n".join([f"Q{number}: {brief.subject}", brief.why, *choices, f"The catch: {brief.senior}", *context])


def read() -> int:
    mine = questions()
    for_the_seat = [described(question) for question in mine if question.waits_for_the_seat]
    for_chris = [question for question in mine if question.waits_for_chris]
    answered_here = [
        described(question) for question in mine if question.is_answered_in_the_terminal and not question.waits_for_the_seat
    ]
    if for_the_seat:
        say("\n".join(["FOR YOU, until you reply on it with what you did or your answer:", *for_the_seat]))
    if for_chris:
        first, *later = for_chris
        say(f"FOR CHRIS, the one to bring him now unless he already has it:\n{put_to_chris(first.id, first)}")
        say("\n".join(["WAITING THEIR TURN:", *map(described, later)]) if later else "No other question waits for him.")
    if answered_here:
        say("\n".join(["DONE, and still open in Launchplane:", *answered_here]))
    if not for_the_seat and not for_chris:
        say("No question of this seat waits for anyone.")
    return DONE


def read_for_look() -> int:
    try:
        mine = questions()
        lines = [on_one_line(described(question)) for question in mine if question.waits_for_the_seat]
        say(json.dumps({"lines": lines, "for_chris": [question.id for question in mine if question.waits_for_chris]}))
    except NoLoginError:
        say(json.dumps({"no_login": True}))
    except NoAnswerError as error:
        say(json.dumps({"unknown": f"Launchplane was asked for this seat's questions, but {error}"}))
    return DONE


def text_in(file: str) -> str:
    try:
        return (sys.stdin.read() if file == "-" else Path(file).read_text()).rstrip("\n")
    except (OSError, UnicodeDecodeError) as error:
        message = (
            f"{file!r} could not be read as a file ({type(error).__name__}), and nothing was sent. Write the text to a file and "
            "give the file's path, or give - and the text on standard input."
        )
        raise RefusedError(message) from error


def looked_for[T](look: Callable[[], T | None], lost: NoAnswerError) -> T:
    for seconds in SECONDS_BEFORE_EACH_LOOK_FOR_A_LOST_ONE:
        time.sleep(seconds)
        try:
            if seen := look():
                return seen
        except NoAnswerError:
            continue
    message = (
        f"{lost}. Nothing shows that it arrived. Run the same command again in a minute: it looks first and sends nothing twice"
    )
    raise NoAnswerError(message) from lost


def form() -> str:
    fields = called(dict[str, FormField], "question", "fields_get")
    return "\n".join(
        f"  {name} ({field.type}{', required' if field.required else ''}): {field.help or field.string}"
        for name, field in fields.items()
        if not field.readonly and not field.type.endswith("2many")
    )


def filed(question: dict[str, Any], subject: str) -> int:
    try:
        return called(list[int], "question", "create", vals_list=[question])[0]
    except RefusedError as error:
        message = f"{error}\nThe fields, as Launchplane describes them:\n{form()}"
        raise RefusedError(message) from error
    except NoAnswerError as lost:
        return looked_for(lambda: unfinished_with_subject(subject, questions()), lost).id


def ask(file: str | None) -> int:
    if file is None:
        say(f"Give a file with one question, a JSON object with these fields:\n{form()}")
        return DONE
    try:
        question = TypeAdapter(dict[str, Any]).validate_json(text_in(file))
    except ValidationError as error:
        message = f"{file} does not hold one question as a JSON object. Run ask without a file to see its fields."
        raise RefusedError(message) from error
    subject, mine = str(question.get("subject") or ""), questions()
    if already := unfinished_with_subject(subject, mine):
        say(f"Q{already.id}\nIt was already asked, so nothing was filed now. To add something, reply on it.\n{described(already)}")
        return DONE
    number = filed(question, subject)
    first = next(
        (
            other
            for other in mine
            if other.waits_for_chris or (other.conversation_unknown and other.waiting_on != "answered" and not other.answer)
        ),
        None,
    )
    if first:
        say(
            f"Q{number}\nFiled. It waits its turn behind Q{first.id}, so tell Chris only that another question waits, not what it "
            f"is about. Bring it once Q{first.id} is answered, or with it when the two belong together; `read` then has its text."
        )
    else:
        say(
            f"Q{number}\nFiled. If you have another question for him, file it now too. Put this one to Chris in the terminal, "
            "whole, as the only question in your answer:"
        )
        say(put_to_chris(number, Brief.model_validate(question)))
    return DONE


def what_the_reply_may_have_missed(before: Question, now: Question) -> str:
    last_report = max(before.reports, default=0)
    answers, words = since(last_report, now.answers), since(last_report, now.words)
    stands = ["His answer as it stands:", indented(now.answer)] if now.answer else []
    changed = [
        "He changed it since your last message. Before that it was:",
        *[indented(answer) for answer in answers[-2:-1]],
        f"If you acted on that one, act on his answer as it stands and reply again: reply Q{now.id} FILE",
    ]
    wrote = ["He also wrote since your last message:", *[indented(text) for text in words]]
    retracted = since(last_report, now.retractions)
    return "\n".join([*stands, *retracted, *(changed if len(answers) > 1 else []), *(wrote if words else [])])


def numbered(number: int, mine: list[Question]) -> Question:
    for question in mine:
        if question.id == number:
            if question.conversation_unknown:
                raise NoAnswerError(described(question))
            return question
    message = f"Q{number} is not a question this seat has asked, or it was withdrawn."
    raise RefusedError(message)


def next_to_bring(mine: list[Question], *, after: int) -> str:
    first = next((question for question in mine if question.waits_for_chris), None)
    if first is None or first.id == after:
        return ""
    return f"The next question, for your message to Chris now unless he already has it, whole:\n{put_to_chris(first.id, first)}"


def reply(number: int, words: str, *, said: bool) -> int:

    def stands_on(question: Question, since_message: int) -> bool:
        texts = since(since_message - 1, question.said if said else question.reports)
        return any(sent.split() == words.split() for sent in texts)

    before = numbered(number, questions())
    next_message = max(before.message_ids, default=0) + 1
    if not stands_on(before, before.last_from_chris):
        body = f"{SAID_IN_THE_TERMINAL}\n{words}" if said else words
        try:
            called(object, "question", "message_post", ids=[number], body=body, message_type="comment")
        except NoAnswerError as lost:
            looked_for(lambda: stands_on(numbered(number, questions()), next_message), lost)
    say(f"It is on Q{number}.")
    if said:
        shows = "the answer he pressed until he changes it" if before.waiting_on == "answered" else "it open until he presses it"
        say(
            f"His words count at once: act on them, then report in your own words with reply Q{number} FILE, without --said. "
            f"Launchplane shows {shows} there, or until its chat can record what he types."
        )
    try:
        mine = questions()
        told = [what_the_reply_may_have_missed(before, numbered(number, mine)), "" if said else next_to_bring(mine, after=number)]
    except NoAnswerError as error:
        told = [f"What waits now could not be read: {error}. Run read before you go on."]
    for text in filter(None, told):
        say(text)
    return DONE


def close_with_his_words(number: int, words: str, reading: str) -> int:
    def is_closed() -> bool:
        return on_one_line(numbered(number, questions()).answer or "") == reading

    if stands := numbered(number, questions()).answer:
        say(f"Q{number} already has an answer: {on_one_line(stands)}. His words are kept beside it, and may change it:")
        return reply(number, words, said=True)
    try:
        called(object, "decision", "create", vals_list=[{"question_id": number, "reading": reading, "words": words}])
    except RefusedError as refusal:
        say(f"REFUSED: {refusal}\nQ{number} is NOT closed in Launchplane. His words are kept on it instead:")
        return reply(number, words, said=True)
    except NoAnswerError as lost:
        looked_for(is_closed, lost)
    say(
        f"Q{number} is closed in Launchplane: {reading}\nHis own words stand below it. Act on them, then report in your own words "
        f"with reply Q{number} FILE."
    )
    return DONE


def reply_as_given(given: argparse.Namespace) -> int:
    words, sentence = text_in(given.file), on_one_line(given.answer or "")
    return (
        close_with_his_words(given.number, words, sentence)
        if given.said and sentence
        else reply(given.number, words, said=given.said)
    )


def take_back(number: int, why: str, mine: list[Question]) -> None:
    waiting = next((question for question in mine if question.id == number and question.waits_for_the_seat), None)
    if waiting:
        if waiting.conversation_unknown:
            raise RefusedError(described(waiting))
        message = (
            f"Chris's words on Q{number} still wait for you. Act on them and say so with reply Q{number} FILE, then withdraw it."
        )
        raise RefusedError(message)
    if any(question.id == number and question.is_answered_in_the_terminal for question in mine):
        message = (
            f"Chris answered Q{number} in the terminal, and withdrawn it would look as if he never had. Close it with his words: "
            f'reply Q{number} FILE --said --answer "what he decided, in one sentence".'
        )
        raise RefusedError(message)
    called(bool, "question", "withdraw", ids=[number], reason=why)


def withdraw(number: int, file: str) -> int:
    why, mine = text_in(file), questions()
    take_back(number, why, mine)
    say(f"Q{number} is withdrawn, with your reason on it. Chris is no longer asked.")
    if following := next_to_bring([question for question in mine if question.id != number], after=number):
        say(following)
    return DONE


def question_number(given: str) -> int:
    digits = given.upper().removeprefix("Q")
    if not digits.isdigit():
        message = f"{given!r} is not a question's number, such as Q14"
        raise argparse.ArgumentTypeError(message)
    return int(digits)


def arguments_given(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="questions.py", description="Ask Chris in Launchplane, and read what he answered.")
    calls = parser.add_subparsers(dest="call", required=True)
    asking = calls.add_parser("ask", help="file one question and get its number; without a file, say what a question holds")
    asking.add_argument("file", nargs="?", help="one question as a JSON object, or - for standard input")
    reading = calls.add_parser("read", help="this seat's questions that wait for the seat or for Chris")
    reading.add_argument("--for-look", action="store_true", help="short, as JSON, for look.py")
    replying = calls.add_parser("reply", help="say on a question what you did, answer him, or keep what he said")
    replying.add_argument("number", type=question_number, help="the question's number, such as Q14")
    replying.add_argument("file", help="a file with the text, or - for standard input")
    replying.add_argument("--said", action="store_true", help="the text is what Chris said in the terminal, word for word")
    replying.add_argument(
        "--answer",
        metavar="SENTENCE",
        help="with --said: close the question with what he decided, in one sentence that stands alone",
    )
    withdrawing = calls.add_parser("withdraw", help="take back a question that no longer needs an answer, or ask it anew")
    withdrawing.add_argument("number", type=question_number, help="the question's number, such as Q14")
    withdrawing.add_argument("file", help="a file that says why in plain words, or - for standard input")
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> int:
    given = arguments_given(arguments)
    try:
        if given.call == "ask":
            return ask(given.file)
        if given.call == "reply":
            return reply_as_given(given)
        if given.call == "withdraw":
            return withdraw(given.number, given.file)
        return read_for_look() if given.for_look else read()
    except RefusedError as error:
        say(f"REFUSED: {error}")
        return REFUSED
    except NoLoginError as error:
        say(f"NO LOGIN: {error}.\n{WITHOUT_A_LOGIN}")
    except NoAnswerError as error:
        say(f"NO ANSWER from Launchplane: {error}.")
    return NO_ANSWER


if __name__ == "__main__":
    sys.exit(main())

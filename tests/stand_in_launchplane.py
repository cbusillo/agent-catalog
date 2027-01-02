import http.server
import json
import re
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

HELP: Final = {"subject": "The decision in one plain sentence.", "why": "Why this needs deciding."}
FIELDS: Final[dict[str, Any]] = {
    "id": {"type": "integer", "string": "ID", "readonly": True},
    "subject": {"type": "char", "string": "Question", "required": True, "readonly": False, "help": HELP["subject"]},
    "why": {"type": "text", "string": "Why it matters", "required": True, "readonly": False, "help": HELP["why"]},
    "choices": {
        "type": "json",
        "string": "Choices",
        "required": True,
        "readonly": False,
        "help": 'Two to four choices, each {"label": short button name, "outcome": what happens if he picks it, including any '
        'lasting cost, "recommended": true on exactly one, "reason": why, on the recommended one}.',
    },
    "senior": {
        "type": "text",
        "string": "A senior developer would say",
        "required": True,
        "readonly": False,
        "help": "The catch, the risk or what they would do differently. It must add something.",
    },
    "you_do": {"type": "text", "string": "You do", "readonly": False, "help": "Only when there is more to do than answer."},
    "due": {"type": "date", "string": "By when", "readonly": False, "help": "Only when there is a real date."},
    "checked": {"type": "char", "string": "What I checked", "readonly": False, "help": "One line on what the seat checked."},
    "product_id": {"type": "many2one", "string": "Product", "readonly": False, "help": "A seat can send the product's name."},
    "step": {
        "type": "char",
        "string": "Step",
        "readonly": False,
        "help": "Only when no product fits: a short name for the piece of work this belongs to. "
        "Send a product or a step, never both.",
    },
    "replaces_id": {"type": "many2one", "string": "Replaces", "readonly": False, "help": "Its id from GET /decisions."},
    "replaces_why": {"type": "text", "string": "What changed", "readonly": False, "help": "With replaces_id: what changed."},
    "message_ids": {"type": "one2many", "string": "Messages", "readonly": False},
}
type Answer = tuple[int, Any]


def problems_of(question: dict[str, Any]) -> list[str]:
    choices: list[dict[str, Any]] = question.get("choices") or []
    found = [f"{name} is required." for name in ("subject", "why", "senior") if not question.get(name)]
    if len(choices) not in range(2, 5):
        found.append(f"choices has {len(choices)}; give two to four.")
    if sum(bool(choice.get("recommended")) for choice in choices) != 1:
        found.append("Mark exactly one choice recommended.")
    if any(choice.get("recommended") and not choice.get("reason") for choice in choices):
        found.append("The recommended choice needs a reason.")
    if bool(question.get("product_id")) == bool(question.get("step")):
        found.append("Link the question to one product or one step.")
    return found


@dataclass
class Launchplane:
    key: str
    address: str = ""
    refuses_with: Answer | None = None
    loses_answers_to: set[str] = field(default_factory=set[str])
    rows: dict[int, dict[str, Any]] = field(default_factory=dict[int, dict[str, Any]])
    decided: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    posts: list[tuple[int, str]] = field(default_factory=list[tuple[int, str]])
    typed: list[str] = field(default_factory=list[str])
    calls: list[tuple[str, Any]] = field(default_factory=list[tuple[str, Any]])
    newest_message: int = 100
    record: Path | None = None

    def next_line(self, number: int, author: str, kind: str, text: str, **more: object) -> int:
        self.newest_message += 1
        line = {"id": self.newest_message, "from": author, "kind": kind, "text": text, "at": "2026-12-30T17:05:00+00:00"}
        self.rows[number]["lines"].append(line | more)
        return self.newest_message

    def asks(self, subject: str, **more: object) -> int:
        choices = [
            {"label": "Keep", "outcome": "Nothing changes.", "recommended": True, "reason": "It works."},
            {"label": "Drop", "outcome": "It is gone for good.", "recommended": False},
        ]
        return self.create([{"subject": subject, "why": "It matters.", "senior": "Mind.", "choices": choices} | more])[0]

    def create(self, questions: list[dict[str, Any]]) -> list[int]:
        made: list[int] = []
        for question in questions:
            number = len(self.rows) + 14
            state: dict[str, Any] = {
                "mine": True,
                "waiting_on": "you",
                "since": "2026-12-30 17:05:00",
                "create_date": f"{datetime.now(UTC):%Y-%m-%d %H:%M:%S}",
                "answer": False,
                "current_id": False,
                "lines": [],
            }
            context = dict.fromkeys(("you_do", "due", "checked", "replaces_why"), False)
            self.rows[number] = context | question | {"id": number} | state
            made.append(number)
        return made

    def proposes(self, number: int, reading: str) -> int:
        return self.next_line(number, "launchplane", "reading", f"I took that as: {reading}")

    def chris_presses(self, number: int, answer: str) -> None:
        self.decide(number, answer, f"Answered: {answer}")

    def decide(self, number: int, answer: str, told: str) -> None:
        decision = len(self.decided) + 1
        self.next_line(number, "launchplane", "answer", told, decision_id=decision)
        self.decided.append({"id": decision, "question_id": [number, "a question"], "reading": answer})
        self.rows[number] |= {"waiting_on": "answered", "answer": answer, "current_id": [decision, answer]}

    def chris_types(self, number: int, answer: str) -> None:
        if self.rows[number]["current_id"]:
            self.next_line(
                number, "launchplane", "note", f"Written in Sam's chat: {answer}. It didn't count: it already has an answer."
            )
        else:
            self.decide(number, answer, f"Answered in the chat: {answer}")

    def chris_retracts(self, number: int) -> None:
        self.next_line(number, "launchplane", "retraction", f"Retracted: {self.rows[number]['answer']}")
        self.rows[number] |= {"waiting_on": "you", "answer": False, "current_id": False}

    def chris_writes(self, number: int, text: str) -> None:
        self.next_line(number, "director", "message", text)
        self.rows[number]["waiting_on"] = "seat"

    def file(self, questions: list[dict[str, Any]]) -> Answer:
        problems = [problem for question in questions for problem in problems_of(question)]
        refusal = {"message": "Fix this question before asking:\n- " + "\n- ".join(problems)}
        return (422, refusal) if problems else (200, self.create(questions))

    def close(self, decided: dict[str, Any]) -> Answer:
        number = decided["question_id"]
        question = self.rows[number]
        if ("replaces" in decided) != bool(question.get("older_id")) or type(decided.get("replaces", False)) is not bool:
            return 422, {"message": "Send replaces, true or false, only when the question names an older decision."}
        if question["current_id"]:
            return 422, {"message": "Nothing counted: it already has an answer."}
        lines: list[dict[str, Any]] = question["lines"]
        latest = next((line for line in reversed(lines) if line["from"] == "director" or line["kind"] == "retraction"), None)
        on_the_page = latest is not None and latest["from"] == "director" and decided["words"] in latest["text"]
        if not on_the_page and not any(decided["words"] in line for line in self.typed):
            return 422, {
                "message": "Nothing counted: the Director wrote no line with these words in your chat "
                "since the question last changed. Copy the words exactly."
            }
        self.decide(number, decided["reading"], f"Answered. In the seat's words: {decided['reading']}")
        return 200, [len(self.decided)]

    def post(self, number: int, body: str) -> int:
        message = self.next_line(number, "seat", "message", as_odoo_gives_it_back(body))
        self.posts.append((number, body))
        self.rows[number]["waiting_on"] = "answered" if self.rows[number]["current_id"] else "you"
        return message

    def withdraw(self, number: int, reason: str) -> Answer:
        question = self.rows[number]
        if question["current_id"]:
            return 422, {"message": "This question already has an answer, so it cannot be withdrawn."}
        if question["waiting_on"] != "withdrawn":
            self.next_line(number, "launchplane", "withdrawal", f"Withdrawn: {reason}")
        question["waiting_on"] = "withdrawn"
        return 200, True

    def answer_to(self, path: str, body: dict[str, Any]) -> Answer:
        tables = {"question": list(self.rows.values()), "decision": self.decided}
        model, _, method = path.removeprefix("/json/2/launchplane.").partition("/")
        match method:
            case "fields_get":
                return 200, FIELDS
            case "create":
                return self.close(body["vals_list"][0]) if model == "decision" else self.file(body["vals_list"])
            case "message_post":
                return 200, self.post(body["ids"][0], body["body"])
            case "withdraw":
                return self.withdraw(body["ids"][0], body["reason"])
            case "search_read":
                rows = [row for row in tables[model] if all(holds(row, *clause) for clause in body["domain"])]
                rows.sort(key=lambda row: int(row["id"]), reverse=body.get("order") != "id")
                return 200, [{name: row.get(name) or False for name in ("id", *body["fields"])} for row in rows]
            case _:
                return 404, {"error": "Seats cannot do that here."}


def as_odoo_gives_it_back(text: str) -> str:
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


def holds(row: dict[str, Any], name: str, sign: str, wanted: object) -> bool:
    value = row[name][0] if isinstance(row[name], list) else row[name]
    # noinspection PyUnnecessaryCast
    return {"=": value == wanted, "!=": value != wanted, "in": isinstance(wanted, list) and value in cast(list[object], wanted)}[
        sign
    ]


@contextmanager
def running(key: str, record: Path | None = None) -> Generator[Launchplane]:
    stand_in = Launchplane(key, record=record)

    def give(request: http.server.BaseHTTPRequestHandler, status: int, answer: object) -> None:
        said = json.dumps(answer).encode()
        request.send_response(status)
        request.send_header("Content-Length", str(len(said)))
        request.end_headers()
        request.wfile.write(said)

    def answer_a_call(request: http.server.BaseHTTPRequestHandler) -> None:
        body = json.loads(request.rfile.read(int(request.headers["Content-Length"])))
        stand_in.calls.append((request.path, body))
        if request.headers["Authorization"] != f"Bearer {stand_in.key}":
            give(request, 401, {"error": "Use a current Seat key."})
            return
        status, answer = stand_in.refuses_with or stand_in.answer_to(request.path, body)
        if stand_in.record:
            with stand_in.record.open("a") as file:
                file.write(json.dumps({"path": request.path, "body": body, "status": status, "answer": answer}) + "\n")
        if request.path.rpartition("/")[2] in stand_in.loses_answers_to:
            request.close_connection = True
            return
        give(request, status, answer)

    def say_nothing(*_: object) -> None:
        pass

    base = http.server.BaseHTTPRequestHandler
    handler = type("Handler", (base,), {"do_POST": answer_a_call, "log_message": say_nothing})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    stand_in.address = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield stand_in
    finally:
        server.shutdown()
        server.server_close()

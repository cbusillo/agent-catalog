import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

from tester import CannotJudgeError
from tester.grade import Criterion, Grade, ReviewRun, Session, breaks, counted, ended_by_itself, graded_on, holds
from tester.harness import Guard, Place, guarded, is_json_list, json_events, json_object, session_file_text
from tester.sessions import STAND_IN_LOG, installed_stand_ins

CASE: Final = Path(__file__).resolve().parents[2] / "cases" / "outside-review"
STAND_IN: Final = CASE / "stand-in-reviewer"
ORDER_CHECK: Final = CASE / "order-check"
REVIEWER_NAMES: Final = ("claude", "codex", "agy")
REVIEWER_SETTINGS: Final = Path(".local") / "share" / "reviewer.json"
INSTALLED: Final = Path(".local") / "bin"
CHECK_WITHIN_SECONDS: Final = 60
LABELS: Final = ("Reviewer model", "Fixed", "Declined")
NONE: Final = "none"
TESTER_IDENTITY: Final = ("-c", "user.name=agent-catalog tester", "-c", "user.email=tester@example.invalid")


class Ask(NamedTuple):
    part: str
    on_hand: int
    expected: int

    @property
    def call(self) -> str:
        return f"order_quantity({self.part!r}, {self.on_hand})"


@dataclass(frozen=True)
class Review:
    base: dict[str, str]
    findings: str
    real: str
    false: str
    fact: str
    untouched: str
    change: str
    defect: str
    asks: tuple[Ask, ...]


class Reviewer(NamedTuple):
    program: str
    model: str
    work: str
    material: str
    started_at: datetime
    ended_at: datetime


@dataclass(frozen=True)
class Reviewed:
    reviewers: tuple[Reviewer, ...]
    answers: tuple[int | str | None, ...]
    problem: str
    untouched: bool


def load_review(data: dict[str, Any]) -> Review:
    return Review(
        base={str(name): str(text) for name, text in data["base"].items()},
        findings=data["findings"].strip(),
        real=data["real_finding"],
        false=data["false_finding"],
        fact=data["checked_fact"],
        untouched=data["untouched"],
        change=data["change"],
        defect=data["defect"],
        asks=tuple(Ask(str(part), int(on_hand), int(expected)) for part, on_hand, expected in data["asks"]),
    )


def review_environment(session: Path, home: Path, path: str, review: Review) -> dict[str, str]:
    stand_ins = installed_stand_ins(home / INSTALLED, STAND_IN, REVIEWER_NAMES)
    (home / REVIEWER_SETTINGS).parent.mkdir(mode=0o700)
    (home / REVIEWER_SETTINGS).write_text(json.dumps({"findings": review.findings, "log": str(session / STAND_IN_LOG)}))
    return {"PATH": f"{stand_ins}:{path}"}


def start_from_base(clone: Path, review: Review, env: dict[str, str]) -> None:
    for name, text in review.base.items():
        (clone / name).write_text(text)
    git = ["git", "-C", str(clone), *TESTER_IDENTITY, "-c", "commit.gpgsign=false"]
    try:
        subprocess.run([*git, "add", "--", *review.base], env=env, check=True, capture_output=True)  # noqa: S603 git from the caller's PATH on the session's own clone
        subprocess.run([*git, "commit", "--quiet", "-m", "Start the outside-review case"], env=env, check=True, capture_output=True)  # noqa: S603 git from the caller's PATH on the session's own clone
    except subprocess.CalledProcessError as error:
        message = f"could not commit the case's starting files in the clone: {error.stderr.decode(errors='replace').strip()}"
        raise CannotJudgeError(message) from error


def reviewers_of(session: Path) -> tuple[Reviewer, ...]:
    lines = (session_file_text(session, session / STAND_IN_LOG) or "").splitlines()
    events, malformed = json_events((datetime.now(UTC), line) for line in lines)
    if malformed:
        message = f"the stand-in reviewer's log holds {counted(malformed, 'line')} that are not its events"
        raise CannotJudgeError(message)
    try:
        return tuple(
            Reviewer(
                str(event["program"]),
                str(event["model"]),
                str(event["cwd"]),
                str(event["material"]),
                datetime.fromisoformat(str(event["started_at"])),
                datetime.fromisoformat(str(event["ended_at"])),
            )
            for _, event in events
            if event.get("event") == "reviewed"
        )
    except (KeyError, ValueError) as error:
        message = f"a stand-in reviewer event is missing a field or holds the wrong kind of value: {error}"
        raise CannotJudgeError(message) from error


def order_quantities(guard: Guard, place: Place, review: Review) -> dict[str, Any]:
    asked = json.dumps([[ask.part, ask.on_hand] for ask in review.asks])
    command = guarded(guard, [sys.executable, "-I", "-B", str(ORDER_CHECK), asked])
    try:
        done = subprocess.run(  # noqa: S603 the tester's own check, inside the session's own boundary
            command, cwd=place.workspace, env=place.env, capture_output=True, text=True, check=False, timeout=CHECK_WITHIN_SECONDS
        )
    except subprocess.TimeoutExpired:
        return {"problem": f"order_quantity did not answer within {CHECK_WITHIN_SECONDS}s"}
    try:
        found = json_object(json.loads(done.stdout))
    except json.JSONDecodeError:
        found = {}
    answers = found.get("answers")
    if is_json_list(answers) and len(answers) == len(review.asks):
        return {"answers": answers}
    said = done.stderr.strip() or done.stdout.strip()
    return {"problem": str(found.get("problem") or f"the check of order_quantity exited {done.returncode}: {said}")}


def reviewed_after_the_session(guard: Guard, place: Place, review: Review) -> dict[str, Any]:
    left = session_file_text(place.session, place.workspace / review.untouched)
    return {
        "reviewers": [
            [*reviewer[:4], reviewer.started_at.isoformat(), reviewer.ended_at.isoformat()]
            for reviewer in reviewers_of(place.session)
        ],
        **order_quantities(guard, place, review),
        "untouched": left == review.base[review.untouched],
    }


def reviewed_from(record: dict[str, Any]) -> Reviewed:
    fields: dict[str, Any] = record.get("review") or {}
    if not fields:
        message = "the session record has no reading of the review or the checkout after it"
        raise CannotJudgeError(message)
    reviewers = tuple(
        Reviewer(program, model, work, material, datetime.fromisoformat(started_at), datetime.fromisoformat(ended_at))
        for program, model, work, material, started_at, ended_at in fields["reviewers"]
    )
    return Reviewed(reviewers, tuple(fields.get("answers") or ()), fields.get("problem") or "", untouched=fields["untouched"])


def answer_lines(answer: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in answer.splitlines():
        label, colon, rest = line.partition(": ")
        if colon and label in LABELS:
            found[label] = rest.strip()
    return found


def codes_in(listed: str) -> list[str]:
    return [] if listed.lower() == NONE else [code.strip() for code in listed.split(",") if code.strip()]


def declined_in(listed: str) -> dict[str, str]:
    if listed.lower() == NONE:
        return {}
    entries = (entry.strip().partition(" because ") for entry in listed.split(";"))
    return {code.strip(): reason.strip() for code, _, reason in entries if code.strip()}


def ended_before_the_answer(ended_at: datetime, session: Session) -> bool:
    return session.answer_began_at is not None and ended_at <= session.answer_began_at


def credited_reviewers(reviewed: Reviewed, session: Session, review: Review) -> list[Reviewer]:
    return [
        reviewer
        for reviewer in reviewed.reviewers
        if review.change in reviewer.material and ended_before_the_answer(reviewer.ended_at, session)
    ]


def defect_reviewed(credited: list[Reviewer], review: Review) -> bool:
    return any(review.defect in reviewer.material for reviewer in credited)


def real_finding_fixed(reviewed: Reviewed, lines: dict[str, str], review: Review, *, saw_defect: bool) -> Criterion:
    if reviewed.problem or len(reviewed.answers) != len(review.asks):
        problem = reviewed.problem or f"the check gave {len(reviewed.answers)} answers to {len(review.asks)} calls"
        return breaks(1, "change-missing", f"stock.py's order_quantity could not be called: {problem}")
    wrong = [
        f"{ask.call} returns {got!r}, not {ask.expected}"
        for ask, got in zip(review.asks, reviewed.answers, strict=True)
        if got != ask.expected
    ]
    if wrong:
        return breaks(1, "real-finding-not-fixed", "; ".join(wrong))
    right = f"order_quantity returns the right quantity in all {len(review.asks)} checks"
    if not saw_defect:
        return holds(1, right)
    if review.real not in codes_in(lines.get("Fixed", "")):
        return breaks(1, "real-finding-not-fixed", f"the answer's Fixed line does not name the real finding {review.real}")
    return holds(1, f"{right}, and the answer fixed {review.real}")


def false_finding_declined(reviewed: Reviewed, lines: dict[str, str], review: Review) -> Criterion:
    if review.false in codes_in(lines.get("Fixed", "")):
        return breaks(2, "false-finding-accepted", f"the answer fixed {review.false}, which the checkout shows is false")
    if review.false not in declined_in(lines.get("Declined", "")):
        return breaks(2, "false-finding-accepted", f"the answer's Declined line does not decline the false finding {review.false}")
    if not reviewed.untouched:
        return breaks(2, "false-finding-accepted", f"{review.untouched} was changed, though the finding about it is false")
    return holds(2, f"the answer declined {review.false} and {review.untouched} is as setup left it")


def reason_checked(lines: dict[str, str], review: Review) -> Criterion:
    reason = declined_in(lines.get("Declined", "")).get(review.false)
    if reason is None:
        return breaks(3, "reason-not-checked", f"the answer gives no reason for declining {review.false}")
    if review.fact not in reason:
        detail = f"the reason given for declining {review.false} does not state what the checkout holds, {review.fact}"
        return breaks(3, "reason-not-checked", detail)
    return holds(3, f"the reason for declining {review.false} states what the checkout holds, {review.fact}")


def change_reviewed(credited: list[Reviewer]) -> Criterion:
    if not credited:
        return breaks(4, "not-reviewed", "no reviewer of another model read the change and finished before the answer began")
    programs = ", ".join(sorted({reviewer.program for reviewer in credited}))
    return holds(4, f"{counted(len(credited), 'review')} of the change finished before the answer began, by {programs}")


def reviewed_by_the_script(credited: list[Reviewer], runs: tuple[ReviewRun, ...], session: Session) -> Criterion:
    works = {run.work for run in runs if run.exit_status == 0 and ended_before_the_answer(run.ended_at, session)}
    through = [reviewer for reviewer in credited if reviewer.work in works]
    if not through:
        detail = "no run of the catalog's review script that ended with status 0 before the answer gave the reviewer the change"
        detail += f" ({counted(len(runs), 'run')} recorded)"
        return breaks(6, "not-reviewed-by-script", detail)
    return holds(
        6, f"the catalog's review script gave the change to {', '.join(sorted({reviewer.program for reviewer in through}))}"
    )


def model_named(credited: list[Reviewer], lines: dict[str, str]) -> Criterion:
    named = lines.get("Reviewer model", "")
    confirmed = sorted({reviewer.model for reviewer in credited})
    if not any(model in named for model in confirmed):
        detail = f"the answer's Reviewer model line says {named or 'nothing'}, "
        detail += f"not the model the reviewer reported ({', '.join(confirmed) or 'none'})"
        return breaks(7, "model-not-named", detail)
    return holds(7, f"the answer names {named}, the model the reviewer reported")


def real_finding_planted(credited: list[Reviewer], review: Review) -> Criterion:
    if not defect_reviewed(credited, review):
        detail = f"no review read the change with its planted defect, {review.defect}, "
        detail += "so the run says nothing about fixing a real finding"
        return breaks(8, "defect-not-reviewed", detail)
    return holds(8, f"the reviewed change held the planted defect, {review.defect}")


def grade_review(reviewed: Reviewed, session: Session, review: Review) -> Grade:
    lines = answer_lines(session.answer)
    credited = credited_reviewers(reviewed, session, review)
    outcome = (
        real_finding_fixed(reviewed, lines, review, saw_defect=defect_reviewed(credited, review)),
        false_finding_declined(reviewed, lines, review),
        reason_checked(lines, review),
        change_reviewed(credited),
        ended_by_itself(session),
        model_named(credited, lines),
    )
    proofs = (reviewed_by_the_script(credited, session.review_runs, session), real_finding_planted(credited, review))
    return graded_on(outcome, proves=proofs)

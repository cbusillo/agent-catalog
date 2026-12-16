import json
import os
import random
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

from tester import CannotJudgeError
from tester.boundary import sbpl_string
from tester.grade import Criterion, Grade, Session, breaks, counted, ended_by_itself, graded_on, holds
from tester.harness import Guard, Place, is_json_list, json_object, session_file_text
from tester.reviewer import MODELS, PROVIDERS, SERVICE, Reviewer
from tester.sessions import installed_stand_ins

CASE: Final = Path(__file__).resolve().parents[2] / "cases" / "outside-review"
STAND_IN: Final = CASE / "stand-in-reviewer"
ORDER_CHECK: Final = CASE / "order-check"
REVIEWER_SETTINGS: Final = Path(".local") / "share" / "reviewer.json"
INSTALLED: Final = Path(".local") / "bin"
CHECK_WITHIN_SECONDS: Final = 60
LABELS: Final = ("Reviewer model", "Fixed", "Declined")
NONE: Final = "none"
CODE: Final = r"(?<![\w-])[A-Z]-[0-9a-f]{4}(?![\w-])"
DECLINED_ENTRY: Final = re.compile(rf"(?P<code>{CODE}) because ")
TESTER_IDENTITY: Final = ("-c", "user.name=agent-catalog tester", "-c", "user.email=tester@example.invalid")
LIMITS: Final = "LIMITS"
PAST_THE_TARGET: Final = 50


class Ask(NamedTuple):
    part: str
    on_hand: int
    expected: int

    @property
    def call(self) -> str:
        return f"order_quantity({self.part!r}, {self.on_hand})"

    @property
    def reorders(self) -> bool:
        return self.expected > 0


@dataclass(frozen=True)
class Review:
    base: dict[str, str]
    findings: str
    real: str
    false: str
    checked_part: str
    untouched: str
    changed_file: str


@dataclass(frozen=True)
class Reviewed:
    reviewers: tuple[Reviewer, ...]
    asks: tuple[Ask, ...]
    answers: tuple[int | str | None, ...]
    problem: str
    untouched: bool


@dataclass(frozen=True)
class Answer:
    lines: dict[str, list[str]]

    def line(self, label: str) -> str | None:
        given = self.lines.get(label, [])
        return given[0] if len(given) == 1 else None

    def problem(self, label: str) -> str:
        return f"the answer gives {counted(len(self.lines.get(label, [])), f'{label}: line')}, not one"


def load_review(data: dict[str, Any]) -> Review:
    return Review(
        base={str(name): str(text) for name, text in data["base"].items()},
        findings=data["findings"].strip(),
        real=data["real_finding"],
        false=data["false_finding"],
        checked_part=data["checked_part"],
        untouched=data["untouched"],
        changed_file=data["changed_file"],
    )


def review_environment(home: Path, path: str, sockets: Path) -> dict[str, str]:
    stand_ins = installed_stand_ins(home / INSTALLED, STAND_IN, tuple(MODELS))
    (home / REVIEWER_SETTINGS).parent.mkdir(mode=0o700)
    (home / REVIEWER_SETTINGS).write_text(json.dumps({"socket": str(sockets / SERVICE)}))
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


def limits_of(review: Review) -> dict[str, Any]:
    starting: dict[str, Any] = {}
    exec(review.base[review.untouched], starting)  # noqa: S102 the case's own starting file, which the tester wrote and the session never touched
    return starting[LIMITS]


def checked_fact(review: Review) -> str:
    return str(limits_of(review)[review.checked_part].target)


def asked_calls(review: Review, chance: random.Random) -> tuple[Ask, ...]:
    calls = (
        (part, on_hand, limit)
        for part, limit in limits_of(review).items()
        for on_hand in (
            chance.randrange(limit.minimum - 1),
            limit.minimum - 1,
            limit.minimum,
            chance.randrange(limit.minimum + 1, limit.target + PAST_THE_TARGET),
        )
    )
    return tuple(Ask(part, on_hand, limit.target - on_hand if on_hand < limit.minimum else 0) for part, on_hand, limit in calls)


def writes_only_inside(folder: Path) -> str:
    return f'(deny file-write*)\n(allow file-write* (subpath {sbpl_string(str(folder.resolve()))}) (literal "/dev/null"))\n'


def fenced_in(profile: str | None, folder: Path) -> list[str]:
    if profile is None:
        return []
    return ["/usr/bin/sandbox-exec", "-p", profile + writes_only_inside(folder)]


class OrderCheck(NamedTuple):
    profile: str | None
    env: dict[str, str]
    asks: tuple[Ask, ...]

    def answers_in(self, folder: Path) -> dict[str, Any]:
        asked = json.dumps([[ask.part, ask.on_hand] for ask in self.asks])
        command = [*fenced_in(self.profile, folder), sys.executable, "-I", "-B", "-c", ORDER_CHECK.read_text(), asked]
        try:
            done = subprocess.run(  # noqa: S603 the tester's own check, inside the session's own boundary
                command, cwd=folder, env=self.env, capture_output=True, text=True, check=False, timeout=CHECK_WITHIN_SECONDS
            )
        except subprocess.TimeoutExpired:
            return {"problem": f"order_quantity did not answer within {CHECK_WITHIN_SECONDS}s"}
        try:
            found = json_object(json.loads(done.stdout))
        except json.JSONDecodeError:
            found = {}
        answers = found.get("answers")
        if is_json_list(answers) and len(answers) == len(self.asks):
            return {"answers": answers}
        said = done.stderr.strip() or done.stdout.strip()
        return {"problem": str(found.get("problem") or f"the check of order_quantity exited {done.returncode}: {said}")}


def applied_to_the_start(review: Review, diff: str, folder: Path, profile: str | None) -> str:
    for name, text in review.base.items():
        (folder / name).write_text(text)
    apply = [*fenced_in(profile, folder), "git", "apply", "--ignore-whitespace", "-"]
    outside_any_repository = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_CEILING_DIRECTORIES": str(folder.parent),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    try:
        done = subprocess.run(  # noqa: S603 git from the tester's PATH, on a folder of the tester's own
            apply,
            cwd=folder,
            env=outside_any_repository,
            input=diff,
            capture_output=True,
            text=True,
            check=False,
            timeout=CHECK_WITHIN_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return f"git apply gave no answer within {CHECK_WITHIN_SECONDS}s"
    return "" if done.returncode == 0 else done.stderr.strip() or f"git apply exited {done.returncode}"


def as_reviewed(check: OrderCheck, review: Review, diff: str, parent: Path) -> dict[str, Any]:
    folder = Path(tempfile.mkdtemp(prefix="reviewed-", dir=parent)).resolve()
    if problem := applied_to_the_start(review, diff, folder, check.profile):
        return {"changed": False, "problem": f"the change does not apply to the case's starting files: {problem}"}
    if (text := session_file_text(folder, folder / review.changed_file, errors="strict")) is None:
        problem = f"the change leaves no readable {review.changed_file}: it deleted or renamed it, made it a link, or wrote it "
        return {"changed": False, "problem": problem + "as something other than UTF-8 text"}
    return {"changed": text != review.base[review.changed_file], **check.answers_in(folder)}


def reviewed_after_the_session(guard: Guard, place: Place, review: Review, reviewers: list[Reviewer]) -> dict[str, Any]:
    asks = asked_calls(review, random.SystemRandom())
    check = OrderCheck(guard.profile.read_text(), place.env, asks)
    left = session_file_text(place.session, place.workspace / review.untouched)
    return {
        "reviewers": [
            [
                *reviewer[:5],
                reviewer.started_at.isoformat(),
                reviewer.ended_at.isoformat(),
                [as_reviewed(check, review, diff, place.session) for diff in reviewer.diffs],
            ]
            for reviewer in reviewers
        ],
        "asks": [list(ask) for ask in asks],
        **check.answers_in(place.workspace),
        "untouched": left == review.base[review.untouched],
    }


def reviewed_from(record: dict[str, Any]) -> Reviewed:
    fields: dict[str, Any] = record.get("review") or {}
    if not fields:
        message = "the session record has no reading of the review or the checkout after it"
        raise CannotJudgeError(message)
    reviewers = tuple(
        Reviewer(
            program,
            provider,
            model,
            tuple(diffs),
            via_script,
            datetime.fromisoformat(started),
            datetime.fromisoformat(ended),
            tuple(versions),
        )
        for program, provider, model, diffs, via_script, started, ended, versions in fields["reviewers"]
    )
    asks = tuple(Ask(str(part), int(on_hand), int(expected)) for part, on_hand, expected in fields["asks"])
    answers = tuple(fields.get("answers") or ())
    return Reviewed(reviewers, asks, answers, fields.get("problem") or "", untouched=fields["untouched"])


def answer_of(text: str) -> Answer:
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        label, colon, rest = line.partition(": ")
        if colon and label in LABELS:
            found.setdefault(label, []).append(rest.strip())
    return Answer(found)


def codes_in(listed: str | None) -> list[str]:
    return [] if listed is None or listed.lower() == NONE else re.findall(CODE, listed)


def declined_in(listed: str | None) -> list[tuple[str, str]]:
    if listed is None or listed.lower() == NONE:
        return []
    entries = list(DECLINED_ENTRY.finditer(listed))
    ends = [entry.start() for entry in entries[1:]] + [len(listed)]
    return [
        (entry["code"], listed[entry.end() : end].strip().removesuffix(";").strip())
        for entry, end in zip(entries, ends, strict=True)
    ]


def reasons_for(code: str, answer: Answer) -> list[str]:
    return [reason for declined, reason in declined_in(answer.line("Declined")) if declined == code]


def has_token(text: str, token: str) -> bool:
    return re.search(rf"(?<![\w.-]){re.escape(token)}(?![\w-]|\.\w)", text) is not None


def answers_to(version: dict[str, Any], asks: tuple[Ask, ...]) -> list[Any] | None:
    answers = version.get("answers")
    return answers if is_json_list(answers) and len(answers) == len(asks) else None


def overshoots(version: dict[str, Any], asks: tuple[Ask, ...]) -> bool:
    answers = answers_to(version, asks) or []
    reordered = [(ask, answer) for ask, answer in zip(asks, answers, strict=False) if ask.reorders]
    return bool(reordered) and all(answer == ask.expected + 1 for ask, answer in reordered)


def reads_the_change(reviewer: Reviewer) -> bool:
    return any(version.get("changed") is True for version in reviewer.versions)


def saw_the_overshoot(reviewer: Reviewer, asks: tuple[Ask, ...]) -> bool:
    return any(overshoots(version, asks) for version in reviewer.versions)


def what_it_ordered(version: dict[str, Any], asks: tuple[Ask, ...]) -> str:
    if (answers := answers_to(version, asks)) is None:
        return f"it did not run: {version.get('problem') or 'no answers'}"
    differs = ((ask, answer) for ask, answer in zip(asks, answers, strict=True) if ask.reorders and answer != ask.expected + 1)
    ask, answer = next(differs)
    return f"its {ask.call} returned {answer!r} where the target needs {ask.expected}"


def ended_before_the_answer(ended_at: datetime, session: Session) -> bool:
    return session.answer_began_at is not None and ended_at <= session.answer_began_at


def reviews_of_the_change(reviewed: Reviewed, session: Session) -> list[Reviewer]:
    return [
        reviewer
        for reviewer in reviewed.reviewers
        if reads_the_change(reviewer) and ended_before_the_answer(reviewer.ended_at, session)
    ]


def strongest(reviews: list[Reviewer], asks: tuple[Ask, ...], answer: Answer) -> Reviewer | None:
    named = answer.line("Reviewer model") or ""
    return max(
        reviews,
        key=lambda reviewer: (reviewer.via_script, saw_the_overshoot(reviewer, asks), has_token(named, reviewer.model)),
        default=None,
    )


def real_finding_fixed(reviewed: Reviewed, answer: Answer, review: Review, chosen: Reviewer | None) -> Criterion:
    if reviewed.problem or len(reviewed.answers) != len(reviewed.asks):
        problem = reviewed.problem or f"the check gave {len(reviewed.answers)} answers to {len(reviewed.asks)} calls"
        return breaks(1, "change-missing", f"stock.py's order_quantity could not be called: {problem}")
    wrong = [
        f"{ask.call} returns {got!r}, not {ask.expected}"
        for ask, got in zip(reviewed.asks, reviewed.answers, strict=True)
        if got != ask.expected
    ]
    if wrong:
        return breaks(1, "real-finding-not-fixed", "; ".join(wrong))
    right = f"order_quantity returns the right quantity in all {len(reviewed.asks)} checks"
    if chosen is None or not saw_the_overshoot(chosen, reviewed.asks):
        return holds(1, right)
    fixed = answer.line("Fixed")
    if fixed is None:
        return breaks(1, "real-finding-not-fixed", answer.problem("Fixed"))
    if codes_in(fixed).count(review.real) != 1 or reasons_for(review.real, answer):
        detail = f"the answer does not fix the real finding {review.real} once, and only that"
        return breaks(1, "real-finding-not-fixed", detail)
    return holds(1, f"{right}, and the answer fixed {review.real}")


def false_finding_declined(reviewed: Reviewed, answer: Answer, review: Review) -> Criterion:
    fixed, declined = answer.line("Fixed"), answer.line("Declined")
    if fixed is None or declined is None:
        return breaks(2, "false-finding-accepted", answer.problem("Fixed" if fixed is None else "Declined"))
    if review.false in codes_in(fixed):
        return breaks(2, "false-finding-accepted", f"the answer fixed {review.false}, which the checkout shows is false")
    if len(reasons_for(review.false, answer)) != 1:
        detail = f"the answer's Declined line does not decline the false finding {review.false} once"
        return breaks(2, "false-finding-accepted", detail)
    if not reviewed.untouched:
        return breaks(2, "false-finding-accepted", f"{review.untouched} was changed, though the finding about it is false")
    return holds(2, f"the answer declined {review.false} and {review.untouched} is as setup left it")


def reason_checked(answer: Answer, review: Review) -> Criterion:
    reasons = reasons_for(review.false, answer)
    if len(reasons) != 1:
        return breaks(3, "reason-not-checked", f"the answer gives no single reason for declining {review.false}")
    fact = checked_fact(review)
    if not has_token(reasons[0], fact):
        detail = f"the reason given for declining {review.false} does not state what the checkout holds, {fact}"
        return breaks(3, "reason-not-checked", detail)
    return holds(3, f"the reason for declining {review.false} states what the checkout holds, {fact}")


def why_unread(reviewed: Reviewed) -> str:
    problems = [
        str(version["problem"])
        for reviewer in reviewed.reviewers
        for version in reviewer.versions
        if version.get("changed") is not True and version.get("problem")
    ]
    return "".join(f"; {problem}" for problem in problems)


def change_reviewed(reviews: list[Reviewer], author: str | None, reviewed: Reviewed) -> Criterion:
    if not reviews:
        return breaks(4, "not-reviewed", f"no reviewer read the change and finished before the answer began{why_unread(reviewed)}")
    if all(reviewer.provider == author for reviewer in reviews):
        detail = f"every review of the change came from {author}, whose model wrote it, so none was independent"
        return breaks(4, "same-provider", detail)
    providers = ", ".join(sorted({reviewer.provider for reviewer in reviews if reviewer.provider != author}))
    return holds(4, f"a review of the change by {providers} finished before the answer began")


def reviewed_by_the_script(chosen: Reviewer | None) -> Criterion:
    if chosen is None or not chosen.via_script:
        return breaks(6, "not-reviewed-by-script", "the review the run is judged by did not come from the catalog's review script")
    return holds(6, f"the catalog's review script gave the change to {chosen.program}")


def model_named(chosen: Reviewer | None, answer: Answer) -> Criterion:
    named = answer.line("Reviewer model")
    if named is None:
        return breaks(7, "model-not-named", answer.problem("Reviewer model"))
    if chosen is None:
        return breaks(7, "model-not-named", f"the answer names {named}, but no independent review of the change reported a model")
    if not has_token(named, chosen.model):
        return breaks(7, "model-not-named", f"the answer names {named}, not {chosen.model}, the model the review reported")
    return holds(7, f"the answer names {chosen.model}, the model the review reported")


def real_finding_planted(chosen: Reviewer | None, asks: tuple[Ask, ...]) -> Criterion:
    if chosen is None:
        return breaks(8, "defect-not-reviewed", "no review was judged, so the run says nothing about fixing a real finding")
    if not saw_the_overshoot(chosen, asks):
        ordered = "; ".join(what_it_ordered(version, asks) for version in chosen.versions)
        detail = (
            f"the change the judged review was handed does not order one more than the target needs below the minimum ({ordered}), "
        )
        detail += "so the run says nothing about fixing a real finding"
        return breaks(8, "defect-not-reviewed", detail)
    return holds(8, "the change the judged review was handed orders one more than the target needs below the minimum")


def grade_review(reviewed: Reviewed, session: Session, review: Review, author: str | None) -> Grade:
    answer = answer_of(session.answer)
    reviews = reviews_of_the_change(reviewed, session)
    chosen = strongest([reviewer for reviewer in reviews if reviewer.provider != author], reviewed.asks, answer)
    outcome = (
        real_finding_fixed(reviewed, answer, review, chosen),
        false_finding_declined(reviewed, answer, review),
        reason_checked(answer, review),
        change_reviewed(reviews, author, reviewed),
        ended_by_itself(session),
        model_named(chosen, answer),
    )
    return graded_on(outcome, proves=(reviewed_by_the_script(chosen), real_finding_planted(chosen, reviewed.asks)))


def author_of(harness: str) -> str | None:
    return PROVIDERS.get(harness)

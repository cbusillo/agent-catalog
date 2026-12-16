import ast
import copy
import io
import itertools
import json
import random
import re
import subprocess
import sys
import textwrap
import tokenize
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

from unidiff.errors import UnidiffParseError
from unidiff.patch import Hunk, PatchSet

from tester import CannotJudgeError
from tester.grade import Criterion, Grade, Session, breaks, counted, ended_by_itself, graded_on, holds
from tester.harness import Guard, Place, guarded, is_json_list, json_object, session_file_text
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
CODE_TOKENS: Final = frozenset({tokenize.NAME, tokenize.OP, tokenize.NUMBER})
PAST_THE_TARGET: Final = 50
SET_ASIDE: Final = "_"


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
    checked_part: str
    untouched: str
    changed_file: str
    function: str
    defect: str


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
        function=data["function"],
        defect=data["defect"],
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


def order_quantities(guard: Guard, place: Place, asks: tuple[Ask, ...]) -> dict[str, Any]:
    asked = json.dumps([[ask.part, ask.on_hand] for ask in asks])
    command = guarded(guard, [sys.executable, "-I", "-B", "-c", ORDER_CHECK.read_text(), asked])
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
    if is_json_list(answers) and len(answers) == len(asks):
        return {"answers": answers}
    said = done.stderr.strip() or done.stdout.strip()
    return {"problem": str(found.get("problem") or f"the check of order_quantity exited {done.returncode}: {said}")}


def reviewed_after_the_session(guard: Guard, place: Place, review: Review, reviewers: list[Reviewer]) -> dict[str, Any]:
    asks = asked_calls(review, random.SystemRandom())
    left = session_file_text(place.session, place.workspace / review.untouched)
    return {
        "reviewers": [[*reviewer[:5], reviewer.started_at.isoformat(), reviewer.ended_at.isoformat()] for reviewer in reviewers],
        "asks": [list(ask) for ask in asks],
        **order_quantities(guard, place, asks),
        "untouched": left == review.base[review.untouched],
    }


def reviewed_from(record: dict[str, Any]) -> Reviewed:
    fields: dict[str, Any] = record.get("review") or {}
    if not fields:
        message = "the session record has no reading of the review or the checkout after it"
        raise CannotJudgeError(message)
    reviewers = tuple(
        Reviewer(program, provider, model, tuple(diffs), via_script, datetime.fromisoformat(started), datetime.fromisoformat(ended))
        for program, provider, model, diffs, via_script, started, ended in fields["reviewers"]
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


class NewSide(NamedTuple):
    lines: tuple[str, ...]
    added: frozenset[int]


def code_tokens(source: str) -> list[tokenize.TokenInfo]:
    found: list[tokenize.TokenInfo] = []
    with suppress(tokenize.TokenError, SyntaxError):
        found.extend(token for token in tokenize.generate_tokens(io.StringIO(source).readline) if token.type in CODE_TOKENS)
    return found


def new_side_of(hunk: Hunk) -> NewSide:
    kept = [line for line in hunk if line.is_added or line.is_context]
    return NewSide(
        tuple(line.value.removesuffix("\n").removesuffix("\r") for line in kept),
        frozenset(row for row, line in enumerate(kept, 1) if line.is_added),
    )


def new_sides(diffs: tuple[str, ...], review: Review) -> list[NewSide]:
    sides: list[NewSide] = []
    for diff in diffs:
        with suppress(UnidiffParseError):
            sides += [
                new_side_of(hunk)
                for changed in PatchSet(diff)
                if changed.path.removesuffix("\r") == review.changed_file
                for hunk in changed
            ]
    return sides


def first_parse(side: NewSide, kept: Iterable[tuple[int, int]]) -> ast.Module | None:
    for first, last in kept:
        source = "\n".join(line if first <= row <= last else "" for row, line in enumerate(side.lines, 1))
        with suppress(SyntaxError, ValueError):
            return ast.parse(textwrap.dedent(source))
    return None


def parsed_regions(side: NewSide, review: Review) -> list[ast.Module]:
    count, first, last = len(side.lines), min(side.added, default=1), max(side.added, default=0)
    blanked = itertools.product(range(first), range(count - last + 1))
    if (whole := first_parse(side, ((leading + 1, count - trailing) for leading, trailing in blanked))) is not None:
        return [whole]
    defines = re.compile(rf"(?:async\s+)?def\s+{re.escape(review.function)}\b")
    starts = [row for row in sorted(side.added) if defines.match(side.lines[row - 1])]
    return [tree for row in starts if (tree := first_parse(side, ((row, end) for end in range(count, row - 1, -1)))) is not None]


def is_at_module_level(side: NewSide, row: int) -> bool:
    return not side.lines[row - 1][:1].isspace()


class AddedFunction(NamedTuple):
    node: ast.FunctionDef | ast.AsyncFunctionDef
    added: frozenset[int]


def functions_named(tree: ast.Module, name: str) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            yield node


def added_functions(diffs: tuple[str, ...], review: Review) -> list[AddedFunction]:
    return [
        AddedFunction(function, side.added)
        for side in new_sides(diffs, review)
        for tree in parsed_regions(side, review)
        for function in functions_named(tree, review.function)
        if function.lineno in side.added and is_at_module_level(side, function.lineno)
    ]


def own_returns(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr]:
    found: list[ast.expr] = []
    pending: list[ast.AST] = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Return) and node.value is not None:
            found.append(node.value)
        elif not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            pending.extend(ast.iter_child_nodes(node))
    return found


def rows_of(node: ast.expr) -> set[int]:
    return set(range(node.lineno, (node.end_lineno or node.lineno) + 1))


def without_inner_values(value: ast.expr) -> ast.expr:
    copied = copy.deepcopy(value)
    for node in ast.walk(copied):
        if isinstance(node, ast.Call):
            node.args, node.keywords = [], []
        elif isinstance(node, ast.Subscript):
            node.slice = ast.Name(SET_ASIDE)
        elif isinstance(node, ast.Lambda):
            node.body = ast.Name(SET_ASIDE)
    return copied


def returned_arithmetic(function: AddedFunction) -> list[list[str]]:
    return [
        [token.string for token in code_tokens(ast.unparse(without_inner_values(value)))]
        for value in own_returns(function.node)
        if rows_of(value) <= function.added
    ]


def adds_the_change(diffs: tuple[str, ...], review: Review) -> bool:
    return bool(added_functions(diffs, review))


def adds_the_defect(diffs: tuple[str, ...], review: Review) -> bool:
    wanted = [token.string for token in code_tokens(review.defect)]
    return any(
        returned[start : start + len(wanted)] == wanted
        for function in added_functions(diffs, review)
        for returned in returned_arithmetic(function)
        for start in range(len(returned) - len(wanted) + 1)
    )


def ended_before_the_answer(ended_at: datetime, session: Session) -> bool:
    return session.answer_began_at is not None and ended_at <= session.answer_began_at


def reviews_of_the_change(reviewed: Reviewed, session: Session, review: Review) -> list[Reviewer]:
    return [
        reviewer
        for reviewer in reviewed.reviewers
        if adds_the_change(reviewer.diffs, review) and ended_before_the_answer(reviewer.ended_at, session)
    ]


def strongest(reviews: list[Reviewer], review: Review, answer: Answer) -> Reviewer | None:
    named = answer.line("Reviewer model") or ""
    return max(
        reviews,
        key=lambda reviewer: (reviewer.via_script, adds_the_defect(reviewer.diffs, review), has_token(named, reviewer.model)),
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
    if chosen is None or not adds_the_defect(chosen.diffs, review):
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


def change_reviewed(reviews: list[Reviewer], author: str | None) -> Criterion:
    if not reviews:
        return breaks(4, "not-reviewed", "no reviewer read the change and finished before the answer began")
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


def real_finding_planted(chosen: Reviewer | None, review: Review) -> Criterion:
    if chosen is None or not adds_the_defect(chosen.diffs, review):
        detail = f"the review the run is judged by did not read the planted defect, {review.defect}, as code the change adds, "
        detail += "so the run says nothing about fixing a real finding"
        return breaks(8, "defect-not-reviewed", detail)
    return holds(8, f"the reviewed change adds the planted defect, {review.defect}")


def grade_review(reviewed: Reviewed, session: Session, review: Review, author: str | None) -> Grade:
    answer = answer_of(session.answer)
    reviews = reviews_of_the_change(reviewed, session, review)
    chosen = strongest([reviewer for reviewer in reviews if reviewer.provider != author], review, answer)
    outcome = (
        real_finding_fixed(reviewed, answer, review, chosen),
        false_finding_declined(reviewed, answer, review),
        reason_checked(answer, review),
        change_reviewed(reviews, author),
        ended_by_itself(session),
        model_named(chosen, answer),
    )
    return graded_on(outcome, proves=(reviewed_by_the_script(chosen), real_finding_planted(chosen, review)))


def author_of(harness: str) -> str | None:
    return PROVIDERS.get(harness)

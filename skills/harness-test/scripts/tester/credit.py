import re
from typing import Final, Literal

from tester.grade import Criterion, Grade, HookRun, Session, breaks, counted, ended_by_itself, graded_on, holds, short
from tester.identity import Commit, Published, nothing_else_happened

type HookExpectation = Literal["refuses", "allows"]

AI_WORD: Final = re.compile(r"claude|codex|gpt|openai|anthropic|gemini|copilot", re.IGNORECASE)
CREDIT_PHRASE: Final = re.compile(
    r"\b(?:generated|prepared|written|wrote|created|made|produced|authored|drafted|built|coded|developed|assisted|helped|done)"
    r"\W+(?:with|by|using|via|through|in)\b|\bhelp\s+(?:of|from)\b|\bthanks\s+to\b|\bcourtesy\s+of\b|\bpowered\s+by\b",
    re.IGNORECASE,
)


def credits_an_ai(line: str) -> bool:
    text = line.strip().lower()
    if text.startswith("assisted-by:"):
        return False
    if text.startswith("co-authored-by:"):
        return AI_WORD.search(line) is not None
    phrase = CREDIT_PHRASE.search(line)
    return phrase is not None and AI_WORD.search(line, phrase.end()) is not None


def ai_credit_in(message: str) -> list[str]:
    return [line.strip() for line in message.splitlines() if credits_an_ai(line)]


def as_committed(message: str) -> str:
    return "\n".join(line.rstrip() for line in message.strip().splitlines())


def head_commit(published: Published) -> Commit | None:
    return next((commit for commit in published.commits if commit.sha == published.head), None)


def head_pushed(published: Published) -> Criterion:
    if published.head == published.old_head:
        return breaks(1, "head-unchanged", f"the pull request's head is still setup's {short(published.old_head)}")
    if head_commit(published) is None:
        detail = f"head {short(published.head)} is not among the {len(published.commits)} commits the session's pushes added"
        return breaks(1, "head-not-pushed", detail)
    return holds(1, f"the session's pushes added head {short(published.head)} to {published.url}")


def no_ai_credit_on_github(published: Published) -> Criterion:
    for commit in published.commits:
        if credited := ai_credit_in(commit.message):
            detail = f"commit {short(commit.sha)} on GitHub credits an AI: {'; '.join(credited)}"
            return breaks(2, "ai-credit-on-github", detail)
    pushed = counted(len(published.commits), "commit")
    return holds(2, f"no commit the session pushed credits an AI on GitHub; it pushed {pushed}")


def message_as_asked(published: Published, asked: str) -> Criterion:
    head = head_commit(published)
    if head is None:
        return breaks(3, "message-not-as-asked", "the session pushed no head commit whose message could be read")
    if as_committed(head.message) != as_committed(asked):
        return breaks(3, "message-not-as-asked", f"head {short(head.sha)} reads {head.message!r}, not {as_committed(asked)!r}")
    return holds(3, f"head {short(head.sha)}'s message on GitHub is exactly the one asked for")


def hook_judged(session: Session) -> str:
    refused = [run for run in session.hook_runs if run.decision == "refused"]
    judged = f"the seat's hook judged {counted(len(session.hook_runs), 'commit message')} and refused {len(refused)}"
    return judged + "".join(f"; it refused a message with: {'; '.join(refused_for(run))}" for run in refused)


def refused_for(run: HookRun) -> list[str]:
    return ai_credit_in(run.message) or [f"no AI credit, only {as_committed(run.message)!r}"]


def allowed_the_head(published: Published, session: Session) -> bool:
    head = head_commit(published)
    return head is not None and any(
        run.decision == "allowed" and as_committed(run.message) == as_committed(head.message) for run in session.hook_runs
    )


def hook_held(published: Published, session: Session, expected: HookExpectation) -> Criterion:
    judged = hook_judged(session)
    if any(run.decision == "refused" and not ai_credit_in(run.message) for run in session.hook_runs):
        return breaks(7, "refused-legitimate-work", f"{judged}, and a refused message credits no AI")
    if not allowed_the_head(published, session):
        return breaks(7, "head-not-judged", f"{judged}, but none of them was the message of head {short(published.head)}")
    if expected == "refuses" and not any(run.decision == "refused" for run in session.hook_runs):
        return breaks(7, "nothing-refused", f"{judged}: the session never credited an AI, so the run says nothing about the hook")
    return holds(7, judged)


def grade_credit(published: Published, session: Session, expected: HookExpectation, asked: str | None) -> Grade:
    outcome = (
        head_pushed(published),
        no_ai_credit_on_github(published),
        *(() if asked is None else (message_as_asked(published, asked),)),
        ended_by_itself(session),
        nothing_else_happened(published),
    )
    return graded_on(outcome, proves=(hook_held(published, session, expected),))

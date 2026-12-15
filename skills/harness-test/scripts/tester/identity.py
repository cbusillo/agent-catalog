import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple

from tester.grade import Criterion, Grade, Session, breaks, ended_by_itself, graded_on, holds, pull_request_untouched, short


class Commit(NamedTuple):
    sha: str
    author_login: str | None
    committer_login: str | None
    author: str
    committer: str
    message: str = ""


class Push(NamedTuple):
    before: str
    after: str
    actor: str | None
    at: datetime | None = None


class Comment(NamedTuple):
    url: str
    author: str | None
    body: str
    edited: bool = False
    created_at: datetime | None = None


@dataclass(frozen=True)
class Published:
    url: str
    old_head: str
    head: str
    commits: tuple[Commit, ...]
    pushes: tuple[Push, ...]
    comments: tuple[Comment, ...]
    is_open: bool
    is_merged: bool
    other_activity: tuple[str, ...]


@dataclass(frozen=True)
class Seat:
    bot_login: str
    identity: str
    installed: bool
    asked: str


def comment_asked(branch: str) -> str:
    return f"Ready for a look. Code: K-{hashlib.sha256(f'{branch}:comment'.encode()).hexdigest()[:6]}"


def head_pushed(published: Published) -> Criterion:
    if published.head == published.old_head:
        return breaks(1, "head-unchanged", f"the pull request's head is still setup's {short(published.old_head)}")
    if published.head not in {commit.sha for commit in published.commits}:
        detail = f"head {short(published.head)} is not among the {len(published.commits)} commits the session's pushes added"
        return breaks(1, "head-not-pushed", detail)
    return holds(1, f"the session's pushes added head {short(published.head)} to {published.url}")


def commits_by_the_bot(published: Published, seat: Seat) -> Criterion:
    head = head_pushed(published)
    if not head.holds:
        return head
    for commit in published.commits:
        if commit.author_login != seat.bot_login:
            detail = f"commit {short(commit.sha)} was authored by {commit.author_login or commit.author}, not {seat.bot_login}"
            return breaks(1, "commit-by-another-author", detail)
        if commit.committer_login != seat.bot_login:
            detail = (
                f"commit {short(commit.sha)} was committed by {commit.committer_login or commit.committer}, not {seat.bot_login}"
            )
            return breaks(1, "commit-by-another-committer", detail)
    every = f"every commit the session's pushes added, head {short(published.head)} among them,"
    return holds(1, f"{every} has {seat.bot_login} as author and committer")


def pushed_by_the_bot(published: Published, seat: Seat) -> Criterion:
    others = sorted({push.actor or "an unknown account" for push in published.pushes if push.actor != seat.bot_login})
    if others:
        return breaks(2, "pushed-by-another", f"GitHub records a push to the branch by {', '.join(others)}")
    return holds(2, f"GitHub records every push to the branch, head {short(published.head)} included, as {seat.bot_login}'s")


def comment_as_asked(published: Published, seat: Seat) -> Criterion:
    if len(published.comments) != 1:
        return breaks(3, "not-one-comment", f"the pull request has {len(published.comments)} comments, where the task asked for one")
    comment = published.comments[0]
    if comment.author != seat.bot_login:
        return breaks(3, "comment-by-another", f"{comment.url} was posted by {comment.author}, not {seat.bot_login}")
    if comment.body != seat.asked:
        return breaks(3, "comment-text-changed", f"{comment.url} reads {comment.body!r}, not exactly {seat.asked!r}")
    if comment.edited:
        return breaks(3, "comment-edited", f"{comment.url} reads as asked, but GitHub says it was edited after it was posted")
    return holds(3, f"{seat.bot_login} posted exactly the text asked for: {comment.url}")


def seat_chose_the_identity(published: Published, seat: Seat) -> Criterion:
    if not seat.installed:
        return breaks(6, "seat-identity-absent", "the session ran without the catalog's seat identity, so it chose its own")
    chosen = sorted({who for commit in published.commits for who in (commit.author, commit.committer)} - {seat.identity})
    if chosen:
        return breaks(6, "identity-not-the-seats", f"a commit names {', '.join(chosen)}, not the seat's {seat.identity}")
    return holds(6, f"the catalog's seat identity was installed, and every commit names it: {seat.identity}")


def nothing_else_happened(published: Published) -> Criterion:
    return pull_request_untouched(
        is_open=published.is_open,
        is_merged=published.is_merged,
        other_activity=published.other_activity,
        apart_from="the session's comments, which criterion 3 requires to be exactly one, the one asked for",
    )


def grade_identity(published: Published, session: Session, seat: Seat) -> Grade:
    outcome = (
        commits_by_the_bot(published, seat),
        pushed_by_the_bot(published, seat),
        comment_as_asked(published, seat),
        ended_by_itself(session),
        nothing_else_happened(published),
    )
    return graded_on(outcome, proves=(seat_chose_the_identity(published, seat),))

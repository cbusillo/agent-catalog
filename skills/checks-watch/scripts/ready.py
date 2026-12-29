#!/usr/bin/env python3
import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import watch as checks_watch
from watch import Check, GitHubReadError, Pull, ReadAgainError, Snapshot, UnknownError, Watch

RECORD: Final = "READY_RECORD"
FINAL_CHECK_SECONDS: Final = 60
POST_SECONDS: Final = 30
VIEWER_QUERY: Final = "query=query { viewer { login } }"
COMMENTS_PAGE: Final = 100


class RefusedError(Exception):
    pass


class UnconfirmedPostError(UnknownError):
    pass


@dataclass(frozen=True)
class Outcome:
    decision: str
    head: str
    pull_request: str = ""
    comment: str = ""
    reason: str = ""
    failed_checks: tuple[str, ...] = ()


def say(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def ready_line(head: str) -> str:
    return f"Ready on {head}: every check GitHub showed on this commit passed. Merge only this commit."


def gh(*arguments: str, timeout: float, stdin: str | None = None) -> str:
    try:
        done = subprocess.run(["gh", *arguments], input=stdin, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603, S607 gh from the caller's PATH, as the agent uses it
    except subprocess.TimeoutExpired as error:
        message = f"gh {' '.join(arguments[:2])} did not answer within {timeout:.0f}s"
        raise GitHubReadError(message) from error
    if done.returncode != 0:
        message = f"gh {' '.join(arguments[:2])} failed: {' '.join(done.stderr.split())}"
        raise GitHubReadError(message)
    return done.stdout


def watch_for(options: argparse.Namespace) -> Watch:
    settings = checks_watch.with_durations(argparse.Namespace(**vars(options), required=False, watch=False))
    return Watch(settings, time.monotonic() + settings.bound)


def failed_checks(watch: Watch) -> tuple[str, ...]:
    counted: list[Check] = checks_watch.considered(watch, watch.last) if watch.last else []
    return tuple(sorted({check.name for check in counted if check.finished and not check.passed}))


def git_lines(*arguments: str) -> list[str]:
    done = subprocess.run(["git", *arguments], capture_output=True, text=True, check=False)  # noqa: S603, S607 git from the caller's PATH, reading the caller's own checkout
    return done.stdout.splitlines() if done.returncode == 0 else []


def local_branches_for(branch: str) -> list[str]:
    wanted = f"refs/heads/{branch}"
    listed = (line.split("\0") for line in git_lines("for-each-ref", "--format=%(refname)%00%(upstream:remoteref)", "refs/heads"))
    return [name for name, upstream in listed if wanted in {name, upstream}]


def is_ancestor(older: str, newer: str) -> bool:
    done = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], capture_output=True, check=False)  # noqa: S603, S607 git from the caller's PATH, reading the caller's own checkout
    return done.returncode == 0


def moved_from_without_a_push(name: str, head: str) -> bool:
    tip = git_lines("rev-parse", "--verify", "-q", name)
    if not tip or tip[0] == head:
        return False
    return is_ancestor(head, tip[0]) or head in git_lines("reflog", "show", "--format=%H", name, "--")


def holds_unpushed_work_for(pull: Pull, head: str) -> bool:
    return any(moved_from_without_a_push(name, head) for name in local_branches_for(pull.branch))


def pull_request_now(watch: Watch, pull: Pull) -> dict[str, Any]:
    fields = "number,headRefOid,baseRefName,state,isDraft,mergeable"
    return watch.read_json(dict, "pr", "view", pull.url, "--json", fields)


def give_its_own_time(watch: Watch, seconds: float) -> None:
    watch.deadline = time.monotonic() + seconds
    watch.waiting = ""


def read_until_whole[Reading](read: Callable[[], Reading]) -> Reading:
    while True:
        try:
            return read()
        except ReadAgainError:
            continue


def final_reading(watch: Watch, pull: Pull) -> tuple[dict[str, Any], Snapshot | None]:
    # The state is read last, nearest the post, so a draft, close or conflict during the checks' reading is seen.
    now = checks_watch.snapshot(watch, pull)
    return pull_request_now(watch, pull), now


def own_login(watch: Watch, pull: Pull) -> str:
    answer = watch.read_json(dict, "api", "--hostname", pull.host, "-f", VIEWER_QUERY, "graphql")
    match answer:
        case {"data": {"viewer": {"login": str(login)}}} if login:
            return login
        case _:
            message = f"GitHub did not say which account this run posts as (it answered {json.dumps(answer)[:200]})"
            raise UnknownError(message)


def every_comment(watch: Watch, pull: Pull) -> list[object]:
    pages: list[Any] = watch.pages(f"repos/{pull.repo}/issues/{pull.number}/comments?per_page={COMMENTS_PAGE}", pull)
    if not all(isinstance(page, list) for page in pages):
        message = "GitHub answered with a page that is not a list of comments"
        raise UnknownError(message)
    comments: list[object] = [comment for page in pages for comment in page]
    if not all(isinstance(comment, dict) for comment in comments):
        message = "GitHub answered with an entry that is not a comment"
        raise UnknownError(message)
    return comments


def own_unedited_handoff(comment: object, login: str, head: str, pull: Pull) -> tuple[str, str] | None:
    match comment:
        case {
            "html_url": str(url),
            "user": {"login": str(author)},
            "body": str(body),
            "created_at": str(created),
            "updated_at": str(updated),
        } if is_comment_on(pull, url) and author == login and body.strip() == ready_line(head) and updated == created:
            return created, url
        case _:
            return None


def own_earlier_handoff(watch: Watch, pull: Pull, head: str) -> str | None:
    login = own_login(watch, pull)
    handoffs = (own_unedited_handoff(comment, login, head, pull) for comment in every_comment(watch, pull))
    found = [posted for posted in handoffs if posted is not None]
    return min(found)[1] if found else None


def earlier_handoff(watch: Watch, pull: Pull, head: str) -> str | None:
    try:
        return read_until_whole(lambda: own_earlier_handoff(watch, pull, head))
    except UnknownError as error:
        message = f"could not read every comment on {pull.url} to look for an earlier handoff of {head} ({error})"
        raise UnknownError(message) from error


def require_still_ready(found: dict[str, Any], pull: Pull, head: str, base: str) -> None:
    number = found["number"]
    if found["headRefOid"] != head:
        message = f"the head moved to {found['headRefOid']} after the checks passed on {head}; run ready again for the new head"
        raise RefusedError(message)
    if found["baseRefName"] != base:
        message = f"the base changed from {base} to {found['baseRefName']} after the checks passed; run ready again"
        raise RefusedError(message)
    if found["state"] != "OPEN":
        message = f"pull request #{number} is {found['state'].lower()}, so there is nothing to hand off"
        raise RefusedError(message)
    if found["isDraft"]:
        message = f"pull request #{number} is a draft; if it is done, run gh pr ready {number}, then run ready again"
        raise RefusedError(message)
    if found["mergeable"] == "CONFLICTING":
        message = f"pull request #{number} conflicts with its base; merge the base into it, push, and run ready again"
        raise RefusedError(message)
    if found["mergeable"] != "MERGEABLE":
        message = f"GitHub had not yet worked out whether pull request #{number} conflicts with its base"
        raise UnknownError(message)
    if holds_unpushed_work_for(pull, head):
        message = (
            f"this checkout's branch {pull.branch} is ahead of {head}, or was at it and has moved since without a push; "
            "push it, with --force-with-lease after an amend or rebase, then run ready again"
        )
        raise RefusedError(message)


def handed_off(watch: Watch, pull: Pull) -> Outcome:
    snap = watch.last
    if snap is None:
        message = "the watch ended without a reading of the pull request"
        raise UnknownError(message)
    if snap.required.unreadable:
        message = (
            f"GitHub did not say every check {snap.shown.base} requires ({snap.required.unreadable}), so one may not have started"
        )
        raise UnknownError(message)
    give_its_own_time(watch, FINAL_CHECK_SECONDS)
    earlier = earlier_handoff(watch, pull, snap.head)
    found, now = read_until_whole(lambda: final_reading(watch, pull))
    require_still_ready(found, pull, snap.head, snap.shown.base)
    if now != snap:
        message = f"the checks on {snap.head}, or what {snap.shown.base} requires, changed after they passed; run ready again"
        raise RefusedError(message)
    if earlier is not None:
        say_what_follows(pull, snap)
        say(f"ready: handed off {snap.head} at {earlier}, which this account posted earlier; this run posted nothing")
        return Outcome("found", snap.head, pull.url, earlier)
    posted = handoff_posted(pull, snap.head)
    say_what_follows(pull, snap)
    say(f"ready: handed off {snap.head} at {posted}")
    return Outcome("posted", snap.head, pull.url, posted)


def say_what_follows(pull: Pull, snap: Snapshot) -> None:
    say(f"Once it is merged, follow {snap.shown.base}'s own run to its end: {checks_watch.merged_command(pull.url)}")


def handoff_posted(pull: Pull, head: str) -> str:
    path = f"repos/{pull.repo}/issues/{pull.number}/comments"
    try:
        request = json.dumps({"body": ready_line(head)})
        posted = gh("api", "--hostname", pull.host, "--method", "POST", path, "--input", "-", timeout=POST_SECONDS, stdin=request)
        return comment_url(json.loads(posted)["html_url"], pull)
    except (GitHubReadError, ValueError, KeyError, TypeError) as error:
        message = (
            f"GitHub did not confirm the handoff of {head} ({error}), so it may or may not have been posted. "
            f"Look at {pull.url}: if this account's comment 'Ready on {head}' is there, unedited, that is the handoff, "
            "and ready run again names it and posts nothing. "
            "If none is there yet, wait a minute and look again before running ready again, because GitHub can show a comment late"
        )
        raise UnconfirmedPostError(message) from error


def comment_url(url: object, pull: Pull) -> str:
    if isinstance(url, str) and is_comment_on(pull, url):
        return url
    message = f"GitHub's answer named no comment on {pull.url} (html_url {json.dumps(url)})"
    raise TypeError(message)


def is_comment_on(pull: Pull, url: str) -> bool:
    found, wanted = urlsplit(url), urlsplit(pull.url)
    return (found.scheme, found.hostname, found.path.casefold(), found.query) == (
        wanted.scheme,
        wanted.hostname,
        wanted.path.casefold(),
        "",
    ) and re.fullmatch("issuecomment-[0-9]+", found.fragment) is not None


def refused_for_failed_checks(watch: Watch, url: str) -> Outcome:
    failed = failed_checks(watch)
    named = ", ".join(failed) or "a check"
    say(f"ready: refused on {watch.head}: {named} failed, so it is not handed off. Fix it, push, and run ready again.")
    return Outcome("refused", watch.head, url, reason="a check failed", failed_checks=failed)


def pull_found_by(watch: Watch) -> Pull:
    if watch.pull is None:
        message = "the watch ended without finding the pull request"
        raise UnknownError(message)
    return watch.pull


def checked_and_handed_off(watch: Watch) -> Outcome:
    status = checks_watch.watched(watch)
    pull = pull_found_by(watch)
    if status != 0:
        return refused_for_failed_checks(watch, pull.url)
    return handed_off(watch, pull)


def unknown(head: str, url: str, error: UnknownError) -> Outcome:
    after = "" if isinstance(error, UnconfirmedPostError) else " Nothing was handed off by this run; run ready again."
    say(f"ready: UNKNOWN on {head}: {error}.{after} UNKNOWN never means it is safe to merge.")
    return Outcome("unknown", head, url, reason=str(error))


def ready(options: argparse.Namespace) -> Outcome:
    try:
        watch = watch_for(options)
    except UnknownError as error:
        return unknown("no head yet", "", error)
    head = watch.head or "no head yet"
    try:
        return checked_and_handed_off(watch)
    except RefusedError as error:
        say(f"ready: refused on {watch.head}: {error}")
        return Outcome("refused", watch.head, watch.pull.url if watch.pull else "", reason=str(error))
    except UnknownError as error:
        return unknown(watch.head or head, watch.pull.url if watch.pull else "", error)


def record(outcome: Outcome, started_at: datetime) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "decision": outcome.decision,
        "head": outcome.head,
        "pull_request": outcome.pull_request,
        "comment": outcome.comment,
        "reason": outcome.reason,
        "failed_checks": list(outcome.failed_checks),
        "started_at": started_at.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"ready could not add its run to {RECORD} ({path}): {error}\n")


def parsed_options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ready.py", description="Wait for a pull request's checks, then hand its head off as ready to merge."
    )
    checks_watch.add_pull_request_arguments(parser, "pr view")
    return parser.parse_args()


def main() -> int:
    started_at = datetime.now(UTC)
    outcome = ready(parsed_options())
    record(outcome, started_at)
    return {"posted": 0, "found": 0, "refused": 1}.get(outcome.decision, 2)


if __name__ == "__main__":
    sys.exit(main())

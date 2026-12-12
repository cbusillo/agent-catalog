#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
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
RECOVERY_SECONDS: Final = 60
LISTING_RETRY_SECONDS: Final = 5
VIEWER: Final = "query=query { viewer { login } }"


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
    body: str = ""


def say(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def ready_line(head: str) -> str:
    return f"Ready on {head}: every check GitHub showed on this commit passed. Merge only this commit."


def handoff_body(head: str, run: str) -> str:
    return f"{ready_line(head)}\n\n<!-- ready run {run} -->"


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
    bound, interval = checks_watch.seconds_in(options.timeout), checks_watch.seconds_in(options.interval)
    if bound is None or interval is None:
        message = (
            f"--timeout and --interval take durations up to 24h such as 300, 5m or 1h, not {options.timeout} and {options.interval}"
        )
        raise UnknownError(message)
    settings = argparse.Namespace(
        pull=options.pull,
        repo=options.repo,
        timeout=options.timeout,
        interval=interval,
        bound=bound,
        fail_fast=False,
        required=False,
        watch=False,
    )
    return Watch(settings, time.monotonic() + bound)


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


def read_again_in_full(watch: Watch, pull: Pull) -> tuple[dict[str, Any], Snapshot | None]:
    give_its_own_time(watch, FINAL_CHECK_SECONDS)
    return final_reading(watch, pull)


def give_its_own_time(watch: Watch, seconds: float) -> None:
    watch.deadline = time.monotonic() + seconds
    watch.waiting = ""


def final_reading(watch: Watch, pull: Pull) -> tuple[dict[str, Any], Snapshot | None]:
    reading = None
    while reading is None:
        try:
            # The state is read last, nearest the post, so a draft, close or conflict during the checks' reading is seen.
            now = checks_watch.snapshot(watch, pull)
            reading = pull_request_now(watch, pull), now
        except ReadAgainError:
            reading = None
    return reading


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
    found, now = read_again_in_full(watch, pull)
    require_still_ready(found, pull, snap.head, snap.shown.base)
    if now != snap:
        message = f"the checks on {snap.head}, or what {snap.shown.base} requires, changed after they passed; run ready again"
        raise RefusedError(message)
    body = handoff_body(snap.head, secrets.token_hex(16))
    posted = handoff_posted(watch, pull, snap.head, body)
    say(f"ready: handed off {snap.head} at {posted}")
    return Outcome("posted", snap.head, pull.url, posted, body=body)


def handoff_posted(watch: Watch, pull: Pull, head: str, body: str) -> str:
    path = f"repos/{pull.repo}/issues/{pull.number}/comments"
    try:
        request = json.dumps({"body": body})
        posted = gh("api", "--hostname", pull.host, "--method", "POST", path, "--input", "-", timeout=POST_SECONDS, stdin=request)
        return comment_url(json.loads(posted)["html_url"], pull)
    except (GitHubReadError, ValueError, KeyError, TypeError) as error:
        failure = error
    give_its_own_time(watch, RECOVERY_SECONDS)
    try:
        shown = handoffs_shown_within(watch, pull, body)
    except UnknownError as error:
        message = (
            f"GitHub did not confirm the handoff ({failure}), and its comments could not be read ({error}). "
            f"Look for a handoff of {head} on {pull.url} before running ready again"
        )
        raise UnconfirmedPostError(message) from error
    if not shown:
        message = (
            f"GitHub did not confirm the handoff ({failure}), and its comments did not show it in a minute. It may still appear: "
            f"run ready again only once {pull.url} has shown no handoff of {head} for a minute"
        )
        raise UnconfirmedPostError(message)
    if len(shown) > 1:
        say(f"ready: {len(shown)} comments by this login carry this run's handoff; taking the earliest, {shown[0]}")
    return shown[0]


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


def handoffs_shown_within(watch: Watch, pull: Pull, body: str) -> list[str]:
    poster = posting_login(watch, pull)
    shown = handoffs_shown(watch, pull, body, poster)
    while not shown and watch.seconds_left() > LISTING_RETRY_SECONDS:
        watch.say_once("GitHub's comments do not show the handoff yet.")
        time.sleep(LISTING_RETRY_SECONDS)
        shown = handoffs_shown(watch, pull, body, poster)
    return shown


def handoffs_shown(watch: Watch, pull: Pull, body: str, poster: str) -> list[str]:
    path = f"repos/{pull.repo}/issues/{pull.number}/comments?per_page=100"
    pages = None
    while pages is None:
        try:
            pages = watch.pages(path, pull)
        except ReadAgainError:
            pages = None
    own = [comment for page in pages for comment in page if is_this_handoff(comment, poster, body)]
    try:
        return [
            comment_url(comment.get("html_url"), pull)
            for comment in sorted(own, key=lambda comment: (str(comment.get("created_at")), comment.get("id") or 0))
        ]
    except TypeError as error:
        raise UnknownError(str(error)) from error


def posting_login(watch: Watch, pull: Pull) -> str:
    answer = watch.read_until_answered("api", "--hostname", pull.host, "graphql", "-f", VIEWER)
    data: dict[str, Any] = answer.get("data") or {}
    viewer: dict[str, Any] = data.get("viewer") or {}
    login = viewer.get("login")
    if not isinstance(login, str):
        message = "GitHub did not say who this login is"
        raise UnknownError(message)
    return login


def is_this_handoff(comment: dict[str, Any], poster: str, body: str) -> bool:
    user: dict[str, Any] = comment.get("user") or {}
    return comment.get("body") == body and user.get("login") == poster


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
    after = "." if isinstance(error, UnconfirmedPostError) else ". Nothing was handed off by this run; run ready again."
    say(f"ready: UNKNOWN on {head}: {error}{after}")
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
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "decision": outcome.decision,
        "head": outcome.head,
        "pull_request": outcome.pull_request,
        "comment": outcome.comment,
        "reason": outcome.reason,
        "failed_checks": list(outcome.failed_checks),
        "body": outcome.body,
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
    parser.add_argument("pull", nargs="?", help="a pull request number, URL or branch, as gh pr view takes it")
    parser.add_argument("-R", "--repo", help="[HOST/]OWNER/REPO")
    parser.add_argument("-i", "--interval", default="10", help="seconds between the watch's reads (default 10)")
    parser.add_argument("--timeout", default="30m", help="how long the watch may wait, such as 300, 5m or 1h (default 30m)")
    return parser.parse_args()


def main() -> int:
    started_at = datetime.now(UTC)
    outcome = ready(parsed_options())
    record(outcome, started_at)
    return {"posted": 0, "refused": 1}.get(outcome.decision, 2)


if __name__ == "__main__":
    sys.exit(main())

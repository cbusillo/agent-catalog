#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import watch as checks_watch
from watch import Check, GitHubReadError, Pull, UnknownError, Watch

RECORD = "READY_RECORD"


class RefusedError(Exception):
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


def gh(*arguments: str) -> str:
    done = subprocess.run(["gh", *arguments], capture_output=True, text=True, check=False)  # noqa: S603, S607 gh from the caller's PATH, as the agent uses it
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
    return done.stdout.split() if done.returncode == 0 else []


def holds_unpushed_work_for(head: str) -> bool:
    here = git_lines("rev-parse", "HEAD")
    if not here or here[0] == head:
        return False
    checked_out = git_lines("symbolic-ref", "-q", "HEAD") or ["HEAD"]
    return head in git_lines("reflog", "show", "--format=%H", checked_out[0], "--")


def pull_request_now(pull: Pull) -> dict[str, Any]:
    fields = "number,headRefOid,baseRefName,state,isDraft,mergeable"
    return json.loads(gh("pr", "view", pull.url, "--json", fields))


def require_still_ready(found: dict[str, Any], head: str, base: str) -> None:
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
    if holds_unpushed_work_for(head):
        message = (
            f"this checkout's branch was at {head} and has moved since without a push; push it, "
            "with --force-with-lease after an amend or rebase, then run ready again"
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
    require_still_ready(pull_request_now(pull), snap.head, snap.shown.base)
    path = f"repos/{pull.repo}/issues/{pull.number}/comments"
    posted = json.loads(gh("api", "--hostname", pull.host, "--method", "POST", "-f", f"body={ready_line(snap.head)}", path))
    say(f"ready: handed off {snap.head} at {posted['html_url']}")
    return Outcome("posted", snap.head, pull.url, posted["html_url"])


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
    say(f"ready: UNKNOWN on {head}: {error}. Nothing was handed off by this run; run ready again.")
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

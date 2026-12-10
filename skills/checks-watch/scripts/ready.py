#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

RECORD = "READY_RECORD"
WATCH = Path(__file__).resolve().with_name("watch.py")
WATCH_RESULT = re.compile(r"checks-watch: (passed|failed|UNKNOWN) on (\S+?):?(?: |$)")


class RefusedError(Exception):
    pass


class GitHubError(Exception):
    pass


@dataclass(frozen=True)
class Pull:
    number: int
    host: str
    repo: str
    url: str
    head: str
    branch: str
    state: str
    is_draft: bool
    mergeable: str


@dataclass(frozen=True)
class Outcome:
    decision: str
    head: str
    pull_request: str = ""
    comment: str = ""
    reason: str = ""


def say(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def ready_line(head: str) -> str:
    return f"Ready on {head}: every check GitHub showed on this commit passed."


def is_ready_line_for(body: str, head: str) -> bool:
    return (body.strip().splitlines() or [""])[0].startswith(f"Ready on {head}")


def gh(*arguments: str) -> str:
    done = subprocess.run(["gh", *arguments], capture_output=True, text=True, check=False)  # noqa: S603, S607 gh from the caller's PATH, as the agent uses it
    if done.returncode != 0:
        message = f"gh {' '.join(arguments[:2])} failed: {' '.join(done.stderr.split())}"
        raise GitHubError(message)
    return done.stdout


def watched_head(options: argparse.Namespace) -> tuple[str, str]:
    command = [sys.executable, str(WATCH), *selected(options), "--timeout", options.timeout, "-i", options.interval]
    result = ("UNKNOWN", "no head yet")
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as watch:  # noqa: S603 the watch beside this script, with the caller's own options
        for line in watch.stdout or ():
            sys.stdout.write(line)
            if found := WATCH_RESULT.match(line):
                result = (found[1], found[2])
    return result


def selected(options: argparse.Namespace) -> list[str]:
    return [*([options.pull] if options.pull else []), *(["--repo", options.repo] if options.repo else [])]


def pull_request(options: argparse.Namespace) -> Pull:
    fields = "number,url,headRefOid,headRefName,state,isDraft,mergeable"
    found = json.loads(gh("pr", "view", *selected(options), "--json", fields))
    url = urlsplit(str(found["url"]))
    owner, name = url.path.strip("/").split("/")[:2]
    return Pull(
        found["number"],
        url.hostname or "github.com",
        f"{owner}/{name}",
        found["url"],
        found["headRefOid"],
        found["headRefName"],
        found["state"],
        found["isDraft"],
        found["mergeable"],
    )


def git_read(*arguments: str) -> str | None:
    done = subprocess.run(["git", *arguments], capture_output=True, text=True, check=False)  # noqa: S603, S607 git from the caller's PATH, reading the caller's own checkout
    return done.stdout.strip() if done.returncode == 0 else None


def local_head_on(branch: str) -> str | None:
    return git_read("rev-parse", "HEAD") if git_read("symbolic-ref", "--quiet", "--short", "HEAD") == branch else None


def require_ready_to_hand_off(pull: Pull, passed: str) -> None:
    if pull.head != passed:
        message = f"the head moved to {pull.head} after the checks passed on {passed}; run ready again for the new head"
        raise RefusedError(message)
    if pull.state != "OPEN":
        message = f"pull request #{pull.number} is {pull.state.lower()}, so there is nothing to hand off"
        raise RefusedError(message)
    if pull.is_draft:
        message = f"pull request #{pull.number} is a draft; if it is done, run gh pr ready {pull.number}, then run ready again"
        raise RefusedError(message)
    if pull.mergeable == "CONFLICTING":
        message = f"pull request #{pull.number} conflicts with its base; merge the base into it, push, and run ready again"
        raise RefusedError(message)
    local = local_head_on(pull.branch)
    if local is not None and local != pull.head:
        message = (
            f"this checkout's {pull.branch} is at {local}, not the pull request's head {pull.head}; push it, then run ready again"
        )
        raise RefusedError(message)


def handed_off_before(pull: Pull) -> str | None:
    pages = json.loads(
        gh("api", "--hostname", pull.host, "--paginate", "--slurp", f"repos/{pull.repo}/issues/{pull.number}/comments")
    )
    return next(
        (comment["html_url"] for page in pages for comment in page if is_ready_line_for(comment["body"] or "", pull.head)), None
    )


def handed_off(pull: Pull) -> Outcome:
    if earlier := handed_off_before(pull):
        say(f"ready: already handed off {pull.head} at {earlier}; nothing posted")
        return Outcome("already", pull.head, pull.url, earlier)
    path = f"repos/{pull.repo}/issues/{pull.number}/comments"
    posted = json.loads(gh("api", "--hostname", pull.host, "--method", "POST", path, "-f", f"body={ready_line(pull.head)}"))
    say(f"ready: handed off {pull.head} at {posted['html_url']}")
    return Outcome("posted", pull.head, pull.url, posted["html_url"])


def ready(options: argparse.Namespace) -> Outcome:
    verdict, head = watched_head(options)
    if verdict == "failed":
        say(f"ready: refused on {head}: a check failed, so it is not handed off. Fix it, push, and run ready again.")
        return Outcome("refused", head, reason="a check failed")
    if verdict == "UNKNOWN":
        say(f"ready: UNKNOWN on {head}: the watch could not say the checks passed, so nothing was handed off.")
        return Outcome("unknown", head, reason="the watch could not say")
    try:
        pull = pull_request(options)
        require_ready_to_hand_off(pull, head)
        return handed_off(pull)
    except RefusedError as error:
        say(f"ready: refused on {head}: {error}")
        return Outcome("refused", head, reason=str(error))
    except GitHubError as error:
        say(f"ready: UNKNOWN on {head}: {error}; nothing was handed off unless a later read shows its comment")
        return Outcome("unknown", head, reason=str(error))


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
    options = parsed_options()
    outcome = ready(options)
    record(outcome, started_at)
    return {"posted": 0, "already": 0, "refused": 1}.get(outcome.decision, 2)


if __name__ == "__main__":
    sys.exit(main())

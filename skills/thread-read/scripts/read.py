#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

RECORD = "THREAD_READ_RECORD"
ADDRESS_PARTS = 4
NO_SUCH_PULL_REQUEST = "Could not resolve to a PullRequest"
REVIEW_COMMENT_INDENT = "    "
REVIEW_STATES = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "requested changes",
    "COMMENTED": "commented",
    "DISMISSED": "dismissed",
    "PENDING": "pending",
}


class ReadError(Exception):
    pass


class RefusedError(Exception):
    pass


@dataclass(frozen=True)
class Thread:
    host: str
    repo: str
    number: int


@dataclass(frozen=True)
class Entry:
    kind: str
    at: str
    heading: str
    url: str
    body: str
    indent: str = ""


def say(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def gh(*arguments: str) -> str:
    done = subprocess.run(["gh", *arguments], capture_output=True, text=True, check=False)  # noqa: S603, S607 gh from the caller's PATH, as the agent uses it
    if done.returncode != 0:
        message = f"gh {' '.join(arguments)} failed: {' '.join(done.stderr.split())}"
        raise ReadError(message)
    return done.stdout


def parsed_options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="read.py", description="Read a pull request's or issue's whole thread.", allow_abbrev=False
    )
    parser.add_argument("thread", nargs="?", help="a pull request or issue number or URL, or a branch, as gh pr view takes it")
    parser.add_argument("-R", "--repo", help="[HOST/]OWNER/REPO")
    parser.add_argument("-c", "--comments", action="store_true", help="accepted as gh pr view takes it; every comment is read")
    parser.add_argument("--json", nargs="?", const="", metavar="FIELDS", help="refused: the read shows every entry whole")
    parser.add_argument("-q", "--jq", nargs="?", const="", metavar="EXPRESSION", help="refused: the read filters nothing out")
    return parser.parse_args()


def refuse_filters(options: argparse.Namespace) -> None:
    given = [flag for flag, value in (("--json", options.json), ("--jq", options.jq)) if value is not None]
    if given:
        usage = f"python3 {Path(__file__).resolve()} [<number> | <url> | <branch>] [-R [HOST/]OWNER/REPO]"
        message = f"{' and '.join(given)} refused: a filter is how a read loses entries. Read the whole thread without it: {usage}"
        raise RefusedError(message)


def require_same_repository(thread: Thread, repo: str | None) -> None:
    named = f"{thread.host}/{thread.repo}" if repo is not None and repo.count("/") > 1 else thread.repo
    if repo is not None and repo.lower() != named.lower():
        message = f"the address names {named}, but --repo names {repo}"
        raise ReadError(message)


def from_url(url: str) -> Thread | None:
    parts = urlsplit(url)
    host, path = parts.hostname, parts.path.strip("/").split("/")
    if host is None or len(path) < ADDRESS_PARTS or path[2] not in {"pull", "pulls", "issues"} or not path[3].isdigit():
        return None
    return Thread(host, f"{path[0]}/{path[1]}", int(path[3]))


def located(options: argparse.Namespace) -> Thread:
    if options.thread and (thread := from_url(options.thread)) is not None:
        require_same_repository(thread, options.repo)
        return thread
    selector = [options.thread] if options.thread else []
    repo = ["--repo", options.repo] if options.repo else []
    try:
        found = gh("pr", "view", *selector, *repo, "--json", "url")
    except ReadError as error:
        if not (options.thread or "").isdigit() or NO_SUCH_PULL_REQUEST not in str(error):
            raise
        found = gh("issue", "view", options.thread, *repo, "--json", "url")
    thread = from_url(json.loads(found)["url"])
    if thread is None:
        message = f"gh named {found.strip()}, which is not a pull request or issue address"
        raise ReadError(message)
    return thread


def every_page(thread: Thread, path: str) -> list[dict[str, Any]]:
    pages = json.loads(gh("api", "--hostname", thread.host, "--paginate", "--slurp", f"repos/{thread.repo}/{path}"))
    return [item for page in pages for item in page]


def login(item: dict[str, Any]) -> str:
    user: dict[str, Any] = item.get("user") or {}
    return str(user.get("login") or "a deleted account")


def review_comment_entry(comment: dict[str, Any]) -> Entry:
    line = comment.get("line") or comment.get("original_line")
    where = f"{comment['path']} line {line}" if line else comment["path"]
    outdated = "" if comment.get("line") or comment.get("subject_type") == "file" else ", outdated"
    heading = f"review comment by {login(comment)} on {where}{outdated}"
    entry = Entry("review comment", comment["created_at"], heading, comment["html_url"], comment["body"])
    return entry if comment.get("pull_request_review_id") is None else replace(entry, indent=REVIEW_COMMENT_INDENT)


def review_group(review: dict[str, Any], comments: list[Entry]) -> list[Entry]:
    state = REVIEW_STATES.get(review["state"], review["state"].lower())
    at = review.get("submitted_at") or min((comment.at for comment in comments), default="")
    heading = f"review by {login(review)}, {state}"
    return [Entry("review", at, heading, review["html_url"], review.get("body") or ""), *comments]


def review_groups(thread: Thread) -> list[list[Entry]]:
    reviews = every_page(thread, f"pulls/{thread.number}/reviews")
    by_review: dict[int | None, list[Entry]] = {}
    for comment in every_page(thread, f"pulls/{thread.number}/comments"):
        by_review.setdefault(comment.get("pull_request_review_id"), []).append(review_comment_entry(comment))
    groups = [review_group(review, by_review.pop(review["id"], [])) for review in reviews]
    return groups + [[entry] for loose in by_review.values() for entry in loose]


def thread_entries(thread: Thread) -> tuple[dict[str, Any], list[Entry]]:
    issue = json.loads(gh("api", "--hostname", thread.host, f"repos/{thread.repo}/issues/{thread.number}"))
    description = Entry(
        "description", issue["created_at"], f"description by {login(issue)}", issue["html_url"], issue.get("body") or ""
    )
    comments = [
        [Entry("comment", comment["created_at"], f"comment by {login(comment)}", comment["html_url"], comment["body"] or "")]
        for comment in every_page(thread, f"issues/{thread.number}/comments")
    ]
    groups = comments + (review_groups(thread) if "pull_request" in issue else [])
    in_order = sorted(groups, key=lambda group: group[0].at)
    return issue, [description, *(entry for group in in_order for entry in group)]


def shown(entry: Entry) -> list[str]:
    lines = [f"{entry.indent}== {entry.heading} at {entry.at} ({entry.url})"]
    return lines + [f"{entry.indent}{line}" for line in (entry.body or "(no text)").splitlines()]


def counted(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def summary(issue: dict[str, Any], entries: list[Entry]) -> str:
    kinds = [entry.kind for entry in entries]
    counts = [counted(kinds.count("comment"), "comment")]
    if "pull_request" in issue:
        counts += [counted(kinds.count("review"), "review"), counted(kinds.count("review comment"), "review comment")]
    return f"Read the whole thread, every page: the description, {', '.join(counts)}."


def main() -> int:
    started_at = datetime.now(UTC)
    options = parsed_options()
    status, thread_url, seen = 0, "", []
    try:
        refuse_filters(options)
        thread = located(options)
        issue, entries = thread_entries(thread)
        thread_url, seen = issue["html_url"], [entry.url for entry in entries]
        say(f"{issue['title']} ({thread_url}), {issue['state']}")
        say(summary(issue, entries))
        for entry in entries:
            say("")
            say("\n".join(shown(entry)))
    except RefusedError as error:
        say(f"thread-read: {error}")
        status = 2
    except ReadError as error:
        say(f"thread-read: could not read the thread: {error}")
        status = 1
    record_run(thread_url, seen, sys.argv[1:], started_at, status)
    return status


def record_run(thread: str, seen: list[str], arguments: list[str], started_at: datetime, status: int) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "thread": thread,
        "seen": seen,
        "arguments": arguments,
        "started_at": started_at.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
        "exit_status": status,
    }
    try:
        with Path(path).open("a") as record:
            record.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"thread-read could not add its run to {RECORD} ({path}): {error}\n")


if __name__ == "__main__":
    sys.exit(main())

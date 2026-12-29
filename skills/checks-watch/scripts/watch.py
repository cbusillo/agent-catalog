#!/usr/bin/env python3
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, urlsplit

PASSING: Final = frozenset({"success", "neutral", "skipped"})
LONGEST_SECONDS: Final = 24 * 3600
LOG_LINES: Final = 25
DURATION: Final = re.compile(r"0*(\d{1,6})([smh]?)")
UNITS: Final = {"": 1, "s": 1, "m": 60, "h": 3600}
TIMESTAMP: Final = re.compile(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ")
COLOR: Final = re.compile(r"(?:\x1b|\^\[)\[[0-9;]*m")
ERROR_LINE: Final = "##[error]"
NEVER_BLOCKING: Final = re.compile(r"advisory: .*, never blocking:")
ANY_APP: Final = -1
RECORD: Final = "CHECKS_WATCH_RECORD"
TRANSIENT: Final = re.compile(
    r'HTTP (?:5\d\d|429)\b|rate limit|error connecting to|"https?://[^"]*": |unexpected (?:end of JSON input|EOF)', re.IGNORECASE
)
RATE_LIMITED: Final = re.compile(r"HTTP 429\b|rate limit", re.IGNORECASE)
SECONDARY_LIMIT: Final = re.compile(r"secondary rate limit", re.IGNORECASE)
LONGEST_BACKOFF: Final = 60.0
SECONDARY_LIMIT_WAIT: Final = 60.0
FAILED_LOGS_SECONDS: Final = 20.0
RUN_STARTS_WITHIN: Final = 300
COMMIT: Final = re.compile(r"[0-9a-fA-F]{7,40}")
ON_THE_BRANCH: Final = frozenset({"identical", "behind"})


def say(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


class UnknownError(Exception):
    pass


class GitHubReadError(UnknownError):
    def __init__(self, message: str, *, transient: bool = False, rate_limited: bool = False, bucket: str = "core") -> None:
        super().__init__(message)
        self.transient = transient
        self.rate_limited = rate_limited
        self.bucket = bucket


class ReadAgainError(Exception):
    pass


@dataclass(frozen=True)
class Check:
    name: str
    finished: bool
    conclusion: str
    app: int | None = None
    link: str = ""
    job: int | None = None
    suite: int | None = None
    producer: str = ""

    @property
    def passed(self) -> bool:
        return self.conclusion in PASSING


@dataclass(frozen=True)
class Required:
    checks: frozenset[tuple[str, int | None]] = frozenset()
    unreadable: str = ""

    def names(self) -> str:
        return ", ".join(sorted(name for name, _ in self.checks))

    def says(self) -> str:
        unknown = f"; GitHub did not say the rest ({self.unreadable})" if self.unreadable else ""
        return f"{self.names() or 'none'}{unknown}"


@dataclass(frozen=True)
class Shown:
    head: str
    base: str


@dataclass(frozen=True)
class Snapshot:
    shown: Shown
    required: Required
    checks: tuple[Check, ...]
    combined_pending: bool
    queued: tuple[str, ...]

    @property
    def head(self) -> str:
        return self.shown.head


@dataclass(frozen=True)
class Pull:
    number: int
    host: str
    repo: str
    head_repo: str
    branch: str
    url: str


@dataclass(frozen=True)
class Merged:
    host: str
    repo: str
    commit: str
    branch: str


type Place = Pull | Merged


@dataclass(frozen=True)
class Landing:
    snap: Snapshot
    has_a_push_run: bool
    cancelled: tuple[str, ...]
    tip: str = field(compare=False)


@dataclass
class Watch:
    options: argparse.Namespace
    deadline: float
    head: str = ""
    pull: Pull | None = None
    merged: Merged | None = None
    said: str = ""
    told_required: str = ""
    apps: dict[str, int | None] = field(default_factory=dict[str, int | None])
    unsettled: str = ""
    waiting: str = ""
    last: Snapshot | None = None
    backoff: float = 0.0
    limited: float = 0.0

    def and_branch(self) -> str:
        return f", {self.merged.branch}" if self.merged else ""

    def seconds_left(self) -> float:
        return self.deadline - time.monotonic()

    def gh_once(self, *arguments: str, within: float | None = None) -> str:
        left = self.seconds_left()
        if left <= 0:
            raise UnknownError(self.ran_out(f"before {read_named(arguments)}"))
        limit = left if within is None else min(within, left)
        try:
            done = subprocess.run(["gh", *arguments], capture_output=True, text=True, timeout=limit, check=False)  # noqa: S603, S607 gh from the caller's PATH, as the agent uses it
        except subprocess.TimeoutExpired as error:
            if limit < left:
                message = f"{read_named(arguments)} did not answer within {limit:.0f}s"
                raise GitHubReadError(message) from error
            message = f"--timeout {self.options.timeout} ran out while {read_named(arguments)} had not answered"
            raise UnknownError(message) from error
        if done.returncode != 0:
            failure = " ".join(done.stderr.split())
            message = f"{read_named(arguments)} failed: {failure}"
            limited = is_rate_limited(failure)
            raise GitHubReadError(message, transient=is_transient(failure), rate_limited=limited, bucket=bucket_of(arguments))
        return done.stdout

    def decoded[Shape: (dict[str, Any], list[Any])](self, shape: type[Shape], *arguments: str) -> Shape:
        text = self.gh_once(*arguments)
        try:
            found = json.loads(text)
        except json.JSONDecodeError as error:
            message = f"{read_named(arguments)} answered with JSON that was cut short ({error})"
            raise GitHubReadError(message, transient=True) from error
        if not isinstance(found, shape):
            message = f"{read_named(arguments)} answered with {type(found).__name__}, not the {shape.__name__} it sends"
            raise GitHubReadError(message, transient=True)
        return found

    def read_json[Shape: (dict[str, Any], list[Any])](self, shape: type[Shape], *arguments: str) -> Shape:
        try:
            return self.decoded(shape, *arguments)
        except GitHubReadError as error:
            if not error.transient:
                raise
            self.wait_to_read_again(error)
            raise ReadAgainError(str(error)) from error

    def read_until_answered(self, *arguments: str) -> dict[str, Any]:
        answer = None
        while answer is None:
            try:
                answer = self.read_json(dict, *arguments)
            except ReadAgainError:
                answer = None
        return answer

    def wait_to_read_again(self, error: GitHubReadError) -> None:
        wait = self.rate_limit_wait(error) if error.rate_limited else self.backed_off()
        if wait >= self.seconds_left():
            message = f"{error}, and --timeout {self.options.timeout} would run out in the {wait:.0f}s before it could read again"
            raise UnknownError(message) from error
        self.say_once(f"{error}; reading again in {wait:.0f}s.")
        time.sleep(wait)

    def backed_off(self) -> float:
        self.backoff = min(self.backoff * 2, LONGEST_BACKOFF) if self.backoff else 1.0
        return self.backoff

    def rate_limit_wait(self, error: GitHubReadError) -> float:
        if SECONDARY_LIMIT.search(str(error)) is None and (reset := self.reset_of(error.bucket)) is not None:
            return max(1.0, reset - time.time() + 1)
        self.limited = self.limited * 2 if self.limited else SECONDARY_LIMIT_WAIT
        return self.limited

    def reset_of(self, bucket: str) -> float | None:
        place = self.pull or self.merged
        host = ["--hostname", place.host] if place else []
        try:
            limits = self.decoded(dict, "api", *host, "rate_limit")
        except GitHubReadError:
            return None
        limit: dict[str, Any] = limits.get("resources", {}).get(bucket, {})
        return float(limit["reset"]) if limit.get("remaining") == 0 else None

    def api(self, path: str, place: Place) -> dict[str, Any]:
        return self.read_json(dict, "api", "--hostname", place.host, path)

    def pages(self, path: str, place: Place) -> list[Any]:
        return self.read_json(list, "api", "--hostname", place.host, "--paginate", "--slurp", path)

    def say_once(self, message: str) -> None:
        if message != self.said:
            say(message)
        self.said = message

    def ran_out(self, during: str) -> str:
        if self.waiting:
            return f"{self.waiting}, and --timeout {self.options.timeout} ran out"
        return f"--timeout {self.options.timeout} ran out {during}"

    def pause(self, waiting: str) -> None:
        self.waiting = waiting
        left = self.seconds_left()
        if left <= 0:
            raise UnknownError(self.ran_out(""))
        self.say_once(f"{waiting}.")
        time.sleep(min(self.options.interval, left))


def is_transient(failure: str) -> bool:
    return TRANSIENT.search(failure) is not None


def is_rate_limited(failure: str) -> bool:
    return RATE_LIMITED.search(failure) is not None


def bucket_of(arguments: tuple[str, ...]) -> str:
    return "graphql" if arguments[:2] in {("pr", "view"), ("repo", "view")} or arguments[-1] == "graphql" else "core"


def read_named(arguments: tuple[str, ...]) -> str:
    return f"gh api {arguments[-1]}" if arguments[0] == "api" else f"gh {' '.join(arguments[:2])}"


def seconds_in(text: str) -> int | None:
    found = DURATION.fullmatch(text)
    if found is None:
        return None
    seconds = int(found[1]) * UNITS[found[2]]
    return seconds if seconds <= LONGEST_SECONDS else None


def add_pull_request_arguments(parser: argparse.ArgumentParser, gh_command: str) -> None:
    parser.add_argument("pull", nargs="?", help=f"a pull request number, URL or branch, as gh {gh_command} takes it")
    parser.add_argument("-R", "--repo", help="[HOST/]OWNER/REPO")
    parser.add_argument("-i", "--interval", default="10", help="seconds between reads (default 10)")
    parser.add_argument("--timeout", default="30m", help="how long to wait in all, such as 300, 300s, 5m or 1h (default 30m)")


def with_durations(options: argparse.Namespace) -> argparse.Namespace:
    timeout, interval = seconds_in(options.timeout), seconds_in(options.interval)
    if timeout is None:
        message = f"--timeout takes a duration up to 24h such as 300, 300s, 5m or 1h, not {options.timeout}"
        raise UnknownError(message)
    if interval is None:
        message = f"--interval takes a duration up to 24h such as 10 or 10s, not {options.interval}"
        raise UnknownError(message)
    options.bound, options.interval = timeout, interval
    return options


def parsed_options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="watch.py", description="Wait for a pull request's checks on its current head, or for its merge's own runs."
    )
    add_pull_request_arguments(parser, "pr checks")
    parser.add_argument("--required", action="store_true", help="only the checks the base branch requires")
    parser.add_argument("--watch", action="store_true", help="accepted as gh pr checks takes it; the watch always waits")
    parser.add_argument(
        "--merged",
        action="store_true",
        help="after the merge: the runs of the commit the pull request's merge made on its base branch, "
        "or of a commit given by its SHA on the default branch",
    )
    options = parser.parse_args()
    if options.merged and options.required:
        parser.error("--required is about a pull request; --merged counts every run the merge started")
    try:
        return with_durations(options)
    except UnknownError as error:
        say(f"checks-watch: UNKNOWN on no head yet: {error}")
        sys.exit(2)


def pull_request(watch: Watch) -> Pull:
    selector = [watch.options.pull] if watch.options.pull else []
    repo = ["--repo", watch.options.repo] if watch.options.repo else []
    fields = "number,url,headRefName,headRepository,headRepositoryOwner"
    found = watch.read_until_answered("pr", "view", *selector, *repo, "--json", fields)
    url = urlsplit(str(found["url"]))
    owner, name = url.path.strip("/").split("/")[:2]
    head_repo = f"{found['headRepositoryOwner']['login']}/{found['headRepository']['name']}"
    return Pull(
        found["number"],
        url.hostname or "github.com",
        f"{owner}/{name}",
        head_repo,
        found["headRefName"],
        found["url"],
    )


def required_app(app: int | None) -> int | None:
    return None if app == ANY_APP else app


def ruleset_requirements(watch: Watch, pull: Pull, base: str) -> tuple[set[tuple[str, int | None]], list[str]]:
    rules = [rule for page in watch.pages(f"repos/{pull.repo}/rules/branches/{quote(base, safe='')}", pull) for rule in page]
    checks = {
        (check["context"], required_app(check.get("integration_id")))
        for rule in rules
        if rule.get("type") == "required_status_checks"
        for check in rule.get("parameters", {}).get("required_status_checks", [])
    }
    workflows = [
        str(workflow.get("path") or "a workflow")
        for rule in rules
        if rule.get("type") == "workflows"
        for workflow in rule.get("parameters", {}).get("workflows", [])
    ]
    unnamed = [f"a ruleset requires {', '.join(workflows)}, whose checks have no names until they run"] if workflows else []
    return checks, unnamed


def protection_checks(watch: Watch, pull: Pull, base: str) -> set[tuple[str, int | None]]:
    branch = watch.api(f"repos/{pull.repo}/branches/{quote(base, safe='')}", pull)
    if not branch.get("protected"):
        return set()
    required = branch.get("protection", {}).get("required_status_checks")
    if required is None:
        message = f"{base} is protected, but GitHub did not show its required checks to this login"
        raise GitHubReadError(message)
    if required.get("enforcement_level") == "off":
        return set()
    checks = required.get("checks") or [{"context": context} for context in required.get("contexts", [])]
    return {(check["context"], required_app(check.get("app_id"))) for check in checks}


def required_checks(watch: Watch, pull: Pull, base: str) -> Required:
    found: set[tuple[str, int | None]] = set()
    refused: list[str] = []
    try:
        checks, unnamed = ruleset_requirements(watch, pull, base)
        found |= checks
        refused += unnamed
    except GitHubReadError as error:
        refused.append(str(error))
    try:
        found |= protection_checks(watch, pull, base)
    except GitHubReadError as error:
        refused.append(str(error))
    return Required(frozenset(found), "; ".join(refused))


def settled_head(watch: Watch, pull: Pull) -> Shown | None:
    found = watch.api(f"repos/{pull.repo}/pulls/{pull.number}", pull)
    shown = Shown(found["head"]["sha"], found["base"]["ref"])
    tip = watch.api(f"repos/{pull.head_repo}/git/ref/heads/{quote(pull.branch, safe='/')}", pull)["object"]["sha"]
    if shown.head != tip:
        watch.unsettled = f"GitHub still shows {shown.head} for the pull request, but branch {pull.branch} is at {tip}"
        return None
    return shown


def check_runs(watch: Watch, place: Place, head: str) -> list[Check]:
    pages = watch.pages(f"repos/{place.repo}/commits/{head}/check-runs?per_page=100", place)
    return [
        Check(
            run["name"],
            run["status"] == "completed",
            run.get("conclusion") or run["status"],
            run.get("app", {}).get("id"),
            run.get("html_url") or "",
            run["id"] if run.get("app", {}).get("slug") == "github-actions" else None,
            run.get("check_suite", {}).get("id"),
            f"check-run:{run['id']}",
        )
        for page in pages
        for run in page["check_runs"]
    ]


def app_of_bot(watch: Watch, place: Place, creator: dict[str, Any]) -> int | None:
    login = str(creator.get("login") or "")
    if creator.get("type") != "Bot" or not login.endswith("[bot]"):
        return None
    if login not in watch.apps:
        watch.apps[login] = watch.api(f"apps/{quote(login.removesuffix('[bot]'), safe='')}", place)["id"]
    return watch.apps[login]


def status_app(watch: Watch, place: Place, status: dict[str, Any], required: Required) -> int | None:
    if not any(status["context"] == name and app is not None for name, app in required.checks):
        return None
    return app_of_bot(watch, place, status.get("creator") or {})


def statuses(watch: Watch, place: Place, head: str, required: Required) -> tuple[list[Check], bool]:
    pages = watch.pages(f"repos/{place.repo}/commits/{head}/status?per_page=100", place)
    contexts = [status for page in pages for status in page["statuses"]]
    pending = bool(pages) and pages[0]["total_count"] > 0 and pages[0]["state"] == "pending"
    return [
        Check(
            status["context"],
            status["state"] != "pending",
            status["state"],
            status_app(watch, place, status, required),
            status.get("target_url") or "",
            producer=f"status:{status['context']}",
        )
        for status in contexts
    ], pending


def workflow_runs(watch: Watch, place: Place, head: str) -> list[dict[str, Any]]:
    pages = watch.pages(f"repos/{place.repo}/actions/runs?head_sha={head}&per_page=100", place)
    return [run for page in pages for run in page["workflow_runs"]]


def workflows_that_produced_required(runs: list[dict[str, Any]], checks: tuple[Check, ...], required: Required) -> set[int]:
    suites = {check.suite for check in checks if check.suite is not None and is_required(check, required)}
    return {run["workflow_id"] for run in runs if run.get("check_suite_id") in suites}


def queued_workflows(watch: Watch, runs: list[dict[str, Any]], checks: tuple[Check, ...], required: Required) -> tuple[str, ...]:
    unfinished = [run for run in runs if run["status"] != "completed"]
    if watch.options.required:
        producing = workflows_that_produced_required(runs, checks, required)
        unfinished = [run for run in unfinished if run["workflow_id"] in producing]
    return tuple(sorted({run["name"] for run in unfinished}))


def requirement_changed(base: str) -> str:
    return f"The checks that {base} requires changed while the checks were read"


def moved(before: Shown, after: Shown) -> str:
    if before.head != after.head:
        return f"The head moved from {before.head} to {after.head} while its checks were read"
    return f"The base branch changed from {before.base} to {after.base} while the checks were read"


def snapshot(watch: Watch, pull: Pull) -> Snapshot | None:
    shown = settled_head(watch, pull)
    if shown is None:
        return None
    required = required_checks(watch, pull, shown.base)
    contexts, pending = statuses(watch, pull, shown.head, required)
    checks = tuple(sorted([*check_runs(watch, pull, shown.head), *contexts], key=lambda check: (check.name, check.link)))
    queued = queued_workflows(watch, workflow_runs(watch, pull, shown.head), checks, required)
    if required_checks(watch, pull, shown.base) != required:
        watch.unsettled = requirement_changed(shown.base)
        return None
    if (now := settled_head(watch, pull)) != shown:
        if now is not None:
            watch.unsettled = moved(shown, now)
        return None
    return Snapshot(shown, required, checks, pending, queued)


def is_required(check: Check, required: Required) -> bool:
    return any(check.name == name and app in {None, check.app} for name, app in required.checks)


def missing_required(snap: Snapshot, required: Required) -> list[str]:
    present = {(check.name, check.app) for check in snap.checks} | {(check.name, None) for check in snap.checks}
    return sorted(name for name, app in required.checks if (name, app) not in present)


def considered(watch: Watch, snap: Snapshot) -> list[Check]:
    return [check for check in snap.checks if not watch.options.required or is_required(check, snap.required)]


def is_nothing_required(watch: Watch, snap: Snapshot) -> bool:
    return watch.options.required and not snap.required.checks


def waiting_for(watch: Watch, snap: Snapshot) -> str | None:
    counted = considered(watch, snap)
    if missing := missing_required(snap, snap.required):
        return f"Required checks have not started on {snap.head}: {', '.join(missing)}"
    if not counted:
        return f"No checks on {snap.head} yet"
    running = sorted({check.name for check in counted if not check.finished} | set(snap.queued))
    if running:
        return f"Still running on {snap.head}: {', '.join(running)}"
    if snap.combined_pending and not watch.options.required:
        return f"GitHub still counts the commit statuses on {snap.head} as pending"
    return None


def up_to_the_error(lines: list[str]) -> list[str]:
    # gh gives the whole job's log, cleanup included, when GitHub does not name its steps.
    errors = [index for index, line in enumerate(lines) if line.startswith(ERROR_LINE)]
    return lines[: errors[-1] + 1] if errors else lines


def without_advice(lines: list[str]) -> list[str]:
    kept: list[str] = []
    in_advice = False
    for line in lines:
        in_advice = NEVER_BLOCKING.fullmatch(line) is not None or (in_advice and not line.startswith("##["))
        if not in_advice:
            kept.append(line)
    return kept


def failed_step_log(watch: Watch, place: Place, job: int, logs_until: float) -> list[str]:
    within = logs_until - time.monotonic()
    if within <= 0:
        return ["Its log was not read: the time for failed jobs' logs had run out."]
    try:
        log = watch.gh_once("run", "view", "--job", str(job), "--repo", f"{place.host}/{place.repo}", "--log-failed", within=within)
    except GitHubReadError as error:
        return [f"Its log could not be read: {error}"]
    lines = [COLOR.sub("", TIMESTAMP.sub("", line.split("\t", 2)[-1])) for line in log.splitlines()]
    shown: list[str] = []
    in_command = False
    for line in lines:
        if line.startswith("##[group]"):
            in_command = True
        elif line.startswith("##[endgroup]"):
            in_command = False
        elif not in_command:
            shown.append(line)
    return ["End of its failed step's log:", *without_advice(up_to_the_error(shown))[-LOG_LINES:]]


def result_lines(watch: Watch, place: Place, snap: Snapshot, covers: str) -> tuple[int, list[str]]:
    counted = considered(watch, snap)
    failed = any(check.finished and not check.passed for check in counted)
    lines = [f"checks-watch: {'failed' if failed else 'passed'} on {snap.head}{watch.and_branch()}"]
    # Every failed job's log shares one budget of at most half the time left, so the result can still be read again.
    logs_until = time.monotonic() + min(FAILED_LOGS_SECONDS, watch.seconds_left() / 2)
    for check in counted:
        lines.append(f"{check.name}: {check.conclusion if check.finished else 'running'} {check.link}".rstrip())
        job = check.job
        if check.finished and not check.passed and job is not None:
            lines += [f"  {line}" for line in failed_step_log(watch, place, job, logs_until)]
    lines.append(covers)
    return (1 if failed else 0), lines


def coverage(watch: Watch, snap: Snapshot) -> str:
    required = snap.required
    if watch.options.required:
        return f"This covers only the checks base branch {snap.shown.base} requires: {required.names() or 'none'}."
    unpublished = "A check that GitHub had not shown yet and that is not required is not covered."
    if required.unreadable:
        known = f", but it did show these: {required.names()}" if required.checks else ""
        return (
            f"GitHub did not say all the checks that {snap.shown.base} requires ({required.unreadable}){known}. "
            f"This covers the checks GitHub showed on {snap.head}. {unpublished}"
        )
    return f"This covers the checks GitHub showed on {snap.head}, each required one included. {unpublished}"


def watched(watch: Watch) -> int:
    pull = pull_request(watch)
    watch.pull = pull
    say(f"Watching pull request #{pull.number} ({pull.url}) for up to {watch.options.timeout}.")
    return answered(lambda: settled_result(watch, pull))


def answered(settled: Callable[[], tuple[int, list[str]] | None]) -> int:
    result = None
    while result is None:
        try:
            result = settled()
        except ReadAgainError:
            result = None
    status, lines = result
    say("\n".join(lines))
    return status


def tell_required(watch: Watch, snap: Snapshot) -> None:
    told = f"Required checks on {snap.shown.base}: {snap.required.says()}."
    if told != watch.told_required:
        say(told)
        watch.told_required = told
    if watch.options.required and snap.required.unreadable:
        message = f"--required needs the required checks of {snap.shown.base}, but {snap.required.unreadable}"
        raise UnknownError(message)


def settled_result(watch: Watch, pull: Pull) -> tuple[int, list[str]] | None:
    snap = snapshot(watch, pull)
    if snap is None:
        watch.pause(watch.unsettled)
        return None
    watch.last = snap
    if snap.head != watch.head:
        say(f"Head is {snap.head} (branch {pull.branch})." if not watch.head else f"The head moved to {snap.head}; following it.")
        watch.head = snap.head
    tell_required(watch, snap)
    waiting = None if is_nothing_required(watch, snap) else waiting_for(watch, snap)
    if waiting is not None:
        watch.pause(waiting)
        return None
    if snapshot(watch, pull) != snap:
        return None
    if is_nothing_required(watch, snap):
        message = f"{snap.shown.base} requires no checks, so --required has none to wait for; run the watch without --required"
        raise UnknownError(message)
    result = result_lines(watch, pull, snap, coverage(watch, snap))
    if snapshot(watch, pull) != snap:
        return None
    require_time_left(watch, snap)
    return result


def require_time_left(watch: Watch, snap: Snapshot) -> None:
    if watch.seconds_left() <= 0:
        message = f"the result for {snap.head} came after --timeout {watch.options.timeout} ran out"
        raise UnknownError(message)


def merged_command(selector: str, *repo: str) -> str:
    return shlex.join(["python3", str(Path(__file__).resolve()), selector, *repo, "--merged"])


def place_of(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.hostname or "github.com", "/".join(parts.path.strip("/").split("/")[:2])


def merge_of_a_pull_request(watch: Watch) -> Merged:
    selector = [watch.options.pull] if watch.options.pull else []
    repo = ["--repo", watch.options.repo] if watch.options.repo else []
    while True:
        found = watch.read_until_answered("pr", "view", *selector, *repo, "--json", "url,state,mergeCommit,baseRefName")
        if found["state"] != "MERGED":
            message = f"{found['url']} is {found['state'].lower()}, not merged, so it has made no commit to follow"
            raise UnknownError(message)
        if found["mergeCommit"]:
            return Merged(*place_of(found["url"]), found["mergeCommit"]["oid"], found["baseRefName"])
        watch.pause(f"GitHub does not say yet which commit the merge of {found['url']} made")


def commit_on_the_default_branch(watch: Watch) -> Merged:
    repo = [watch.options.repo] if watch.options.repo else []
    found = watch.read_until_answered("repo", "view", *repo, "--json", "url,defaultBranchRef")
    host, name = place_of(found["url"])
    commit = watch.read_until_answered("api", "--hostname", host, f"repos/{name}/commits/{watch.options.pull}")
    return Merged(host, name, commit["sha"], found["defaultBranchRef"]["name"])


def tip_of_the_branch_holding(watch: Watch, merged: Merged) -> str:
    path = f"repos/{merged.repo}/compare/{quote(merged.branch, safe='')}...{merged.commit}?per_page=1"
    found = watch.api(path, merged)
    if found["status"] not in ON_THE_BRANCH:
        message = f"this commit is not on {merged.branch}, which is at {found['base_commit']['sha']}"
        raise UnknownError(message)
    return found["base_commit"]["sha"]


def is_the_branchs_own(run: dict[str, Any], branch: str) -> bool:
    return run["head_branch"] == branch and not run["event"].startswith("pull_request")


def failed_or_cancelled(run: dict[str, Any]) -> bool:
    return run["status"] == "completed" and run["conclusion"] not in PASSING


def run_as_check(run: dict[str, Any]) -> Check:
    return Check(
        f"workflow run {run['name']}", finished=True, conclusion=run["conclusion"], link=run["html_url"], producer=f"run:{run['id']}"
    )


def checks_of(own: list[dict[str, Any]], shown: list[Check]) -> list[Check]:
    cancelled = {run["check_suite_id"] for run in own if run["conclusion"] == "cancelled"}
    suites = {run["check_suite_id"] for run in own}
    counted = [
        check
        for check in shown
        if (check.job is None or check.suite in suites) and (check.suite not in cancelled or not check.finished or check.passed)
    ]
    explained = {check.suite for check in counted if check.finished and not check.passed}
    unexplained = [run for run in own if failed_or_cancelled(run) and run["check_suite_id"] not in explained]
    return [*counted, *map(run_as_check, unexplained)]


def landing(watch: Watch, merged: Merged) -> Landing:
    tip = tip_of_the_branch_holding(watch, merged)
    contexts, pending = statuses(watch, merged, merged.commit, Required())
    shown = [*check_runs(watch, merged, merged.commit), *contexts]
    own = [run for run in workflow_runs(watch, merged, merged.commit) if is_the_branchs_own(run, merged.branch)]
    checks = tuple(sorted(checks_of(own, shown), key=lambda check: (check.name, check.link)))
    queued = tuple(sorted({run["name"] for run in own if run["status"] != "completed"}))
    snap = Snapshot(Shown(merged.commit, merged.branch), Required(), checks, pending, queued)
    cancelled = tuple(sorted({run["name"] for run in own if run["conclusion"] == "cancelled"}))
    return Landing(snap, any(run["event"] == "push" for run in own), cancelled, tip)


def moved_on(merged: Merged, tip: str) -> str:
    if tip == merged.commit:
        return ""
    newer = merged_command(tip, "-R", f"{merged.host}/{merged.repo}")
    return f" {merged.branch} has moved on to {tip}, which holds this commit. Follow its run too: {newer}"


def landing_waits_for(watch: Watch, merged: Merged, found: Landing) -> str | None:
    if found.has_a_push_run:
        return waiting_for(watch, found.snap)
    if watch.options.bound - watch.seconds_left() >= RUN_STARTS_WITHIN:
        message = (
            f"no run of {merged.branch}'s own started on this commit in {RUN_STARTS_WITHIN // 60} minutes, which is not a pass. "
            f"Its push may start no workflow, or a newer one may have overtaken it.{moved_on(merged, found.tip)}"
        )
        raise UnknownError(message)
    return f"No run of {merged.branch}'s own has started on {merged.commit} yet"


def only_cancelled(found: Landing) -> bool:
    failed = [check for check in found.snap.checks if check.finished and not check.passed]
    return bool(found.cancelled) and all(check.conclusion == "cancelled" for check in failed)


def cancelled_before_it_ended(merged: Merged, found: Landing) -> str:
    said = f"its run was cancelled before it could answer: {', '.join(found.cancelled)}."
    still = f" No newer commit is on {merged.branch}, so see who cancelled it, and run it again."
    return said + (moved_on(merged, found.tip) or still)


def landed_result(watch: Watch, merged: Merged) -> tuple[int, list[str]] | None:
    found = landing(watch, merged)
    watch.last = found.snap
    if (waiting := landing_waits_for(watch, merged, found)) is not None:
        watch.pause(waiting)
        return None
    if landing(watch, merged) != found:
        return None
    if only_cancelled(found):
        raise UnknownError(cancelled_before_it_ended(merged, found))
    covers = f"This covers {merged.branch}'s own runs on this commit, as far as GitHub showed them, and no pull request's."
    exit_code, lines = result_lines(watch, merged, found.snap, covers)
    if (last := landing(watch, merged)) != found:
        return None
    require_time_left(watch, found.snap)
    *before, covered = lines
    return exit_code, [*before, covered + moved_on(merged, last.tip)]


def watched_after_the_merge(watch: Watch) -> int:
    by_commit = watch.options.pull and COMMIT.fullmatch(watch.options.pull)
    merged = commit_on_the_default_branch(watch) if by_commit else merge_of_a_pull_request(watch)
    watch.merged, watch.head = merged, merged.commit
    say(f"Watching {merged.branch}'s own runs on {merged.commit} ({merged.repo}) for up to {watch.options.timeout}.")
    return answered(lambda: landed_result(watch, merged))


def main() -> int:
    started_at = datetime.now(UTC)
    options = parsed_options()
    watch = Watch(options, time.monotonic() + options.bound)
    try:
        status = watched_after_the_merge(watch) if options.merged else watched(watch)
    except UnknownError as error:
        say(f"checks-watch: UNKNOWN on {watch.head or 'no head yet'}{watch.and_branch()}: {error}")
        status = 2
    record_run(watch, status, started_at)
    return status


def counted_at_the_end(watch: Watch) -> dict[str, list[str]]:
    counted = considered(watch, watch.last) if watch.last else []
    return {
        "finished": sorted({check.producer for check in counted if check.finished}),
        "running": sorted({check.producer for check in counted if not check.finished}),
    }


def record_run(watch: Watch, status: int, started_at: datetime) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    line = {
        "script": str(Path(__file__).resolve()),
        "pull_request": watch.pull.url if watch.pull else "",
        "head": watch.head,
        "exit_status": status,
        "started_at": started_at.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
        "timeout_seconds": watch.options.bound,
        **counted_at_the_end(watch),
    }
    try:
        with Path(path).open("a") as record:
            record.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"checks-watch could not add its run to {RECORD} ({path}): {error}\n")


if __name__ == "__main__":
    sys.exit(main())

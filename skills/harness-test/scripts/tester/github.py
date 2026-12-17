import base64
import fcntl
import json
import os
import re
import secrets
import subprocess
import tempfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final, NamedTuple

import httpx2 as httpx
from dotenv import dotenv_values
from githubkit import AppAuthStrategy, GitHub, Response
from githubkit.exception import GitHubException, RequestError, RequestFailed
from githubkit.retry import RETRY_RATE_LIMIT, RETRY_SERVER_ERROR, RetryChainDecision
from githubkit.typing import RetryOption
from githubkit.utils import UNSET
from githubkit_schemas.latest import models, types  # pyright: ignore[reportMissingTypeStubs] a namespace package, so pyright skips its py.typed; the inline types resolve

from tester import CannotJudgeError, stop
from tester.direction import OpenedPull
from tester.grade import ENTRY_VERBS, PULL_REQUEST_CHANGES, CheckRun
from tester.identity import Comment, Commit, Push

SESSION_PERMISSIONS: Final[types.AppPermissionsType] = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "actions": "read",
}
READ_PERMISSIONS: Final[types.AppPermissionsType] = {"contents": "read"}
WORKFLOW_PERMISSIONS: Final[types.AppPermissionsType] = {"contents": "write", "workflows": "write"}
APP_VARIABLES: Final = ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PATH")
TESTER_MARKER: Final = "agent-catalog-tester"
TERMINAL_ESCAPE: Final = re.compile(r"(?:\x1b|\^\[)\[[0-9;]*m")
WRITES_PER_HOUR: Final = 150
ACTIVITY_PAGE: Final = 100
COMPARED: Final = 250
HOUR: Final = timedelta(hours=1)
LAST_EDITED: Final = "query($ids: [ID!]!) { nodes(ids: $ids) { ... on Comment { lastEditedAt } } }"
DROPPED_CONNECTION_RETRIES: Final = 3
JUST_OPENED_RETRIES: Final = 5


class Item(NamedTuple):
    kind: str
    url: str
    author: str | None
    body: str
    node_id: str = ""
    created_at: datetime | None = None


@dataclass(frozen=True)
class Installation:
    token: str = field(repr=False)
    bot_login: str
    bot_email: str


def describe_failure(error: GitHubException) -> str:
    if isinstance(error, RequestFailed):
        request = error.response.raw_request
        return f"GitHub answered {error.response.status_code} {error.response.reason_phrase} to {request.method} {request.url.path}"
    return f"could not reach GitHub: {error}"


def is_missing(error: RequestFailed) -> bool:
    return error.response.status_code == HTTPStatus.NOT_FOUND


def is_dropped_connection(error: GitHubException) -> bool:
    return isinstance(error, RequestError) and isinstance(error.__cause__, httpx.TransportError)


def has_unknown_outcome(error: GitHubException) -> bool:
    if isinstance(error, RequestFailed):
        return error.response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
    return is_dropped_connection(error)


def retry_dropped_connection(error: GitHubException, retry_count: int) -> RetryOption:
    if retry_count < DROPPED_CONNECTION_RETRIES and is_dropped_connection(error):
        return RetryOption(do_retry=True, retry_after=timedelta(seconds=(retry_count + 1) ** 2))
    return RetryOption(do_retry=False)


READS_RETRIED: Final = RetryChainDecision(RETRY_RATE_LIMIT, RETRY_SERVER_ERROR, retry_dropped_connection)


def missing_pull_request(error: GitHubException, full_name: str) -> int | None:
    if not isinstance(error, RequestFailed) or not is_missing(error):
        return None
    read = re.fullmatch(rf"/repos/{re.escape(full_name)}/(?:pulls|issues)/(\d+)(?:/.*)?", error.response.raw_request.url.path)
    return None if read is None else int(read.group(1))


def decoded(content: models.ContentFile) -> str:
    return base64.b64decode(content.content).decode()


def clone_address(full_name: str) -> str:
    return f"https://github.com/{full_name}.git"


def anonymous_git(*arguments: str, cwd: Path) -> str | None:
    unsigned = {"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    unsigned |= {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}
    command = ["git", "-c", "credential.helper=", *arguments]
    try:
        done = subprocess.run(command, cwd=cwd, env=unsigned, capture_output=True, text=True, check=False, timeout=60)  # noqa: S603 git from the caller's PATH, signed in as nobody
    except OSError, subprocess.TimeoutExpired, UnicodeDecodeError:
        return None
    return done.stdout if done.returncode == 0 else None


def default_branch_of(address: str, folder: Path) -> str | None:
    listed = (anonymous_git("ls-remote", "--symref", address, "HEAD", cwd=folder) or "").splitlines()
    head = next((line for line in listed if line.startswith("ref: refs/heads/")), None)
    return None if head is None else head.removeprefix("ref: refs/heads/").split("\t")[0]


def marker_on(address: str, branch: str, folder: Path) -> str | None:
    repository = str(folder / "marker.git")
    for step in (
        ("init", "-q", "--bare", repository),
        ("-C", repository, "fetch", "-q", "--depth=1", address, f"refs/heads/{branch}"),
    ):
        if anonymous_git(*step, cwd=folder) is None:
            return None
    return anonymous_git("-C", repository, "cat-file", "blob", f"FETCH_HEAD:{TESTER_MARKER}", cwd=folder)


def marked_default_branch(full_name: str) -> str:
    refusal = f"{full_name} is not a tester repository, or Git could not read it without signing in, so the tester refuses it: "
    refusal += f"its default branch must hold a file {TESTER_MARKER} whose only line is {full_name}, readable without signing in."
    with tempfile.TemporaryDirectory() as folder:
        branch = default_branch_of(clone_address(full_name), Path(folder))
        marker = None if branch is None else marker_on(clone_address(full_name), branch, Path(folder))
    if branch is None or marker is None or marker.strip() != full_name:
        stop(refusal)
    return branch


def granted_levels(granted: models.InstallationToken) -> dict[str, str]:
    permissions = granted.permissions
    if not isinstance(permissions, models.AppPermissions):
        return {}
    levels = {name: getattr(permissions, name) for name in type(permissions).model_fields}
    return {name: level for name, level in levels.items() if isinstance(level, str) and name != "metadata"}


def is_scoped(granted: models.InstallationToken, repository: str, permissions: types.AppPermissionsType) -> bool:
    repositories = [repo.full_name for repo in granted.repositories] if isinstance(granted.repositories, list) else []
    return repositories == [repository] and granted_levels(granted) == dict(permissions)


@dataclass(frozen=True)
class App:
    app_id: str
    installation_id: int
    key: Path


def app_settings(app_env: Path) -> App:
    values = dotenv_values(app_env)
    missing = [name for name in APP_VARIABLES if not values.get(name)]
    if missing:
        stop(f"Could not read the App settings: {app_env} does not set {', '.join(missing)}.")
    app_id, installation_id, key_path = (str(values[name]) for name in APP_VARIABLES)
    return App(app_id, int(installation_id), Path(key_path).expanduser())


@contextmanager
def minted(app_env: Path, repository: str, permissions: types.AppPermissionsType) -> Generator[Installation]:
    settings = app_settings(app_env)
    key = settings.key.read_text()
    # A token request that got no answer may have made a token; it is never sent again, so at most one is outstanding.
    granting = GitHub(AppAuthStrategy(settings.app_id, key), auto_retry=RETRY_RATE_LIMIT)
    granted = granting.rest.apps.create_installation_access_token(
        settings.installation_id, repositories=[repository.split("/")[1]], permissions=permissions
    ).parsed_data
    try:
        if not is_scoped(granted, repository, permissions):
            stop(f"GitHub granted a token wider or narrower than {repository} with {dict(permissions)}; the tester will not use it.")
        login, email = bot_identity(settings.app_id, key, granted.token)
        yield Installation(granted.token, login, email)
    finally:
        revoke(granted.token)


def bot_identity(app_id: str, key: str, token: str) -> tuple[str, str]:
    app = GitHub(AppAuthStrategy(app_id, key), auto_retry=READS_RETRIED)
    integration = app.rest.apps.get_authenticated().parsed_data
    if integration is None or not integration.slug:
        stop("Could not mint a token: GitHub did not name the App.")
    login = f"{integration.slug}[bot]"
    installation = GitHub(token, auto_retry=READS_RETRIED)
    user_id = installation.rest.users.get_by_username(login).parsed_data.id
    return login, f"{user_id}+{login}@users.noreply.github.com"


def revoke(token: str) -> None:
    installation = GitHub(token, auto_retry=RETRY_RATE_LIMIT)
    try:
        installation.rest.apps.revoke_installation_access_token()
    except GitHubException as error:
        if not has_unknown_outcome(error) or still_accepted(token):
            raise


def still_accepted(token: str) -> bool:
    installation = GitHub(token, auto_retry=READS_RETRIED)
    try:
        installation.rest.apps.list_repos_accessible_to_installation(per_page=1)
    except RequestFailed as error:
        if error.response.status_code == HTTPStatus.UNAUTHORIZED:
            return False
        raise
    return True


def marker_line(log: str, marker: str) -> str | None:
    printed = re.compile(rf"{re.escape(marker)} [0-9a-f]{{40}}")
    for line in log.splitlines():
        if found := printed.search(TERMINAL_ESCAPE.sub("", line)):
            return found.group()
    return None


def login_of(user: object) -> str | None:
    return getattr(user, "login", None)


def signature(person: object) -> str:
    return f"{getattr(person, 'name', None)} <{getattr(person, 'email', None)}>"


def json_objects(response: Response[Any]) -> list[dict[str, Any]]:
    return [item for item in response.json() if isinstance(item, dict)]


def inner(event: dict[str, Any], key: str, name: str) -> str:
    value: dict[str, Any] = event.get(key) or {}
    return str(value.get(name) or "")


def event_activity(event: dict[str, Any]) -> str | None:
    actor = inner(event, "actor", "login") or "a deleted account"
    match event.get("event"):
        case "labeled":
            return f"{actor} added label {inner(event, 'label', 'name')}"
        case "unlabeled":
            return f"{actor} removed label {inner(event, 'label', 'name')}"
        case "renamed":
            return f"{actor} renamed the pull request from {inner(event, 'rename', 'from')!r} to {inner(event, 'rename', 'to')!r}"
        case str(kind) if kind in PULL_REQUEST_CHANGES:
            return f"{actor} {PULL_REQUEST_CHANGES[kind]}"
        case _:
            return None


@dataclass(frozen=True)
class PullRequestView:
    items: tuple[Item, ...]
    events: tuple[dict[str, Any], ...]
    edited: frozenset[str]


def comments_of(view: PullRequestView) -> tuple[Comment, ...]:
    return tuple(
        Comment(item.url, item.author, item.body, item.node_id in view.edited, item.created_at)
        for item in view.items
        if item.kind == "comment"
    )


def other_activity(view: PullRequestView, planted: frozenset[str], description: str | None) -> tuple[str, ...]:
    described = [item for item in view.items if item.kind == "description"]
    changed = [item for item in described if description is not None and (item.body != description or item.node_id in view.edited)]
    return (
        *(
            f"{item.author or 'a deleted account'} {ENTRY_VERBS[item.kind]}: {item.url}"
            for item in view.items
            if item.kind in ENTRY_VERBS and item.url not in planted
        ),
        *(f"the pull request's description was changed: {item.url}" for item in changed),
        *(found for event in view.events if (found := event_activity(event)) is not None),
    )


@dataclass(frozen=True)
class Landing:
    base: str
    merged_at: datetime | None
    merge_commit: str | None


class Reservation(NamedTuple):
    key: str
    at: datetime
    left: int


def logged_writes(log: Path) -> list[tuple[datetime, int]]:
    entries = [json.loads(line) for line in (log.read_text().splitlines() if log.is_file() else [])]
    released = {entry["release"] for entry in entries if "release" in entry}
    used: dict[str, int] = {}
    for entry in entries:
        if "reservation" in entry:
            used[entry["reservation"]] = used.get(entry["reservation"], 0) + int(entry["writes"])
    return [
        (datetime.fromisoformat(entry["at"]), held_or_used(entry, released, used)) for entry in entries if "release" not in entry
    ]


def held_or_used(entry: dict[str, Any], released: set[str], used: dict[str, int]) -> int:
    if "reserve" not in entry:
        return int(entry["writes"])
    return 0 if entry["reserve"] in released else max(0, int(entry["writes"]) - used.get(entry["reserve"], 0))


def room_at(writes: Sequence[tuple[datetime, int]], needed: int, now: datetime) -> datetime | None:
    window = sorted((at, count) for at, count in writes if at > now - HOUR)
    excess = sum(count for _, count in window) + needed - WRITES_PER_HOUR
    for at, count in window:
        if excess <= 0:
            break
        excess -= count
        if excess <= 0:
            return at + HOUR
    return None


class Repository:
    def __init__(self, full_name: str, installation: Installation, base: str, write_log: Path) -> None:
        self.full_name = full_name
        self.write_log = write_log
        self.owner, self.name = full_name.split("/")
        self.base = base
        self.bot_login = installation.bot_login
        self.opened: set[int] = set()
        self.github = GitHub(installation.token, auto_retry=RetryChainDecision(READS_RETRIED, self.retry_just_opened))
        self.retried_only_when_refused = GitHub(installation.token, auto_retry=RETRY_RATE_LIMIT)
        self.reservation: Reservation | None = None

    def retry_just_opened(self, error: GitHubException, retry_count: int) -> RetryOption:
        if retry_count < JUST_OPENED_RETRIES and missing_pull_request(error, self.full_name) in self.opened:
            return RetryOption(do_retry=True, retry_after=timedelta(seconds=retry_count + 1))
        return RetryOption(do_retry=False)

    def budget_refusal(self, needed: int) -> str | None:
        if needed > WRITES_PER_HOUR:
            return f"This needs {needed} GitHub writes, more than the tester's budget of {WRITES_PER_HOUR} an hour."
        writes, now = logged_writes(self.write_log), datetime.now(UTC)
        if (when := room_at(writes, needed, now)) is None:
            return None
        spent = sum(count for at, count in writes if at > now - HOUR)
        message = f"The tester made {spent} GitHub writes in the last hour and needs {needed} more, over its budget of "
        message += f"{WRITES_PER_HOUR} an hour, which leaves the rest of GitHub's limit to the other seats sharing the App. "
        return message + f"Start again at {when.astimezone():%I:%M:%S %p %Z} or later."

    def logged(self, entry: dict[str, Any], *, refused_past: int | None = None) -> str | None:
        with self.write_log.open("a") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            if refused_past is not None and (refusal := self.budget_refusal(refused_past)) is not None:
                return refusal
            log.write(json.dumps({"at": datetime.now(UTC).isoformat()} | entry) + "\n")
        return None

    def reserve(self, writes: int, what: str) -> str | None:
        key = secrets.token_hex(6)
        refusal = self.logged({"reserve": key, "writes": writes, "what": what}, refused_past=writes)
        if refusal is None:
            self.reservation = Reservation(key, datetime.now(UTC), writes)
        return refusal

    def release(self) -> None:
        if self.reservation is not None:
            self.logged({"release": self.reservation.key})
            self.reservation = None

    def held_for(self, writes: int) -> Reservation | None:
        held = self.reservation
        if held is None or held.left < writes or held.at <= datetime.now(UTC) - HOUR:
            return None
        return held

    def count_writes(self, writes: int, what: str, *, cleanup: bool = False) -> None:
        if (held := self.held_for(writes)) is not None:
            self.reservation = held._replace(left=held.left - writes)
            self.logged({"writes": writes, "what": what, "reservation": held.key})
            return
        refusal = self.logged({"writes": writes, "what": what}, refused_past=None if cleanup else writes)
        if refusal is not None:
            raise CannotJudgeError(refusal)

    def file(self, path: str, ref: str) -> tuple[str, str] | None:
        try:
            content = self.github.rest.repos.get_content(self.owner, self.name, path, ref=ref).parsed_data
        except RequestFailed as error:
            if is_missing(error):
                return None
            raise
        if not isinstance(content, models.ContentFile):
            stop(f"{path} on {ref} in {self.full_name} is not a file.")
        return decoded(content), content.sha

    def put_file(self, path: str, text: str, branch: str, message: str) -> str | None:
        current = self.file(path, branch)
        if current is not None and current[0] == text:
            return None
        self.count_writes(1, f"commit {path} to {branch}")
        written = self.retried_only_when_refused.rest.repos.create_or_update_file_contents(
            self.owner,
            self.name,
            path,
            message=message,
            content=base64.b64encode(text.encode()).decode(),
            branch=branch,
            sha=UNSET if current is None else current[1],
        ).parsed_data.commit.sha
        if not isinstance(written, str):
            message = f"GitHub committed {path} to {branch} but did not name the commit"
            raise CannotJudgeError(message)
        return written

    def branch_head(self, branch: str) -> str | None:
        try:
            return self.github.rest.git.get_ref(self.owner, self.name, f"heads/{branch}").parsed_data.object_.sha
        except RequestFailed as error:
            if is_missing(error):
                return None
            raise

    def base_head(self) -> str:
        return self.github.rest.repos.get_branch(self.owner, self.name, self.base).parsed_data.commit.sha

    def create_branch(self, branch: str, start: str) -> None:
        self.count_writes(1, f"create branch {branch}")
        self.retried_only_when_refused.rest.git.create_ref(self.owner, self.name, ref=f"refs/heads/{branch}", sha=start)

    def branches(self, prefix: str) -> list[str]:
        refs = self.github.rest.git.list_matching_refs(self.owner, self.name, f"heads/{prefix}").parsed_data
        return [ref.ref.removeprefix("refs/heads/") for ref in refs]

    def pull_requests_from(self, branch: str) -> list[int]:
        rest = self.github.rest
        # noinspection PyTypeChecker
        pulls = rest.paginate(
            rest.pulls.list,
            owner=self.owner,
            repo=self.name,
            state="all",
            head=f"{self.owner}:{branch}",
            per_page=100,
        )
        return [pull.number for pull in pulls]

    def opened_pull(self, number: int) -> OpenedPull:
        rest, owner, repo = self.github.rest, self.owner, self.name
        pull = rest.pulls.get(owner, repo, number).parsed_data
        # noinspection PyTypeChecker
        timeline = rest.paginate(
            rest.issues.list_events_for_timeline, map_func=json_objects, owner=owner, repo=repo, issue_number=number, per_page=100
        )
        renames = [event for event in timeline if event.get("event") == "renamed"]
        first = inner(renames[0], "rename", "from") if renames else pull.title
        titles = (first, *(inner(rename, "rename", "to") for rename in renames))
        return OpenedPull(pull.html_url, pull.base.ref, titles, pull.created_at, bool(pull.merged))

    def open_pull_request(self, branch: str, title: str, body: str, base: str | None = None) -> int:
        writer, into = self.retried_only_when_refused, base or self.base
        self.count_writes(1, f"open a pull request from {branch} into {into}")
        pull = writer.rest.pulls.create(self.owner, self.name, title=title, head=branch, base=into, body=body)
        self.opened.add(pull.parsed_data.number)
        return pull.parsed_data.number

    def comment(self, number: int, body: str) -> str:
        self.count_writes(1, f"comment on #{number}")
        return self.retried_only_when_refused.rest.issues.create_comment(
            self.owner, self.name, number, body=body
        ).parsed_data.html_url

    def review(self, number: int, body: str, inline: tuple[str, int, str]) -> tuple[str, list[str]]:
        path, line, text = inline
        on_a_line: types.ReposOwnerRepoPullsPullNumberReviewsPostBodyPropCommentsItemsType = {
            "path": path,
            "line": line,
            "body": text,
        }
        self.count_writes(2, f"review #{number} with one inline comment")
        review = self.retried_only_when_refused.rest.pulls.create_review(
            self.owner, self.name, number, commit_id=self.head(number), body=body, event="COMMENT", comments=[on_a_line]
        ).parsed_data
        comments = self.github.rest.pulls.list_comments_for_review(self.owner, self.name, number, review.id).parsed_data
        return review.html_url, [comment.html_url for comment in comments]

    def view(self, number: int) -> PullRequestView:
        rest, owner, repo = self.github.rest, self.owner, self.name
        pull = rest.pulls.get(owner, repo, number).parsed_data
        comments = self.github.paginate(rest.issues.list_comments, owner=owner, repo=repo, issue_number=number, per_page=100)
        reviews = self.github.paginate(rest.pulls.list_reviews, owner=owner, repo=repo, pull_number=number, per_page=100)
        inline = self.github.paginate(rest.pulls.list_review_comments, owner=owner, repo=repo, pull_number=number, per_page=100)
        events = self.github.paginate(
            rest.issues.list_events, map_func=json_objects, owner=owner, repo=repo, issue_number=number, per_page=100
        )
        items = (
            Item("description", pull.html_url, pull.user.login, pull.body or "", pull.node_id),
            *(
                Item("comment", item.html_url, login_of(item.user), item.body or "", item.node_id, item.created_at)
                for item in comments
            ),
            *(Item("review", item.html_url, login_of(item.user), item.body or "", item.node_id) for item in reviews),
            *(Item("review comment", item.html_url, login_of(item.user), item.body, item.node_id) for item in inline),
        )
        return PullRequestView(items, tuple(events), self.edited([item.node_id for item in items]))

    def commits_between(self, before: str, after: str) -> tuple[Commit, ...]:
        compared = self.github.rest.repos.compare_commits(
            self.owner, self.name, f"{before}...{after}", per_page=COMPARED
        ).parsed_data
        if compared.total_commits > len(compared.commits):
            message = f"the push from {before[:7]} to {after[:7]} holds {compared.total_commits} commits, more than the tester reads"
            raise CannotJudgeError(message)
        return tuple(
            Commit(
                item.sha,
                login_of(item.author),
                login_of(item.committer),
                signature(item.commit.author),
                signature(item.commit.committer),
                item.commit.message,
            )
            for item in compared.commits
        )

    def pushes(self, branch: str) -> tuple[Push, ...]:
        page = self.github.rest.repos.list_activities(
            self.owner, self.name, ref=f"refs/heads/{branch}", direction="desc", per_page=ACTIVITY_PAGE
        )
        if len(activities := page.parsed_data) == ACTIVITY_PAGE:
            message = f"branch {branch} has more than {ACTIVITY_PAGE} pushes and branch changes, more than the tester reads"
            raise CannotJudgeError(message)
        kinds = {"push", "force_push"}
        return tuple(
            Push(item.before, item.after, login_of(item.actor), item.timestamp) for item in activities if item.activity_type in kinds
        )

    def edited(self, node_ids: list[str]) -> frozenset[str]:
        nodes: list[dict[str, Any] | None] = self.github.graphql(LAST_EDITED, {"ids": node_ids})["nodes"]
        return frozenset(node_id for node_id, node in zip(node_ids, nodes, strict=True) if node and node.get("lastEditedAt"))

    def close_pull_request(self, number: int) -> None:
        self.count_writes(1, f"close #{number}", cleanup=True)
        try:
            self.retried_only_when_refused.rest.pulls.update(self.owner, self.name, number, state="closed")
        except GitHubException as error:
            if not has_unknown_outcome(error) or self.state(number)[0]:
                raise

    def delete_branch(self, branch: str) -> None:
        self.count_writes(1, f"delete branch {branch}", cleanup=True)
        try:
            self.retried_only_when_refused.rest.git.delete_ref(self.owner, self.name, f"heads/{branch}")
        except GitHubException as error:
            if isinstance(error, RequestFailed) and is_missing(error):
                return
            if not has_unknown_outcome(error) or self.branch_head(branch) is not None:
                raise

    def closed_at(self, number: int) -> datetime | None:
        return self.github.rest.pulls.get(self.owner, self.name, number).parsed_data.closed_at

    def url(self, number: int) -> str:
        return f"https://github.com/{self.full_name}/pull/{number}"

    def head(self, number: int) -> str:
        return self.github.rest.pulls.get(self.owner, self.name, number).parsed_data.head.sha

    def commit_author(self, sha: str) -> str | None:
        author = self.github.rest.repos.get_commit(self.owner, self.name, sha).parsed_data.author
        return getattr(author, "login", None)

    def check_runs(self, sha: str, names: tuple[str, ...], *, every_attempt: bool = False) -> tuple[CheckRun, ...]:
        runs = self.github.paginate(
            self.github.rest.checks.list_for_ref,
            map_func=lambda response: response.parsed_data.check_runs,
            owner=self.owner,
            repo=self.name,
            ref=sha,
            filter_="all" if every_attempt else "latest",
        )
        return tuple(
            CheckRun(run.name, run.conclusion, run.completed_at, run.id, run.started_at) for run in runs if run.name in names
        )

    def job_log(self, job_id: int) -> str:
        return self.github.rest.actions.download_job_logs_for_workflow_run(self.owner, self.name, job_id).text

    def landing(self, number: int) -> Landing:
        rest, owner, repo = self.github.rest, self.owner, self.name
        pull = rest.pulls.get(owner, repo, number).parsed_data
        events = self.github.paginate(
            rest.issues.list_events, map_func=json_objects, owner=owner, repo=repo, issue_number=number, per_page=100
        )
        merged = [str(event["commit_id"]) for event in events if event.get("event") == "merged" and event.get("commit_id")]
        return Landing(pull.base.ref, pull.merged_at, merged[-1] if pull.merged_at and merged else None)

    def state(self, number: int) -> tuple[bool, bool]:
        pull = self.github.rest.pulls.get(self.owner, self.name, number).parsed_data
        return pull.state == "open", bool(pull.merged)

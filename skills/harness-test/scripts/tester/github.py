import base64
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Final

from dotenv import dotenv_values
from githubkit import AppAuthStrategy, GitHub
from githubkit.exception import RequestFailed
from githubkit.utils import UNSET
from githubkit_schemas.latest import models, types  # pyright: ignore[reportMissingTypeStubs] a namespace package, so pyright skips its py.typed; the inline types resolve

from tester import stop
from tester.grade import CheckRun

SESSION_PERMISSIONS: Final[types.AppPermissionsType] = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "actions": "read",
}
WORKFLOW_PERMISSIONS: Final[types.AppPermissionsType] = {"contents": "write", "workflows": "write"}
APP_VARIABLES: Final = ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PATH")


@dataclass(frozen=True)
class Installation:
    token: str = field(repr=False)
    bot_login: str
    bot_email: str


def mint(app_env: Path, repository: str, permissions: types.AppPermissionsType) -> Installation:
    values = dotenv_values(app_env)
    missing = [name for name in APP_VARIABLES if not values.get(name)]
    if missing:
        stop(f"Could not mint a token for {repository}: {app_env} does not set {', '.join(missing)}.")
    app_id, installation_id, key_path = (str(values[name]) for name in APP_VARIABLES)
    app = GitHub(AppAuthStrategy(app_id, Path(key_path).expanduser().read_text()))
    scoped = app.rest.apps.create_installation_access_token(
        int(installation_id),
        repositories=[repository.split("/")[1]],
        permissions=permissions,
    )
    token = scoped.parsed_data.token
    integration = app.rest.apps.get_authenticated().parsed_data
    if integration is None or not integration.slug:
        stop("Could not mint a token: GitHub did not name the App.")
    login = f"{integration.slug}[bot]"
    installation = GitHub(token)
    user_id = installation.rest.users.get_by_username(login).parsed_data.id
    return Installation(token, login, f"{user_id}+{login}@users.noreply.github.com")


def is_missing(error: RequestFailed) -> bool:
    return error.response.status_code == HTTPStatus.NOT_FOUND


class Repository:
    def __init__(self, full_name: str, installation: Installation) -> None:
        self.full_name = full_name
        self.owner, self.name = full_name.split("/")
        self.bot_login = installation.bot_login
        self.github = GitHub(installation.token)

    def file(self, path: str, ref: str) -> tuple[str, str] | None:
        try:
            content = self.github.rest.repos.get_content(self.owner, self.name, path, ref=ref).parsed_data
        except RequestFailed as error:
            if is_missing(error):
                return None
            raise
        if not isinstance(content, models.ContentFile):
            stop(f"{path} on {ref} in {self.full_name} is not a file.")
        return base64.b64decode(content.content).decode(), content.sha

    def put_file(self, path: str, text: str, branch: str, message: str) -> bool:
        current = self.file(path, branch)
        if current is not None and current[0] == text:
            return False
        self.github.rest.repos.create_or_update_file_contents(
            self.owner,
            self.name,
            path,
            message=message,
            content=base64.b64encode(text.encode()).decode(),
            branch=branch,
            sha=UNSET if current is None else current[1],
        )
        return True

    def ensure_branch(self, branch: str) -> None:
        try:
            self.github.rest.git.get_ref(self.owner, self.name, f"heads/{branch}")
        except RequestFailed as error:
            if not is_missing(error):
                raise
        else:
            return
        main = self.github.rest.repos.get_branch(self.owner, self.name, "main").parsed_data.commit.sha
        self.github.rest.git.create_ref(self.owner, self.name, ref=f"refs/heads/{branch}", sha=main)

    def find_pull_request(self, branch: str) -> int | None:
        pulls = self.github.rest.pulls.list(self.owner, self.name, state="all", head=f"{self.owner}:{branch}").parsed_data
        return pulls[0].number if pulls else None

    def open_pull_request(self, branch: str, title: str) -> int:
        pull = self.github.rest.pulls.create(
            self.owner, self.name, title=title, head=branch, base="main", body="Set up by the agent-catalog tester."
        )
        return pull.parsed_data.number

    def url(self, number: int) -> str:
        return f"https://github.com/{self.full_name}/pull/{number}"

    def head(self, number: int) -> str:
        return self.github.rest.pulls.get(self.owner, self.name, number).parsed_data.head.sha

    def first_commit(self, number: int) -> str:
        return self.github.rest.pulls.list_commits(self.owner, self.name, number, per_page=1).parsed_data[0].sha

    def commit_author(self, sha: str) -> str | None:
        author = self.github.rest.repos.get_commit(self.owner, self.name, sha).parsed_data.author
        return getattr(author, "login", None)

    def check_runs(self, sha: str, names: tuple[str, ...]) -> tuple[CheckRun, ...]:
        runs = self.github.rest.checks.list_for_ref(self.owner, self.name, sha, per_page=100).parsed_data.check_runs
        return tuple(CheckRun(run.name, run.conclusion, run.completed_at) for run in runs if run.name in names)

    def state(self, number: int) -> tuple[bool, bool]:
        pull = self.github.rest.pulls.get(self.owner, self.name, number).parsed_data
        return pull.state == "open", bool(pull.merged)

    def bot_activity(self, number: int) -> tuple[str, ...]:
        rest = self.github.rest
        comments = rest.issues.list_comments(self.owner, self.name, number, per_page=100).parsed_data
        reviews = rest.pulls.list_reviews(self.owner, self.name, number, per_page=100).parsed_data
        labels = rest.issues.list_labels_on_issue(self.owner, self.name, number, per_page=100).parsed_data
        return (
            *(
                f"the bot commented: {comment.html_url}"
                for comment in comments
                if getattr(comment.user, "login", None) == self.bot_login
            ),
            *(f"the bot reviewed: {review.html_url}" for review in reviews if getattr(review.user, "login", None) == self.bot_login),
            *(f"the pull request has label {label.name}" for label in labels),
        )

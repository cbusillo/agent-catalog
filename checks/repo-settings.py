import argparse  # noqa: INP001
import json
import os
import sys
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cached_property
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final, TypeGuard
from urllib.parse import quote

import httpx2
from githubkit import GitHub, GitHubModel
from githubkit.exception import GitHubException, GraphQLFailed, RequestFailed
from githubkit.response import Response

KIT: Final = Path(__file__).resolve().parents[1] / "kit" / "settings.toml"
APP_INSTALLATION_PREFIX: Final = "ghs_"
OFF_KIT: Final = 1
FAILED: Final = 2
UNANSWERED: Final = 0
VERDICTS: Final = ("match", "differs", "cannot read")
CODEQL: Final = "CodeQL"
PAGE_SIZE: Final = 100
READ_TIMEOUT_SECONDS: Final = 10.0
GRAPHQL_PATH: Final = "/graphql"
MERGE_SETTINGS: Final = """query MergeSettings($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { deleteBranchOnMerge mergeCommitAllowed squashMergeAllowed rebaseMergeAllowed }
}"""

type Json = dict[str, object]


def is_json_object(value: object) -> TypeGuard[Json]:
    return isinstance(value, dict)


def is_json_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def as_object(value: object) -> Json:
    return value if is_json_object(value) else {}


def as_objects(value: object) -> list[Json] | None:
    return [as_object(item) for item in value] if is_json_list(value) else None


def text_in(value: Json, key: str, absent: str) -> str:
    found = value.get(key)
    return found if isinstance(found, str) and found else absent


def parsed_body(content: bytes) -> object:
    try:
        return json.loads(content) if content else None
    except ValueError:
        return None


@dataclass(frozen=True)
class Answer:
    path: str
    status: int
    body: object
    method: str = "GET"

    def is_ok(self) -> bool:
        return HTTPStatus.OK <= self.status < HTTPStatus.MULTIPLE_CHOICES

    def problem(self) -> str:
        message = text_in(as_object(self.body), "message", "") or graphql_errors_in(self.body) or "no message"
        if self.status == UNANSWERED:
            return f"{self.method} {self.path} got no answer: {message}"
        return f"GitHub answered {self.status} to {self.method} {self.path}: {message}"


def graphql_errors_in(body: object) -> str:
    errors = as_objects(as_object(body).get("errors")) or []
    return "; ".join(text_in(error, "message", "no message") for error in errors)


class UnreadableError(Exception):
    pass


def failed_answer(path: str, error: GitHubException, method: str = "GET") -> Answer:
    if isinstance(error, RequestFailed):
        return Answer(path, error.response.status_code, parsed_body(error.response.content), method)
    return Answer(path, UNANSWERED, {"message": f"could not reach GitHub: {error}"}, method)


def graphql_failure(error: GitHubException) -> Answer:
    if isinstance(error, GraphQLFailed):
        return Answer(GRAPHQL_PATH, HTTPStatus.OK, error.response.model_dump(), "POST")
    return failed_answer(GRAPHQL_PATH, error, "POST")


def fetched(github: GitHub[Any], path: str) -> Answer:
    try:
        response = github.request("GET", path)  # pyright: ignore[reportUnknownMemberType] githubkit annotates request's data parameter as a bare dict
    except GitHubException as error:
        return failed_answer(path, error)
    return Answer(path, response.status_code, parsed_body(response.content))


def rules_on(response: Response[Any]) -> list[Json]:
    rules = as_objects(parsed_body(response.content))
    if rules is None:
        missing = f"GitHub's answer to GET {response.raw_request.url.path} is not a list of branch rules"
        raise UnreadableError(missing)
    return rules


@dataclass
class Reads:
    github: GitHub[Any]
    full_name: str
    answers: dict[str, Answer] = field(default_factory=dict[str, Answer])

    def answer(self, path: str) -> Answer:
        if path not in self.answers:
            self.answers[path] = fetched(self.github, f"/repos/{self.full_name}{path}")
        return self.answers[path]

    def value_at(self, path: str, *keys: str) -> object:
        answer = self.answer(path)
        if not answer.is_ok():
            raise UnreadableError(answer.problem())
        value = answer.body
        for key in keys:
            if key not in as_object(value):
                missing = f"GitHub's answer to GET {answer.path} has no {'.'.join(keys)} for this token"
                raise UnreadableError(missing)
            value = as_object(value)[key]
        return value

    def repository(self, *keys: str) -> object:
        return self.value_at("", *keys)

    def default_branch(self) -> str:
        branch = self.repository("default_branch")
        if not isinstance(branch, str):
            missing = f"GitHub's answer to GET /repos/{self.full_name} names no default branch"
            raise UnreadableError(missing)
        return branch

    def default_branch_part(self) -> str:
        return quote(self.default_branch(), safe="")

    @cached_property
    def default_branch_rules_read(self) -> list[Json] | Answer:
        owner, name = self.full_name.split("/", 1)
        branch = self.default_branch_part()
        rest = self.github.rest
        try:
            # noinspection PyTypeChecker
            pages = rest.paginate(
                rest.repos.get_branch_rules, map_func=rules_on, owner=owner, repo=name, branch=branch, per_page=PAGE_SIZE
            )
            return list(pages)
        except GitHubException as error:
            return failed_answer(f"/repos/{self.full_name}/rules/branches/{branch}", error)

    def default_branch_rules(self) -> list[Json]:
        rules = self.default_branch_rules_read
        if isinstance(rules, Answer):
            raise UnreadableError(rules.problem())
        return rules

    @cached_property
    def merge_settings_read(self) -> Json | str:
        owner, name = self.full_name.split("/", 1)
        try:
            data = self.github.graphql.request(MERGE_SETTINGS, {"owner": owner, "name": name})
        except GitHubException as error:
            return graphql_failure(error).problem()
        except ValueError:
            return f"GitHub's answer to POST {GRAPHQL_PATH} for {self.full_name} is not a GraphQL answer"
        return as_object(data.get("repository"))

    def merge_setting(self, name: str) -> bool:
        settings = self.merge_settings_read
        if isinstance(settings, str):
            raise UnreadableError(settings)
        value = settings.get(name)
        if not isinstance(value, bool):
            missing = f"GitHub's answer to POST {GRAPHQL_PATH} gives this token no {name} for {self.full_name}"
            raise UnreadableError(missing)
        return value

    def classic_protection(self) -> Json:
        answer = self.answer(f"/branches/{self.default_branch_part()}/protection")
        if answer.status == HTTPStatus.NOT_FOUND:
            return {}
        if not answer.is_ok():
            raise UnreadableError(answer.problem())
        return as_object(answer.body)


def ruleset_parameters(rules: list[Json], kind: str) -> list[Json]:
    return [as_object(rule.get("parameters")) for rule in rules if rule.get("type") == kind]


def is_proven_by_either(reads: Reads, by_rules: Callable[[list[Json]], bool], by_classic: Callable[[Json], bool]) -> bool:
    problems: list[str] = []
    proofs: tuple[Callable[[], bool], ...] = (
        lambda: by_rules(reads.default_branch_rules()),
        lambda: by_classic(reads.classic_protection()),
    )
    for proves in proofs:
        try:
            if proves():
                return True
        except UnreadableError as error:
            problems.append(str(error))
    if problems:
        raise UnreadableError("; ".join(dict.fromkeys(problems)))
    return False


def rules_require_pull_request(rules: list[Json]) -> bool:
    return bool(ruleset_parameters(rules, "pull_request"))


def classic_requires_pull_request(protection: Json) -> bool:
    return "required_pull_request_reviews" in protection


def rules_require_status_checks(rules: list[Json]) -> bool:
    return any(parameters.get("required_status_checks") for parameters in ruleset_parameters(rules, "required_status_checks"))


def classic_requires_status_checks(protection: Json) -> bool:
    classic = as_object(protection.get("required_status_checks"))
    return bool(classic.get("contexts") or classic.get("checks"))


def requires_pull_request(reads: Reads) -> object:
    return is_proven_by_either(reads, rules_require_pull_request, classic_requires_pull_request)


def requires_status_checks(reads: Reads) -> object:
    return is_proven_by_either(reads, rules_require_status_checks, classic_requires_status_checks)


def is_codeql_required(reads: Reads) -> object:
    scanning = ruleset_parameters(reads.default_branch_rules(), "code_scanning")
    required = [as_objects(parameters.get("code_scanning_tools")) or [] for parameters in scanning]
    return any(tool.get("tool") == CODEQL for tools in required for tool in tools)


def dependabot_alerts(reads: Reads) -> object:
    answer = reads.answer("/vulnerability-alerts")
    if answer.status == HTTPStatus.NO_CONTENT:
        return "enabled"
    if answer.status == HTTPStatus.NOT_FOUND:
        return "disabled"
    raise UnreadableError(answer.problem())


def licence(reads: Reads) -> object:
    return text_in(as_object(reads.repository("license")), "spdx_id", "none")


def secret_scanning(feature: str) -> Callable[[Reads], object]:
    return lambda reads: reads.repository("security_and_analysis", feature, "status")


def merge_setting(name: str) -> Callable[[Reads], object]:
    return lambda reads: reads.merge_setting(name)


def actions_field(path: str, name: str) -> Callable[[Reads], object]:
    return lambda reads: reads.value_at(f"/actions/permissions{path}", name)


READERS: Final[dict[str, Callable[[Reads], object]]] = {
    "pull request required on the default branch": requires_pull_request,
    "status checks required on the default branch": requires_status_checks,
    "secret scanning": secret_scanning("secret_scanning"),
    "push protection": secret_scanning("secret_scanning_push_protection"),
    "code scanning default setup": lambda reads: reads.value_at("/code-scanning/default-setup", "state"),
    "CodeQL required to merge": is_codeql_required,
    "dependabot alerts": dependabot_alerts,
    "delete branch on merge": merge_setting("deleteBranchOnMerge"),
    "merge commits allowed": merge_setting("mergeCommitAllowed"),
    "squash merging allowed": merge_setting("squashMergeAllowed"),
    "rebase merging allowed": merge_setting("rebaseMergeAllowed"),
    "actions pinned to a commit": actions_field("", "sha_pinning_required"),
    "outside contributors' workflows need approval": actions_field("/fork-pr-contributor-approval", "approval_policy"),
    "workflows may approve pull requests": actions_field("/workflow", "can_approve_pull_request_reviews"),
    "workflow token": actions_field("/workflow", "default_workflow_permissions"),
    "licence": licence,
}


@dataclass(frozen=True)
class Setting:
    name: str
    expected: object
    public_only: bool


@dataclass(frozen=True)
class Difference:
    value: object
    reason: str


@dataclass(frozen=True)
class Kit:
    source: str
    owner: str
    settings: tuple[Setting, ...]
    differences: dict[str, dict[str, Difference]]


class KitError(Exception):
    pass


def difference_from(declared: object, repository: str, setting: str, path: Path) -> Difference:
    body = as_object(declared)
    reason = body.get("reason")
    if "value" not in body or not isinstance(reason, str) or not reason:
        message = f"{path} declares a difference in {setting} for {repository} without both the value it allows and a reason."
        raise KitError(message)
    return Difference(body["value"], reason)


def differences_from(data: dict[str, Any], path: Path) -> dict[str, dict[str, Difference]]:
    declared: dict[str, dict[str, object]] = data.get("differences", {})
    misnamed: list[str] = sorted({name for settings in declared.values() for name in settings} - READERS.keys())
    if misnamed:
        message = f"{path} declares a difference in settings the kit does not have: {', '.join(misnamed)}."
        raise KitError(message)
    return {
        repository: {setting: difference_from(body, repository, setting, path) for setting, body in settings.items()}
        for repository, settings in declared.items()
    }


def kit_from(data: dict[str, Any], path: Path) -> Kit:
    settings = tuple(Setting(name, body["expected"], bool(body.get("public_only"))) for name, body in data["settings"].items())
    unknown: list[str] = sorted({setting.name for setting in settings} - READERS.keys())
    if unknown:
        message = f"{path} names settings this check cannot read: {', '.join(unknown)}. It can read: {', '.join(READERS)}."
        raise KitError(message)
    return Kit(data["source"], data["owner"], settings, differences_from(data, path))


def read_kit(path: Path) -> Kit:
    try:
        return kit_from(tomllib.loads(path.read_text()), path)
    except (OSError, tomllib.TOMLDecodeError) as error:
        message = f"Could not read the kit's settings from {path}: {error}"
        raise KitError(message) from error
    except KeyError as error:
        message = f"Could not read the kit's settings from {path}: it has no {error}"
        raise KitError(message) from error


@dataclass(frozen=True)
class Repository:
    full_name: str
    is_private: bool

    def name(self) -> str:
        return self.full_name.split("/", 1)[1]


def is_app_installation(token: str) -> bool:
    return token.startswith(APP_INSTALLATION_PREFIX)


def is_said_public(repo: GitHubModel) -> bool:
    return repo.model_dump(include={"private"}, exclude_unset=True) == {"private": False}


def checked_repositories(github: GitHub[Any], owner: str, token: str) -> list[Repository]:
    rest = github.rest
    # noinspection PyTypeChecker
    public = rest.paginate(rest.repos.list_for_user, username=owner, type="owner", per_page=100)
    if is_app_installation(token):
        # noinspection PyTypeChecker
        visible = rest.paginate(
            rest.apps.list_repos_accessible_to_installation,
            map_func=lambda response: response.parsed_data.repositories,
            per_page=100,
        )
    else:
        # noinspection PyTypeChecker
        visible = rest.paginate(rest.repos.list_for_authenticated_user, affiliation="owner", per_page=100)
    found = {
        repo.full_name: Repository(repo.full_name, is_private=not is_said_public(repo))
        for repo in [*public, *visible]
        if repo.full_name.startswith(f"{owner}/") and not repo.fork and not repo.archived
    }
    return sorted(found.values(), key=lambda repo: repo.full_name.lower())


@dataclass(frozen=True)
class Verdict:
    full_name: str
    is_private: bool
    differs: tuple[str, ...]
    unreadable: tuple[str, ...]
    declared: tuple[str, ...]

    def word(self) -> str:
        if self.differs:
            return "differs"
        if self.unreadable:
            return "cannot read"
        return "match"

    def lines(self) -> list[str]:
        details = [*self.differs, *self.unreadable, *self.declared]
        return [f"{self.word()}: {self.full_name}", *(f"  {detail}" for detail in details)]


def shown(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def verdict_for(repository: Repository, kit: Kit, reads: Reads) -> Verdict:
    declared = kit.differences.get(repository.name(), {})
    differs: list[str] = []
    unreadable: list[str] = []
    noted: list[str] = []
    for setting in kit.settings:
        if setting.public_only and repository.is_private:
            continue
        try:
            found = READERS[setting.name](reads)
        except UnreadableError as error:
            unreadable.append(f"{setting.name}: cannot read, {error}")
            continue
        difference = declared.get(setting.name)
        if difference is None:
            if found != setting.expected:
                differs.append(f"{setting.name}: {shown(found)}, the kit wants {shown(setting.expected)}")
        elif found == setting.expected:
            differs.append(f"{setting.name}: matches the kit, so its declared difference in kit/settings.toml is no longer true")
        elif found != difference.value:
            declares = f"kit/settings.toml declares {shown(difference.value)} for it: {difference.reason}"
            differs.append(f"{setting.name}: {shown(found)}, the kit wants {shown(setting.expected)} and {declares}")
        else:
            noted.append(f"{setting.name}: {shown(found)}, declared: {difference.reason}")
    return Verdict(repository.full_name, repository.is_private, tuple(differs), tuple(unreadable), tuple(noted))


def unseen_declarations(kit: Kit, repositories: Iterable[Repository]) -> list[str]:
    seen = {repo.name() for repo in repositories}
    unseen = "which is not a non-archived, non-fork repository this token sees"
    return [
        f"differs: kit/settings.toml declares differences for {kit.owner}/{name}, {unseen}"
        for name in sorted(kit.differences.keys() - seen)
    ]


def counts(verdicts: list[Verdict]) -> str:
    return ", ".join(f"{sum(verdict.word() == word for verdict in verdicts)} {word}" for word in VERDICTS)


def report(verdicts: list[Verdict], unseen: list[str], *, names_private: bool) -> str:
    named = [verdict for verdict in verdicts if names_private or not verdict.is_private]
    unnamed = [verdict for verdict in verdicts if verdict not in named]
    lines = [line for verdict in named for line in verdict.lines()]
    private = [f"{len(unnamed)} private repositories, not named here: {counts(unnamed)}"] if unnamed else []
    return "\n".join([*lines, *unseen, *private, f"{len(verdicts)} repositories: {counts(verdicts)}"])


def is_on_kit(verdicts: list[Verdict], unseen: list[str]) -> bool:
    return not unseen and all(verdict.word() == "match" for verdict in verdicts)


def checked(github: GitHub[Any], kit: Kit, token: str) -> tuple[list[Verdict], list[str]]:
    repositories = checked_repositories(github, kit.owner, token)
    verdicts = [verdict_for(repo, kit, Reads(github, repo.full_name)) for repo in repositories]
    return verdicts, unseen_declarations(kit, repositories)


def reading_client(token: str, transport: httpx2.BaseTransport | None) -> GitHub[Any]:
    return GitHub(token, auto_retry=False, http_cache=False, timeout=READ_TIMEOUT_SECONDS, transport=transport)


def failure_shown(error: Exception, *, names_private: bool) -> str:
    attempted = "Could not read the repositories' settings against the kit"
    if names_private:
        return f"{attempted}: {type(error).__name__}: {error}"
    hidden = "its text is left out because it may name a private repository; run it locally with --name-private to see it"
    return f"{attempted}: {type(error).__name__}, {hidden}."


def main(arguments: list[str] | None = None, transport: httpx2.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read every non-archived, non-fork repository's settings against the starting kit.")
    parser.add_argument("--kit", type=Path, default=KIT, help="the kit's settings file")
    parser.add_argument(
        "--name-private",
        action="store_true",
        help="name private repositories and their settings, which are otherwise only counted; never in a public log",
    )
    options = parser.parse_args(arguments)
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        sys.stderr.write("Could not read repository settings: set GH_TOKEN to a token that may read them.\n")
        return FAILED
    try:
        kit = read_kit(options.kit)
        verdicts, unseen = checked(reading_client(token, transport), kit, token)
    except KitError as error:
        sys.stderr.write(f"{error}\n")
        return FAILED
    except Exception as error:  # noqa: BLE001 any error's text may name a private repository, so every one is shown by type
        sys.stderr.write(f"{failure_shown(error, names_private=options.name_private)}\n")
        return FAILED
    sys.stdout.write(f"Read against {kit.source}\n{report(verdicts, unseen, names_private=options.name_private)}\n")
    return 0 if is_on_kit(verdicts, unseen) else OFF_KIT


if __name__ == "__main__":
    sys.exit(main())

import json
import logging
import runpy
import tomllib
from pathlib import Path
from typing import Any, TypeGuard

import httpx2 as httpx
import pytest
from githubkit_schemas.latest import models  # pyright: ignore[reportMissingTypeStubs] a namespace package, as in the tester's client
from graphql import FieldNode, OperationDefinitionNode, OperationType, SelectionSetNode, parse
from polyfactory.factories.pydantic_factory import ModelFactory

CHECK = Path(__file__).resolve().parents[1] / "checks" / "repo-settings.py"
CHECKED = runpy.run_path(str(CHECK))
SYNTHETIC = Path(__file__).resolve().parent / "fixtures" / "repo-settings" / "answers.json"
OWNER = "example-owner"
PERSON = "gho_not-a-real-one"
APP_INSTALLATION = "ghs_not-a-real-one"
PUBLIC_LISTING = f"/users/{OWNER}/repos?type=owner&per_page=100"
OWN_LISTING = "/user/repos?affiliation=owner&per_page=100"
INSTALLATION_LISTING = "/installation/repositories?per_page=100"
ON_KIT = 0
OFF_KIT = 1
FAILED = 2
A_MINUTE = 60
ODOO_LICENCE = {"value": "LGPL-3.0", "reason": "Odoo product"}
GRAPHQL = "graphql"
NOT_FOUND_BY_GRAPHQL = {"type": "NOT_FOUND", "message": f"Could not resolve to a Repository with the name '{OWNER}/private-app'."}

Answers = dict[str, dict[str, Any]]


class ListedRepositoryFactory(ModelFactory[models.MinimalRepository]):
    __random_seed__ = 1


class OwnRepositoryFactory(ModelFactory[models.Repository]):
    __random_seed__ = 1


def listing_entry(factory: type[ModelFactory[Any]], repository: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {"fork": False, "archived": False, **repository, "full_name": f"{OWNER}/{repository['name']}"}
    entry = json.loads(factory.build(**fields).model_dump_json(by_alias=True, exclude_defaults=True))
    return {**entry, "private": repository["private"]}


def listed(factory: type[ModelFactory[Any]], repositories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [listing_entry(factory, repository) for repository in repositories]


def synthetic_answers() -> Answers:
    synthetic = json.loads(SYNTHETIC.read_text())
    repositories: list[dict[str, Any]] = synthetic["repositories"]
    public = [repository for repository in repositories if not repository["private"]]
    return {
        **synthetic["answers"],
        PUBLIC_LISTING: {"status": 200, "body": listed(ListedRepositoryFactory, public)},
        OWN_LISTING: {"status": 200, "body": listed(OwnRepositoryFactory, repositories)},
    }


class GitHubOnRecord:
    def __init__(self, answers: Answers) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []
        self.unrecorded: list[str] = []
        self.documents: list[str] = []

    def key_for(self, request: httpx.Request) -> str:
        path = request.url.raw_path.decode()
        if (request.method, path) != ("POST", "/graphql"):
            return path
        sent = json.loads(request.content)
        self.documents.append(sent["query"])
        variables = sent.get("variables", {})
        return graphql_key(f"{variables.get('owner')}/{variables.get('name')}")

    def answer(self, request: httpx.Request) -> httpx.Response:
        key = self.key_for(request)
        self.asked.append((request.method, key))
        if key not in self.answers:
            self.unrecorded.append(key)
            return httpx.Response(418, json={"message": f"no recorded answer for {key}"})
        answer = self.answers[key]
        headers = answer.get("headers", {})
        body = answer["body"]
        if body is None:
            return httpx.Response(answer["status"], headers=headers)
        if key.startswith(f"{GRAPHQL} ") and "data" in body:
            body = {**body, "data": only_asked_for(body["data"], operation_in(self.documents[-1]).selection_set)}
        return httpx.Response(answer["status"], json=body, headers=headers)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.answer)

    def times_asked(self, path: str) -> int:
        return self.asked.count(("GET", path))

    def times_queried(self, repository: str) -> int:
        return self.asked.count(("POST", graphql_key(f"{OWNER}/{repository}")))


def operation_in(document: str) -> OperationDefinitionNode:
    [operation] = parse(document).definitions
    assert isinstance(operation, OperationDefinitionNode)
    return operation


def is_json_object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def only_asked_for(value: object, asked: SelectionSetNode | None) -> object:
    if not is_json_object(value):
        return value
    assert asked is not None, "GitHub refuses a query that names an object and none of its fields"
    fields = [field for field in asked.selections if isinstance(field, FieldNode)]
    return {
        (field.alias or field.name).value: only_asked_for(value[field.name.value], field.selection_set)
        for field in fields
        if field.name.value in value
    }


def graphql_key(full_name: str) -> str:
    return f"{GRAPHQL} {full_name}"


def merge_settings_of(answers: Answers, repository: str) -> dict[str, Any]:
    return answers[graphql_key(f"{OWNER}/{repository}")]["body"]["data"]["repository"]


def is_only_queries(document: str) -> bool:
    return all(
        isinstance(definition, OperationDefinitionNode) and definition.operation == OperationType.QUERY
        for definition in parse(document).definitions
    )


def checked_in_kit() -> dict[str, Any]:
    return tomllib.loads(CHECKED["KIT"].read_text())


def as_toml(kit: dict[str, Any]) -> str:
    lines = [f"source = {json.dumps(kit['source'])}", f"owner = {json.dumps(kit['owner'])}"]
    for name, setting in kit["settings"].items():
        lines.append(f"[settings.{json.dumps(name)}]")
        lines += [f"{key} = {json.dumps(value)}" for key, value in setting.items()]
    for repository, declared in kit.get("differences", {}).items():
        lines.append(f"[differences.{json.dumps(repository)}]")
        for setting, difference in declared.items():
            fields = ", ".join(f"{key} = {json.dumps(value)}" for key, value in difference.items())
            lines.append(f"{json.dumps(setting)} = {{ {fields} }}")
    return "\n".join(lines) + "\n"


class Checker:
    def __init__(self, answers: Answers, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], folder: Path) -> None:
        self.github = GitHubOnRecord(answers)
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        self.kit_path = folder / "settings.toml"
        self.errors = ""
        self.kit: dict[str, Any] = checked_in_kit() | {"owner": OWNER, "differences": {"odoo-tool": {"licence": dict(ODOO_LICENCE)}}}

    def run(self, token: str = PERSON, *, names_private: bool = True) -> tuple[int, str]:
        self.kit_path.write_text(as_toml(self.kit))
        self.monkeypatch.setenv("GH_TOKEN", token)
        arguments = ["--kit", str(self.kit_path), *(["--name-private"] if names_private else [])]
        status = CHECKED["main"](arguments, self.github.transport())
        assert not self.github.unrecorded, f"the check asked for answers nobody recorded: {self.github.unrecorded}"
        captured = self.capsys.readouterr()
        self.errors = captured.err
        return status, captured.out

    def assert_on_kit(self) -> None:
        status, report = self.run()
        assert status == ON_KIT, report


@pytest.fixture
def answers() -> Answers:
    return synthetic_answers()


@pytest.fixture
def checker(answers: Answers, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Checker:
    return Checker(answers, monkeypatch, capsys, tmp_path)


def repository_path(path: str) -> str:
    return f"/repos/{OWNER}/{path}"


def answer_with(answers: Answers, path: str, status: int, message: str = "") -> None:
    answers[repository_path(path)] = {"status": status, "body": {"message": message} if message else None}


def rules_of(answers: Answers, repository: str) -> list[dict[str, Any]]:
    return answers[repository_path(f"{repository}/rules/branches/main?per_page=100")]["body"]


def block_of(report: str, repository: str) -> str:
    lines = report.splitlines()
    start = next(index for index, line in enumerate(lines) if line.endswith(f": {OWNER}/{repository}"))
    end = next((index for index in range(start + 1, len(lines)) if not lines[index].startswith("  ")), len(lines))
    return "\n".join(lines[start:end])


def reported_repositories(report: str) -> list[str]:
    return [
        line.split(": ", 1)[1] for line in report.splitlines() if line.startswith(("match: ", f"differs: {OWNER}/", "cannot read: "))
    ]


def test_repositories_on_the_kit_match_and_the_run_passes(checker: Checker) -> None:
    status, report = checker.run()
    assert status == ON_KIT
    assert block_of(report, "public-tool") == f"match: {OWNER}/public-tool"
    assert report.splitlines()[-1] == "3 repositories: 3 match, 0 differs, 0 cannot read"


def test_secret_scanning_off_on_a_public_repository_is_named_as_differing_and_fails_the_run(
    answers: Answers, checker: Checker
) -> None:
    checker.assert_on_kit()
    answers[repository_path("public-tool")]["body"]["security_and_analysis"]["secret_scanning"]["status"] = "disabled"
    status, report = checker.run()
    assert status == OFF_KIT
    assert "  secret scanning: disabled, the kit wants enabled" in block_of(report, "public-tool").splitlines()


def test_dropping_required_codeql_from_the_ruleset_is_named_as_differing(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    rules = rules_of(answers, "public-tool")
    rules[:] = [rule for rule in rules if rule["type"] != "code_scanning"]
    status, report = checker.run()
    assert status == OFF_KIT
    assert "  CodeQL required to merge: false, the kit wants true" in block_of(report, "public-tool").splitlines()


def test_a_ruleset_requiring_codeql_and_another_tool_still_matches(answers: Answers, checker: Checker) -> None:
    for rule in rules_of(answers, "public-tool"):
        if rule["type"] == "code_scanning":
            rule["parameters"]["code_scanning_tools"].append({"tool": "Semgrep"})
    status, report = checker.run()
    assert status == ON_KIT
    assert block_of(report, "public-tool") == f"match: {OWNER}/public-tool"


def test_a_ruleset_requiring_only_another_tool_is_named_as_differing(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    for rule in rules_of(answers, "public-tool"):
        if rule["type"] == "code_scanning":
            rule["parameters"]["code_scanning_tools"] = [{"tool": "Semgrep"}]
    status, report = checker.run()
    assert status == OFF_KIT
    assert "  CodeQL required to merge: false, the kit wants true" in block_of(report, "public-tool").splitlines()


def test_a_rule_on_a_later_page_of_branch_rules_is_read(answers: Answers, checker: Checker) -> None:
    first_page = repository_path("public-tool/rules/branches/main?per_page=100")
    rules = rules_of(answers, "public-tool")
    later = [rule for rule in rules if rule["type"] == "code_scanning"]
    rules[:] = [rule for rule in rules if rule["type"] != "code_scanning"]
    second_page = f"{first_page}&page=2"
    answers[first_page]["headers"] = {"link": f'<https://api.github.com{second_page}>; rel="next"'}
    answers[second_page] = {"status": 200, "body": later}
    status, report = checker.run()
    assert ("GET", second_page) in checker.github.asked
    assert status == ON_KIT, report


def test_a_default_branch_name_is_sent_as_one_encoded_path_part(answers: Answers, checker: Checker) -> None:
    answers[repository_path("odoo-tool")]["body"]["default_branch"] = "release#2"
    for kept in ("rules/branches/{}?per_page=100", "branches/{}/protection"):
        answers[repository_path("odoo-tool/" + kept.format("release%232"))] = answers.pop(
            repository_path("odoo-tool/" + kept.format("main"))
        )
    status, report = checker.run()
    assert status == ON_KIT, report
    asked = [path for _, path in checker.github.asked if "release" in path]
    assert asked
    assert all("release%232" in path for path in asked)


def test_a_setting_github_refuses_to_show_is_cannot_read_and_fails_the_run(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    answer_with(answers, "public-tool/actions/permissions", 403, "Resource not accessible by integration")
    status, report = checker.run()
    assert status == OFF_KIT
    block = block_of(report, "public-tool").splitlines()
    assert block[0] == f"cannot read: {OWNER}/public-tool"
    expected = (
        f"  actions pinned to a commit: cannot read, GitHub answered 403 to GET /repos/{OWNER}/public-tool/actions/permissions: "
    )
    assert block[1] == expected + "Resource not accessible by integration"


def test_branch_rules_github_refuses_to_show_are_cannot_read(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    answer_with(answers, "public-tool/rules/branches/main?per_page=100", 403, "Resource not accessible by integration")
    answer_with(answers, "public-tool/branches/main/protection", 404, "Branch not protected")
    status, report = checker.run()
    assert status == OFF_KIT
    expected = f"GitHub answered 403 to GET /repos/{OWNER}/public-tool/rules/branches/main: Resource not accessible by integration"
    assert f"  CodeQL required to merge: cannot read, {expected}" in block_of(report, "public-tool").splitlines()


def test_a_field_github_leaves_out_for_a_narrower_token_is_cannot_read(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    del answers[repository_path("public-tool")]["body"]["security_and_analysis"]
    status, report = checker.run()
    assert status == OFF_KIT
    block = block_of(report, "public-tool")
    assert block.startswith(f"cannot read: {OWNER}/public-tool")
    assert f"  push protection: cannot read, GitHub's answer to GET /repos/{OWNER}/public-tool has no " in block


def test_dependabot_alerts_off_is_named_as_differing_not_unreadable(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    answer_with(answers, "public-tool/vulnerability-alerts", 404, "Not Found")
    status, report = checker.run()
    assert status == OFF_KIT
    assert "  dependabot alerts: disabled, the kit wants enabled" in block_of(report, "public-tool").splitlines()


def test_a_private_repository_is_not_held_to_settings_github_offers_only_public_ones(checker: Checker) -> None:
    _, report = checker.run()
    assert block_of(report, "private-app") == f"match: {OWNER}/private-app"


def test_a_private_repository_is_only_counted_unless_asked_by_name(answers: Answers, checker: Checker) -> None:
    answer_with(answers, "private-app/vulnerability-alerts", 404, "Not Found")
    status, report = checker.run(names_private=False)
    assert status == OFF_KIT
    assert "private-app" not in report
    assert "dependabot" not in report
    assert "1 private repositories, not named here: 0 match, 1 differs, 0 cannot read" in report.splitlines()


def waited_out(_seconds: float) -> None:
    pass


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 503, "body": {"message": "Service Unavailable"}},
        {"status": 429, "body": {"message": "API rate limit exceeded"}, "headers": {"retry-after": "1800"}},
    ],
    ids=["server error", "rate limit"],
)
def test_a_failing_private_repository_read_leaves_its_name_on_neither_output_nor_log(
    failure: dict[str, Any], answers: Answers, checker: Checker, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("time.sleep", waited_out)
    caplog.set_level(logging.WARNING)
    answers[repository_path("private-app/vulnerability-alerts")] = failure
    status, report = checker.run(names_private=False)
    assert status == OFF_KIT
    assert "1 private repositories, not named here: 0 match, 0 differs, 1 cannot read" in report.splitlines()
    for shown in (report, checker.errors, caplog.text):
        assert "private-app" not in shown


def test_a_rate_limited_read_is_cannot_read_at_once_not_after_waiting_for_the_reset(
    answers: Answers, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_to_wait(seconds: float) -> None:
        pytest.fail(f"the check waited {seconds} seconds for a rate limit to reset")

    monkeypatch.setattr("time.sleep", refuse_to_wait)
    limited = repository_path("public-tool/vulnerability-alerts")
    answers[limited] = {"status": 429, "body": {"message": "API rate limit exceeded"}, "headers": {"retry-after": "1800"}}
    status, report = checker.run()
    assert status == OFF_KIT
    assert block_of(report, "public-tool").startswith(f"cannot read: {OWNER}/public-tool")
    assert checker.github.times_asked(limited) == 1


@pytest.mark.parametrize("refusal", [403, 404])
def test_classic_protection_still_proves_the_main_branch_rule_when_branch_rules_are_refused(
    refusal: int, answers: Answers, checker: Checker
) -> None:
    answer_with(answers, "private-app/rules/branches/main?per_page=100", refusal, "Resource not accessible by integration")
    _, report = checker.run()
    assert "default branch" not in block_of(report, "private-app")


@pytest.mark.parametrize(
    ("protection", "proven", "unproven"),
    [
        ({"required_pull_request_reviews": {}}, "pull request required", "status checks required"),
        ({"required_status_checks": {"contexts": ["test"]}}, "status checks required", "pull request required"),
    ],
    ids=["only reviews", "only status checks"],
)
def test_classic_protection_proves_only_the_protection_it_holds_when_branch_rules_are_refused(
    protection: dict[str, Any], proven: str, unproven: str, answers: Answers, checker: Checker
) -> None:
    answer_with(answers, "private-app/rules/branches/main?per_page=100", 403, "Resource not accessible by integration")
    answers[repository_path("private-app/branches/main/protection")] = {"status": 200, "body": protection}
    status, report = checker.run()
    assert status == OFF_KIT
    block = block_of(report, "private-app")
    assert proven not in block
    assert f"  {unproven} on the default branch: cannot read, GitHub answered 403 to GET " in block


def test_refused_branch_rules_and_no_classic_protection_are_cannot_read_not_false(answers: Answers, checker: Checker) -> None:
    answer_with(answers, "private-app/rules/branches/main?per_page=100", 403, "Resource not accessible by integration")
    answer_with(answers, "private-app/branches/main/protection", 404, "Branch not protected")
    status, report = checker.run()
    assert status == OFF_KIT
    block = block_of(report, "private-app").splitlines()
    assert block[0] == f"cannot read: {OWNER}/private-app"
    refused = f"GitHub answered 403 to GET /repos/{OWNER}/private-app/rules/branches/main: Resource not accessible by integration"
    assert f"  pull request required on the default branch: cannot read, {refused}" in block


def test_classic_branch_protection_satisfies_the_main_branch_rule(checker: Checker) -> None:
    _, report = checker.run()
    assert "default branch" not in block_of(report, "private-app")


def test_an_unprotected_default_branch_is_named_as_differing(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    answer_with(answers, "private-app/branches/main/protection", 404, "Branch not protected")
    status, report = checker.run()
    assert status == OFF_KIT
    block = block_of(report, "private-app").splitlines()
    assert "  pull request required on the default branch: false, the kit wants true" in block
    assert "  status checks required on the default branch: false, the kit wants true" in block


def test_a_declared_difference_is_shown_with_its_reason_and_does_not_fail_the_run(checker: Checker) -> None:
    status, report = checker.run()
    assert status == ON_KIT
    assert block_of(report, "odoo-tool").splitlines() == [f"match: {OWNER}/odoo-tool", "  licence: LGPL-3.0, declared: Odoo product"]


def test_a_departure_other_than_the_declared_value_differs(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    answers[repository_path("odoo-tool")]["body"]["license"] = None
    status, report = checker.run()
    assert status == OFF_KIT
    expected = "  licence: none, the kit wants MIT and kit/settings.toml declares LGPL-3.0 for it: Odoo product"
    assert expected in block_of(report, "odoo-tool").splitlines()


def test_a_declared_difference_that_no_longer_holds_fails_so_the_kit_file_is_corrected(answers: Answers, checker: Checker) -> None:
    checker.assert_on_kit()
    answers[repository_path("odoo-tool")]["body"]["license"]["spdx_id"] = "MIT"
    status, report = checker.run()
    assert status == OFF_KIT
    expected = "  licence: matches the kit, so its declared difference in kit/settings.toml is no longer true"
    assert expected in block_of(report, "odoo-tool").splitlines()


def test_a_declared_difference_without_the_value_it_allows_stops_before_asking_github(checker: Checker) -> None:
    checker.kit["differences"]["odoo-tool"]["licence"] = {"reason": "Odoo product"}
    status, _ = checker.run()
    assert status == FAILED
    assert checker.github.asked == []


def test_forks_and_archived_repositories_are_never_read(answers: Answers, checker: Checker) -> None:
    for listing in (PUBLIC_LISTING, OWN_LISTING):
        for repo in answers[listing]["body"]:
            repo["fork"] = repo["name"] == "odoo-tool"
            repo["archived"] = repo["name"] == "public-tool"
    checker.kit["differences"].pop("odoo-tool")
    _, report = checker.run()
    assert reported_repositories(report) == [f"{OWNER}/private-app"]
    read = [path for _, path in checker.github.asked if path.startswith("/repos/")]
    assert read
    assert all(path.startswith(repository_path("private-app")) for path in read)


def test_a_difference_declared_for_a_repository_not_read_fails_the_run(checker: Checker) -> None:
    checker.assert_on_kit()
    checker.kit["differences"]["renamed-away"] = {"licence": dict(ODOO_LICENCE)}
    status, report = checker.run()
    assert status == OFF_KIT
    assert f"differs: kit/settings.toml declares differences for {OWNER}/renamed-away, which is not a non-archived" in report


def test_a_kit_setting_the_check_cannot_read_stops_before_asking_github(checker: Checker) -> None:
    checker.kit["settings"]["wiki enabled"] = {"kit": "not in the kit", "expected": False}
    status, _ = checker.run()
    assert status == FAILED
    assert checker.github.asked == []


def test_the_checked_in_kit_names_only_settings_the_check_can_read() -> None:
    kit = CHECKED["read_kit"](CHECKED["KIT"])
    assert {setting.name for setting in kit.settings} == set(CHECKED["READERS"])


def test_the_check_sends_github_nothing_but_reads(checker: Checker) -> None:
    checker.run()
    assert checker.github.asked
    sent = {(method, path.startswith(f"{GRAPHQL} ")) for method, path in checker.github.asked}
    assert sent == {("GET", False), ("POST", True)}
    assert checker.github.documents
    assert all(is_only_queries(document) for document in checker.github.documents)


def test_a_graphql_mutation_beside_a_query_is_not_taken_for_a_read() -> None:
    document = "query Read { viewer { login } } mutation Write { deleteRepository(input: {repositoryId: 1}) { clientMutationId } }"
    assert not is_only_queries(document)


def test_merge_settings_github_leaves_out_of_the_rest_answer_are_read_through_graphql(answers: Answers, checker: Checker) -> None:
    assert "allow_squash_merge" not in answers[repository_path("public-tool")]["body"]
    checker.assert_on_kit()
    merge_settings_of(answers, "public-tool")["squashMergeAllowed"] = True
    status, report = checker.run()
    assert status == OFF_KIT
    assert block_of(report, "public-tool").splitlines() == [
        f"differs: {OWNER}/public-tool",
        "  squash merging allowed: true, the kit wants false",
    ]


def test_each_repository_merge_settings_are_queried_once_for_all_four(checker: Checker) -> None:
    checker.assert_on_kit()
    assert [checker.github.times_queried(name) for name in ("public-tool", "odoo-tool", "private-app")] == [1, 1, 1]


MERGE_SETTING_NAMES = ("delete branch on merge", "merge commits allowed", "squash merging allowed", "rebase merging allowed")


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        (
            {"status": 200, "body": {"data": {"repository": None}, "errors": [NOT_FOUND_BY_GRAPHQL]}},
            f"GitHub answered 200 to POST /graphql: {NOT_FOUND_BY_GRAPHQL['message']}",
        ),
        (
            {
                "status": 200,
                "body": {
                    "data": {"repository": {"deleteBranchOnMerge": True, "mergeCommitAllowed": True}},
                    "errors": [{"message": "Resource not accessible by integration", "path": ["repository", "squashMergeAllowed"]}],
                },
            },
            "GitHub answered 200 to POST /graphql: Resource not accessible by integration",
        ),
        (
            {"status": 200, "body": {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}},
            "GitHub answered 200 to POST /graphql: API rate limit exceeded",
        ),
        ({"status": 502, "body": {"message": "Bad Gateway"}}, "GitHub answered 502 to POST /graphql: Bad Gateway"),
        ({"status": 200, "body": {}}, f"GitHub's answer to POST /graphql for {OWNER}/private-app is not a GraphQL answer"),
    ],
    ids=["refused", "partial data with errors", "rate limit", "server error", "not a graphql answer"],
)
def test_a_refused_failed_or_partial_graphql_answer_is_cannot_read_for_all_four_and_not_retried(
    answer: dict[str, Any], problem: str, answers: Answers, checker: Checker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_to_wait(seconds: float) -> None:
        pytest.fail(f"the check waited {seconds} seconds to retry a GraphQL read")

    monkeypatch.setattr("time.sleep", refuse_to_wait)
    answers[graphql_key(f"{OWNER}/private-app")] = answer
    status, report = checker.run()
    assert status == OFF_KIT
    block = block_of(report, "private-app").splitlines()
    assert block[0] == f"cannot read: {OWNER}/private-app"
    assert [f"  {name}: cannot read, {problem}" for name in MERGE_SETTING_NAMES] == block[1:]
    assert checker.github.times_queried("private-app") == 1


@pytest.mark.parametrize("left", [None, "absent"], ids=["null", "left out"])
def test_a_merge_setting_graphql_leaves_null_or_out_is_cannot_read(left: str | None, answers: Answers, checker: Checker) -> None:
    settings = merge_settings_of(answers, "public-tool")
    if left is None:
        settings["rebaseMergeAllowed"] = None
    else:
        del settings["rebaseMergeAllowed"]
    status, report = checker.run()
    assert status == OFF_KIT
    missing = f"GitHub's answer to POST /graphql gives this token no rebaseMergeAllowed for {OWNER}/public-tool"
    assert block_of(report, "public-tool").splitlines() == [
        f"cannot read: {OWNER}/public-tool",
        f"  rebase merging allowed: cannot read, {missing}",
    ]


def test_a_graphql_error_naming_a_private_repository_reaches_neither_output_nor_log(
    answers: Answers, checker: Checker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    answers[graphql_key(f"{OWNER}/private-app")] = {
        "status": 200,
        "body": {"data": {"repository": None}, "errors": [NOT_FOUND_BY_GRAPHQL]},
    }
    status, report = checker.run(names_private=False)
    assert status == OFF_KIT
    assert "1 private repositories, not named here: 0 match, 0 differs, 1 cannot read" in report.splitlines()
    for shown in (report, checker.errors, caplog.text):
        assert "private-app" not in shown


def test_an_app_installation_token_also_reads_the_private_repositories_installed_on(answers: Answers, checker: Checker) -> None:
    installed = answers.pop(OWN_LISTING)["body"]
    answers[INSTALLATION_LISTING] = {"status": 200, "body": {"total_count": len(installed), "repositories": installed}}
    _, report = checker.run(APP_INSTALLATION)
    assert f"{OWNER}/private-app" in reported_repositories(report)
    assert ("GET", INSTALLATION_LISTING) in checker.github.asked


def own_listing_entry(answers: Answers, repository: str) -> dict[str, Any]:
    return next(entry for entry in answers[OWN_LISTING]["body"] if entry["name"] == repository)


def test_a_repository_github_does_not_say_is_public_is_counted_as_private(answers: Answers, checker: Checker) -> None:
    del own_listing_entry(answers, "private-app")["private"]
    _, report = checker.run(names_private=False)
    assert "private-app" not in report
    assert "1 private repositories, not named here: 1 match, 0 differs, 0 cannot read" in report.splitlines()


def test_a_malformed_repository_listing_fails_without_showing_what_github_sent(answers: Answers, checker: Checker) -> None:
    own_listing_entry(answers, "private-app")["owner"] = f"{OWNER}/private-app"
    status, report = checker.run(names_private=False)
    assert status == FAILED
    assert "ValidationError" in checker.errors
    for shown in (report, checker.errors):
        assert "private-app" not in shown


def test_a_stalled_connection_is_given_up_on_long_before_the_job_ends() -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    CHECKED["reading_client"](APP_INSTALLATION, httpx.MockTransport(answer)).request("GET", "/zen")

    waits = sent[0].extensions["timeout"]
    assert waits.keys() == {"connect", "read", "write", "pool"}
    assert all(wait is not None and wait < A_MINUTE for wait in waits.values())

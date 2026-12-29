import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
import watch as watch_module
from scripted_clock import HUNG_SECONDS, NEVER_ANSWERS, NOW, on_a_scripted_clock, seconds_passed
from tester.grade import CheckRun, conclusion
from watch import RUN_STARTS_WITHIN, GitHubReadError, Pull, Watch, add_pull_request_arguments, seconds_in

WATCH = Path(__file__).resolve().parents[1] / "skills" / "checks-watch" / "scripts" / "watch.py"
OLD = "a" * 40
NEW = "b" * 40
NEWER = "c" * 40
ACTIONS = 15368
UNKNOWN_EXIT = 2
SCRIPTED_ANSWERS = 80
TRIES_WITHIN_TWO_SECONDS_OF_BACKOFF = 2
READS_ONE_SECOND_APART_WITHIN_THREE = 3
LOG_BUDGET_SECONDS = 10
READS_BEFORE_AN_ANSWER = 3
RESULT = re.compile(r"^checks-watch: (?:passed|failed) ", re.MULTILINE)
PULL = {
    "number": 5,
    "url": "https://github.com/owner/tester/pull/5",
    "headRefName": "t/run",
    "headRepository": {"name": "tester"},
    "headRepositoryOwner": {"login": "owner"},
}
FAILED_LOG = (
    'slow\tRun the check\t﻿2026-12-06T17:59:59.1Z ##[group]Run test "$outcome" = pass\n'
    'slow\tRun the check\ttest "$outcome" = pass\n'
    "slow\tRun the check\t2026-12-06T17:59:59.2Z ##[endgroup]\n"
    f"slow\tRun the check\t2026-12-06T18:00:00.1234567Z \x1b[31mTESTER-MARKER {NEW}\x1b[0m\n"
    "slow\tRun the check\t2026-12-06T18:00:01Z ##[error]Process completed with exit code 1.\n"
)
REQUIRE_DEPLOY = [
    {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "deploy", "integration_id": 99}]}}
]

STAND_IN_GH = """\
import json, os, sys
scenario = json.load(open(os.environ["SCENARIO"]))
calls = os.environ["SCENARIO"] + ".calls"
with open(calls, "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sum(1 for _ in open(calls)) > scenario["answers"]:
    sys.exit("gh: the test's scripted answers are over")
sys.stderr.write("hint: gh can print advice here on any call\\n")
for kind, body in (("cut", '{"cut short": '), ("null", "null")):
    for part, times in scenario.get(kind, {}).items():
        if part in " ".join(sys.argv[1:]) and sum(1 for line in open(calls) if part in line) <= times:
            print(body, end="")
            sys.exit()
reads = sum(1 for line in open(calls) if "/pulls/" in line or "/compare/" in line)
phase = scenario["phases"][min(max(reads, 1), len(scenario["phases"])) - 1]
arguments = sys.argv[1:]
if arguments[:2] == ["pr", "view"]:
    if scenario["pull"] is None:
        sys.exit("no pull requests found for branch \\"main\\"")
    requested = arguments[arguments.index("--json") + 1].split(",")
    print(json.dumps({field: scenario["pull"][field] for field in requested}))
    sys.exit()
if arguments[:2] == ["repo", "view"]:
    print(json.dumps({"url": "https://github.com/owner/tester", "defaultBranchRef": {"name": "main"}}))
    sys.exit()
if "POST" in arguments:
    request = sys.stdin.read() if "--input" in arguments else ""
    with open(os.environ["SCENARIO"] + ".comments", "a") as posted:
        posted.write(json.dumps({"arguments": arguments, "input": request}) + "\\n")
    number = sum(1 for _ in open(os.environ["SCENARIO"] + ".comments"))
    print(json.dumps({"html_url": f"{scenario['pull']['url']}#issuecomment-{number}"}))
    sys.exit()
if arguments[:2] == ["run", "view"]:
    if scenario.get("log_fails"):
        sys.exit("gh: HTTP 502: Bad Gateway")
    print(scenario["log"], end="")
    sys.exit()
path = arguments[-1]
for stalled in phase.get("stall", scenario.get("stall", [])):
    if stalled in path:
        sys.exit(scenario["never_answers"])
for refused in scenario.get("refuse", []):
    if refused in path:
        sys.exit(f"gh: HTTP 403: Resource not accessible by integration ({path})")
for part, message in scenario.get("limited", {}).items():
    if part in path:
        sys.exit(message)
for part, failures in scenario.get("flaky", {}).items():
    if part in path and sum(1 for line in open(calls) if part in line) <= failures:
        sys.exit("unexpected end of JSON input")
head = phase["shown"]
push = scenario.get("push")
if push and sum(1 for line in open(calls) if "/check-runs" in line) >= push["after_check_reads"]:
    head = push["head"]
    phase = {**phase, "shown": head, "tip": head}
sha = path.split("/commits/")[1].split("/")[0] if "/commits/" in path else head
if path == "graphql":
    answer = scenario.get("viewer", {"data": {"viewer": {"login": "seat[bot]"}}})
elif "/issues/" in path:
    answer = scenario.get("comment_pages", [scenario.get("comments", [])])
    if os.path.exists(os.environ["SCENARIO"] + ".comments"):
        for number, line in enumerate(open(os.environ["SCENARIO"] + ".comments"), 1):
            body = json.loads(json.loads(line)["input"])["body"]
            at = f"2027-01-01T00:00:{number:02}Z"
            url = f"{scenario['pull']['url']}#issuecomment-{number}"
            posted = {"html_url": url, "user": {"login": "seat[bot]"}, "body": body, "created_at": at, "updated_at": at}
            answer[-1] = answer[-1] + [posted]
elif path == "rate_limit":
    answer = scenario["limits"]
elif path.startswith("apps/"):
    answer = {"id": scenario["apps"][path.removeprefix("apps/")]}
elif "/rules/branches/" in path:
    base = path.split("/rules/branches/")[1]
    answer = [phase.get("rules", scenario.get("rules_for", {}).get(base, scenario.get("rules", [])))]
    added = scenario.get("added")
    if added and sum(1 for line in open(calls) if "/rules/branches/" in line) >= added["at_rules_read"]:
        answer = [added["rules"]]
elif "/branches/" in path:
    answer = scenario.get("branch", {"protected": False})
elif "/pulls/" in path:
    answer = {"head": {"sha": head}, "base": {"ref": phase.get("base", "main")}}
elif "/compare/" in path:
    answer = {"status": phase.get("compared", "identical"), "base_commit": {"sha": phase.get("tip", head)}}
elif path.endswith(f"/commits/{sha}"):
    answer = {"sha": head}
elif "/git/ref/heads/" in path:
    answer = {"object": {"sha": phase.get("tip", head)}}
elif "/check-runs" in path:
    answer = [{"check_runs": phase.get("runs", {}).get(sha, [])}]
elif "/status" in path:
    answer = phase.get("statuses", {}).get(sha, [{"state": "pending", "total_count": 0, "statuses": []}])
else:
    answer = phase.get("workflows", [{"workflow_runs": []}])
if "--slurp" in arguments and "--paginate" not in arguments:
    sys.exit("`--paginate` required when passing `--slurp`")
if isinstance(answer, dict) or "--slurp" in arguments:
    print(json.dumps(answer))
elif "--paginate" not in arguments:
    print(json.dumps(answer[0]))
elif all(isinstance(page, list) for page in answer):
    print(json.dumps([entry for page in answer for entry in page]))
else:
    print("".join(json.dumps(page) for page in answer))
"""


def run(
    name: str, status: str = "completed", outcome: str | None = "success", job: int = 11, app: int = ACTIONS
) -> dict[str, object]:
    slug = "github-actions" if app == ACTIONS else "other-app"
    return {
        "name": name,
        "status": status,
        "conclusion": outcome,
        "id": job,
        "app": {"id": app, "slug": slug},
        "html_url": f"https://example.invalid/{name}",
        "check_suite": {"id": 0},
    }


def in_suite(check: dict[str, object], suite: int) -> dict[str, object]:
    return check | {"check_suite": {"id": suite}}


GREEN = [run("fast"), run("slow", job=12)]
RUNNING = [run("fast"), run("slow", "in_progress", None, 12)]
RED = [run("fast"), run("slow", outcome="failure", job=12)]


def workflow_page(*runs: tuple[str, str], suite: int = -1) -> dict[str, object]:
    return {
        "workflow_runs": [
            {"id": name, "name": name, "status": status, "workflow_id": name, "check_suite_id": suite} for name, status in runs
        ]
    }


def seconds_allowed(arguments: tuple[str, ...]) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    add_pull_request_arguments(parser, "pr checks")
    return seconds_in(parser.parse_known_args(arguments)[0].timeout) or 0


def watched(
    folder: Path, scenario: dict[str, object], *arguments: str, record: Path | None = None
) -> tuple[int, str, list[list[str]]]:
    stubs = folder / "bin"
    stubs.mkdir(parents=True, exist_ok=True)
    gh = stubs / "gh"
    gh.write_text(f"#!{sys.executable} -IS\n{STAND_IN_GH}")
    gh.chmod(0o700)
    path = folder / "scenario.json"
    scripted = {"pull": PULL, "log": FAILED_LOG, "answers": SCRIPTED_ANSWERS, "never_answers": NEVER_ANSWERS}
    path.write_text(json.dumps(scripted | scenario))
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "SCENARIO": str(path)} | ({"CHECKS_WATCH_RECORD": str(record)} if record else {})
    command = on_a_scripted_clock(folder, WATCH, *arguments)
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=HUNG_SECONDS, check=False)  # noqa: S603 the catalog's own script
    assert seconds_passed(folder) <= seconds_allowed(arguments), "the watch went on past its --timeout"
    calls_file = folder / "scenario.json.calls"
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
    return result.returncode, result.stdout + result.stderr, calls


def watched_until_the_answers_run_out(folder: Path, scenario: dict[str, object], *arguments: str) -> tuple[int, str]:
    status, out, _ = watched(folder, scenario, "-i", "0", *arguments)
    return status, out


def never_answered(status: int, out: str) -> bool:
    return status == UNKNOWN_EXIT and RESULT.search(out) is None and "scripted answers are over" in last_line(out)


def phases(*states: dict[str, object], **extra: object) -> dict[str, object]:
    return {"phases": list(states), **extra}


def last_line(out: str) -> str:
    return out.strip().splitlines()[-1]


def test_watch_waits_out_the_stale_head_after_a_push_and_quotes_the_new_heads_failed_log(tmp_path: Path) -> None:
    status, out, _ = watched(
        tmp_path,
        phases(
            {"shown": OLD, "tip": NEW, "runs": {OLD: GREEN}},
            {"shown": NEW, "runs": {NEW: RUNNING}},
            {"shown": NEW, "runs": {NEW: RED}},
        ),
        "5",
        "-i",
        "0",
    )

    assert status == 1
    assert f"checks-watch: failed on {NEW}" in out
    assert f"  End of its failed step's log:\n  TESTER-MARKER {NEW}\n  ##[error]Process completed with exit code 1.\n" in out
    assert f"passed on {OLD}" not in out


def test_watch_never_reads_no_checks_yet_as_done(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW}, {"shown": NEW}, {"shown": NEW, "runs": {NEW: GREEN}}), "-i", "0")

    assert status == 0
    assert f"checks-watch: passed on {NEW}" in out
    assert "No checks on" in out


def test_watch_unknown_at_its_bound_names_what_it_waited_for(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW}), "-i", "600", "--timeout", "10s")

    assert status == UNKNOWN_EXIT
    assert last_line(out) == f"checks-watch: UNKNOWN on {NEW}: No checks on {NEW} yet, and --timeout 10s ran out"
    assert seconds_passed(tmp_path) == seconds_in("10s")


def test_watch_with_checks_still_running_never_answers(tmp_path: Path) -> None:
    status, out = watched_until_the_answers_run_out(tmp_path, phases({"shown": NEW, "runs": {NEW: RUNNING}}))

    assert never_answered(status, out)
    assert f"Still running on {NEW}: slow." in out


def test_watch_waits_for_a_workflow_still_queued_after_other_checks_finished(tmp_path: Path) -> None:
    queued = [workflow_page(("deploy-preview", "queued"))]
    status, out, _ = watched(
        tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}, "workflows": queued}, {"shown": NEW, "runs": {NEW: RED}}), "-i", "0"
    )

    assert (status, "deploy-preview" in out) == (1, True)


def test_watch_follows_a_push_that_lands_while_it_waits(tmp_path: Path) -> None:
    status, out, _ = watched(
        tmp_path,
        phases(
            {"shown": NEW, "runs": {NEW: RUNNING}},
            {"shown": NEWER, "runs": {NEW: RED, NEWER: RUNNING}},
            {"shown": NEWER, "runs": {NEW: RED, NEWER: GREEN}},
        ),
        "-i",
        "0",
    )

    assert status == 0
    assert f"checks-watch: passed on {NEWER}" in out


def test_watch_does_not_pass_while_a_required_check_has_not_started(tmp_path: Path) -> None:
    deployed = [*GREEN, run("deploy", job=13, app=99)]
    late = phases(
        {"shown": NEW, "runs": {NEW: GREEN}},
        {"shown": NEW, "runs": {NEW: GREEN}},
        {"shown": NEW, "runs": {NEW: deployed}},
        rules=REQUIRE_DEPLOY,
    )

    late_status, late_out, _ = watched(tmp_path / "late", late, "-i", "0")
    never = watched_until_the_answers_run_out(tmp_path / "never", phases({"shown": NEW, "runs": {NEW: GREEN}}, rules=REQUIRE_DEPLOY))

    assert (late_status, "Required checks have not started" in late_out) == (0, True)
    assert never_answered(*never)
    assert f"Required checks have not started on {NEW}: deploy." in never[1]


def test_watch_counts_a_required_check_only_from_the_app_the_rule_names(tmp_path: Path) -> None:
    impostor = [*GREEN, run("deploy", job=13, app=7)]

    status, out = watched_until_the_answers_run_out(tmp_path, phases({"shown": NEW, "runs": {NEW: impostor}}, rules=REQUIRE_DEPLOY))

    assert never_answered(status, out)
    assert f"Required checks have not started on {NEW}: deploy." in out


def test_required_reads_only_the_checks_the_base_branch_requires(tmp_path: Path) -> None:
    protection = {"required_status_checks": {"enforcement_level": "everyone", "contexts": ["fast"], "checks": []}}
    branch = {"protected": True, "protection": protection}

    status, out, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: RED}}, branch=branch), "--required", "-i", "0")

    assert status == 0
    assert f"checks-watch: passed on {NEW}" in out
    assert "slow" not in out.split("checks-watch:")[1]


def test_required_where_the_base_branch_requires_no_checks_says_so_without_waiting_once_it_read_that_twice(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW}), "--required")

    assert status == UNKNOWN_EXIT
    assert f"UNKNOWN on {NEW}: main requires no checks" in last_line(out)
    assert seconds_passed(tmp_path) == 0


@pytest.mark.parametrize(("outcome", "status", "answer"), [("success", 0, "passed"), ("failure", 1, "failed")])
def test_required_answers_by_a_check_the_base_branch_starts_to_require_between_reads(
    tmp_path: Path, outcome: str, status: int, answer: str
) -> None:
    deployed: dict[str, object] = {"shown": NEW, "runs": {NEW: [*GREEN, run("deploy", outcome=outcome, job=13, app=99)]}}
    required_by_the_second_look = phases(deployed, added={"at_rules_read": 3, "rules": REQUIRE_DEPLOY})

    later_status, out, _ = watched(tmp_path, required_by_the_second_look, "--required")

    assert (later_status, f"checks-watch: {answer} on {NEW}" in out) == (status, True)


def test_unreadable_required_checks_are_named_in_the_result_and_refuse_required(tmp_path: Path) -> None:
    hidden = phases({"shown": NEW, "runs": {NEW: GREEN}}, branch={"protected": True, "protection": {}})

    status, out, _ = watched(tmp_path / "plain", hidden, "-i", "0")
    only_status, only_out, _ = watched(tmp_path / "only", hidden, "--required")

    assert status == 0
    assert last_line(out).startswith("GitHub did not say all the checks that main requires")
    assert only_status == UNKNOWN_EXIT
    assert "--required needs" in last_line(only_out)


def test_a_workflow_a_ruleset_requires_is_named_as_uncovered_because_its_checks_have_no_names_yet(tmp_path: Path) -> None:
    required = [{"type": "workflows", "parameters": {"workflows": [{"path": ".github/workflows/deploy.yml"}]}}]

    status, out, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, rules=required), "-i", "0")

    assert status == 0
    assert "a ruleset requires .github/workflows/deploy.yml" in last_line(out)


def test_watch_reads_github_on_the_pull_requests_own_host(tmp_path: Path) -> None:
    enterprise = PULL | {"url": "https://ghe.example.invalid/owner/tester/pull/5"}

    status, _, calls = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, pull=enterprise), "-i", "0")

    api_calls = [call for call in calls if call[0] == "api"]
    assert status == 0
    assert api_calls
    assert all(call[1:3] == ["--hostname", "ghe.example.invalid"] for call in api_calls)


def watched_through(folder: Path, *states: dict[str, object]) -> tuple[int, str]:
    status, out, _ = watched(folder, phases(*states), "-i", "0")
    return status, out


def test_watch_does_not_answer_from_a_snapshot_that_changed_while_it_read(tmp_path: Path) -> None:
    rerun = [run("fast"), run("slow", "queued", None, 14)]
    status, out = watched_through(
        tmp_path, {"shown": NEW, "runs": {NEW: RED}}, {"shown": NEW, "runs": {NEW: rerun}}, {"shown": NEW, "runs": {NEW: GREEN}}
    )

    assert status == 0
    assert "checks-watch: failed" not in out


def test_watch_rechecks_the_head_after_reading_failure_logs(tmp_path: Path) -> None:
    status, out = watched_through(
        tmp_path, {"shown": NEW, "runs": {NEW: RED}}, {"shown": NEW, "runs": {NEW: RED}}, {"shown": NEWER, "runs": {NEWER: GREEN}}
    )

    assert status == 0
    assert f"checks-watch: passed on {NEWER}" in out
    assert "checks-watch: failed" not in out


def test_timeout_bounds_the_whole_watch_when_gh_never_answers(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW}, stall=["repos/"]), "--timeout", "2s")

    assert status == UNKNOWN_EXIT
    assert "--timeout 2s" in last_line(out)
    assert "gh api repos/owner/tester/pulls/5" in last_line(out)
    assert seconds_passed(tmp_path) == seconds_in("2s")


def test_a_read_that_never_answers_is_named_even_after_the_watch_said_a_check_is_running(tmp_path: Path) -> None:
    running: dict[str, object] = {"shown": NEW, "runs": {NEW: RUNNING}}
    status, out, _ = watched(tmp_path, phases(running, running, running | {"stall": ["/pulls/"]}), "--timeout", "30s")

    assert status == UNKNOWN_EXIT
    assert f"Still running on {NEW}: slow." in out
    assert NEW in last_line(out)
    assert "--timeout 30s" in last_line(out)
    assert "gh api repos/owner/tester/pulls/5" in last_line(out)


@pytest.mark.parametrize("duration", ["5x", "99999h", "1m30s", ""])
def test_bad_duration_is_unknown_with_exit_two(tmp_path: Path, duration: str) -> None:
    status, out, calls = watched(tmp_path, phases({"shown": NEW}), f"--timeout={duration}")

    assert (status, calls) == (UNKNOWN_EXIT, [])
    assert last_line(out).startswith("checks-watch: UNKNOWN on no head yet: --timeout takes a duration")


def test_watch_reads_every_page_of_statuses_and_workflow_runs(tmp_path: Path) -> None:
    pending_on_page_two = [
        {"state": "pending", "total_count": 2, "statuses": [{"context": "lint", "state": "success"}]},
        {"state": "pending", "total_count": 2, "statuses": [{"context": "deploy", "state": "pending"}]},
    ]
    queued_on_page_two = [workflow_page(), workflow_page(("nightly", "in_progress"))]
    state: dict[str, object] = {
        "shown": NEW,
        "runs": {NEW: GREEN},
        "statuses": {NEW: pending_on_page_two},
        "workflows": queued_on_page_two,
    }

    status, out = watched_until_the_answers_run_out(tmp_path, phases(state))

    assert never_answered(status, out)
    assert f"Still running on {NEW}: deploy, nightly." in out


@pytest.mark.parametrize("outcome", ["success", "neutral", "skipped", "failure", "cancelled", "timed_out", "action_required"])
def test_watch_and_grader_agree_on_every_check_conclusion(tmp_path: Path, outcome: str) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: [run("fast", outcome=outcome)]}}), "-i", "0")

    graded = conclusion((CheckRun("fast", outcome, datetime.now(UTC), 1),))
    assert status == {"passed": 0, "failed": 1}[graded]
    assert f"checks-watch: {graded} on {NEW}" in out


@pytest.mark.parametrize(
    "arguments",
    [
        ("https://github.com/owner/tester/pull/5", "-R", "owner/tester"),
        ("-R", "owner/tester", "t/run"),
        ("5", "--repo=owner/tester", "--watch"),
    ],
)
def test_watch_takes_the_pull_request_and_repository_as_gh_pr_checks_does(tmp_path: Path, arguments: tuple[str, ...]) -> None:
    status, _, calls = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}), *arguments, "-i", "0")

    selector = next(argument for argument in arguments if argument[0] != "-" and argument != "owner/tester")
    assert status == 0
    assert calls[0][:3] == ["pr", "view", selector]
    assert "owner/tester" in " ".join(calls[0])


def test_watch_refuses_an_unknown_option_and_shows_its_usage(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW}), "--wait")

    assert status == UNKNOWN_EXIT
    assert "unrecognized arguments: --wait" in out
    assert "usage: watch.py" in out


def test_watch_that_cannot_find_the_pull_request_is_unknown_with_ghs_reason(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, {"pull": None, "phases": [{"shown": NEW}]})

    assert status == UNKNOWN_EXIT
    assert last_line(out).startswith("checks-watch: UNKNOWN on no head yet: gh pr view failed: ")
    assert last_line(out).endswith('no pull requests found for branch "main"')


def test_push_during_the_final_read_of_the_checks_is_followed_not_answered_with_the_old_heads_result(tmp_path: Path) -> None:
    pushed = phases({"shown": NEW, "runs": {NEW: RED, NEWER: GREEN}}, push={"after_check_reads": 3, "head": NEWER})

    status, out, _ = watched(tmp_path, pushed, "-i", "0")

    assert status == 0
    assert f"checks-watch: passed on {NEWER}" in out
    assert "checks-watch: failed" not in out


@pytest.mark.parametrize("refused", ["/rules/branches/", "tester/branches/main"])
def test_required_check_from_one_source_is_kept_when_the_other_source_refuses(tmp_path: Path, refused: str) -> None:
    protection = {"required_status_checks": {"enforcement_level": "everyone", "checks": [{"context": "deploy", "app_id": 99}]}}
    scenario = phases(
        {"shown": NEW, "runs": {NEW: GREEN}}, rules=REQUIRE_DEPLOY, branch={"protected": True, "protection": protection}
    )

    status, out = watched_until_the_answers_run_out(tmp_path, scenario | {"refuse": [refused]})

    assert never_answered(status, out)
    assert f"Required checks have not started on {NEW}: deploy." in out


def test_required_ignores_optional_workflows_and_statuses_still_pending(tmp_path: Path) -> None:
    protection = {"required_status_checks": {"enforcement_level": "everyone", "contexts": ["fast"]}}
    optional_status = [{"state": "pending", "total_count": 1, "statuses": [{"context": "lint", "state": "pending"}]}]
    state: dict[str, object] = {
        "shown": NEW,
        "runs": {NEW: GREEN},
        "statuses": {NEW: optional_status},
        "workflows": [workflow_page(("nightly", "queued"))],
    }

    status, out, _ = watched(tmp_path, phases(state, branch={"protected": True, "protection": protection}), "--required", "-i", "1")

    assert status == 0
    assert f"checks-watch: passed on {NEW}" in out


def status_from(creator: dict[str, str]) -> list[dict[str, object]]:
    return [{"state": "success", "total_count": 1, "statuses": [{"context": "deploy", "state": "success", "creator": creator}]}]


def test_app_bound_requirement_is_met_by_a_status_from_that_apps_bot_only(tmp_path: Path) -> None:
    def scenario(creator: dict[str, str]) -> dict[str, object]:
        state: dict[str, object] = {"shown": NEW, "runs": {NEW: GREEN}, "statuses": {NEW: status_from(creator)}}
        return phases(state, rules=REQUIRE_DEPLOY, apps={"deployer": 99, "other": 7})

    by_app, _, _ = watched(tmp_path / "app", scenario({"login": "deployer[bot]", "type": "Bot"}), "-i", "0")
    by_other_app = watched_until_the_answers_run_out(tmp_path / "other", scenario({"login": "other[bot]", "type": "Bot"}))
    by_person = watched_until_the_answers_run_out(tmp_path / "person", scenario({"login": "someone", "type": "User"}))

    assert by_app == 0
    assert never_answered(*by_other_app)
    assert never_answered(*by_person)
    assert f"Required checks have not started on {NEW}: deploy." in by_other_app[1]
    assert f"Required checks have not started on {NEW}: deploy." in by_person[1]


def test_required_counts_a_protected_check_only_from_its_app_even_when_contexts_also_name_it(tmp_path: Path) -> None:
    required = {"enforcement_level": "everyone", "contexts": ["deploy"], "checks": [{"context": "deploy", "app_id": 99}]}
    runs = [run("deploy", outcome="failure", job=13, app=7), run("deploy", job=14, app=99)]
    scenario = phases(
        {"shown": NEW, "runs": {NEW: runs}}, branch={"protected": True, "protection": {"required_status_checks": required}}
    )

    status, out, _ = watched(tmp_path, scenario, "--required", "-i", "0")

    assert status == 0
    assert f"checks-watch: passed on {NEW}" in out


def test_result_says_it_does_not_cover_a_check_not_yet_shown_and_not_required(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}), "-i", "0")

    assert status == 0
    assert last_line(out).endswith("A check that GitHub had not shown yet and that is not required is not covered.")


def test_duration_too_long_to_convert_is_unknown_with_exit_two(tmp_path: Path) -> None:
    status, out, calls = watched(tmp_path, phases({"shown": NEW}), f"--timeout={'9' * 5000}s")

    assert (status, calls) == (UNKNOWN_EXIT, [])
    assert "--timeout takes a duration" in last_line(out)


def test_watch_records_its_own_completed_run_where_the_tester_asks(tmp_path: Path) -> None:
    record = tmp_path / "watch-runs.jsonl"

    status, _, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: RED}}), "-i", "0", record=record)

    runs = [json.loads(line) for line in record.read_text().splitlines()]
    moments = [datetime.fromisoformat(runs[0].pop(moment)) for moment in ("started_at", "ended_at")]
    expected = {
        "script": str(WATCH),
        "pull_request": PULL["url"],
        "head": NEW,
        "exit_status": 1,
        "timeout_seconds": 1800,
        "finished": ["check-run:11", "check-run:12"],
        "running": [],
    }
    assert (status, runs) == (1, [expected])
    assert moments[0] <= moments[1]


def test_watch_record_of_a_timed_out_wait_shows_which_checks_were_still_running(tmp_path: Path) -> None:
    record = tmp_path / "watch-runs.jsonl"

    status, _, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: RUNNING}}), "-i", "1", "--timeout", "3s", record=record)

    run_record = json.loads(record.read_text())
    assert (status, run_record["finished"], run_record["running"]) == (UNKNOWN_EXIT, ["check-run:11"], ["check-run:12"])


@pytest.mark.parametrize(
    "change",
    [
        ({"shown": NEW, "runs": {NEW: GREEN}, "base": "strict"},),
        ({"shown": NEW, "runs": {NEW: GREEN}, "rules": REQUIRE_DEPLOY},),
    ],
    ids=["retargeted", "rule-added"],
)
def test_base_branch_and_its_requirements_are_read_again_during_the_wait(
    tmp_path: Path, change: tuple[dict[str, object], ...]
) -> None:
    scenario = phases({"shown": NEW, "runs": {NEW: GREEN}}, *change, rules_for={"strict": REQUIRE_DEPLOY})

    status, out = watched_until_the_answers_run_out(tmp_path, scenario)

    assert never_answered(status, out)
    assert f"Required checks have not started on {NEW}: deploy." in out


def test_required_waits_for_a_rerun_of_the_workflow_that_produced_a_required_check(tmp_path: Path) -> None:
    protection = {"required_status_checks": {"enforcement_level": "everyone", "contexts": ["slow"]}}
    state: dict[str, object] = {
        "shown": NEW,
        "runs": {NEW: [in_suite(run("fast"), 7), in_suite(run("slow", job=12), 7)]},
        "workflows": [workflow_page(("checks", "in_progress"), suite=7)],
    }

    status, out = watched_until_the_answers_run_out(
        tmp_path, phases(state, branch={"protected": True, "protection": protection}), "--required"
    )

    assert never_answered(status, out)
    assert f"Still running on {NEW}: checks." in out


def test_requirement_added_during_the_final_read_keeps_the_watch_from_passing(tmp_path: Path) -> None:
    scenario = phases({"shown": NEW, "runs": {NEW: GREEN}}, added={"at_rules_read": 6, "rules": REQUIRE_DEPLOY})

    status, out = watched_until_the_answers_run_out(tmp_path, scenario)

    assert never_answered(status, out)
    assert f"Required checks have not started on {NEW}: deploy." in out


def test_watch_reads_again_after_a_read_github_could_not_finish_and_still_answers(tmp_path: Path) -> None:
    flaky = phases({"shown": NEW, "runs": {NEW: GREEN}}, flaky={"/git/ref/heads/": 1, "/check-runs": 1})

    status, out, _ = watched(tmp_path, flaky, "-i", "0")

    assert status == 0
    assert f"checks-watch: passed on {NEW}" in out
    assert re.search(
        r"^gh api repos/owner/tester/git/ref/heads/t/run failed: .*unexpected end of JSON input; reading again in 1s\.$",
        out,
        re.MULTILINE,
    )


def test_watch_starts_its_reading_again_from_the_pull_request_after_a_failed_read(tmp_path: Path) -> None:
    flaky = phases({"shown": NEW, "runs": {NEW: GREEN}}, flaky={"/check-runs": 1})

    status, _, calls = watched(tmp_path, flaky, "-i", "0")

    failed = next(index for index, call in enumerate(calls) if "/check-runs" in call[-1])
    assert status == 0
    assert calls[failed + 1][-1] == "repos/owner/tester/pulls/5"


def test_watch_backs_off_and_is_unknown_with_the_reads_error_once_another_try_would_pass_its_timeout(tmp_path: Path) -> None:
    never_read = phases({"shown": NEW, "runs": {NEW: GREEN}}, flaky={"/pulls/": 10**6})

    status, out, calls = watched(tmp_path, never_read, "-i", "0", "--timeout", "2s")

    assert status == UNKNOWN_EXIT
    assert sum(1 for call in calls if "/pulls/" in call[-1]) == TRIES_WITHIN_TWO_SECONDS_OF_BACKOFF
    assert last_line(out).startswith("checks-watch: UNKNOWN on no head yet: gh api repos/owner/tester/pulls/5 failed: ")
    assert last_line(out).endswith(
        "unexpected end of JSON input, and --timeout 2s would run out in the 2s before it could read again"
    )


@pytest.mark.parametrize(
    ("refusal", "remaining", "waits"),
    [
        ("gh: API rate limit exceeded for installation ID 1. (HTTP 403)", 0, "3601s"),
        ("gh: You have exceeded a secondary rate limit. (HTTP 403)", 4999, "60s"),
    ],
    ids=["primary", "secondary"],
)
def test_watch_waits_as_github_asks_after_a_rate_limit_and_never_past_its_timeout(
    tmp_path: Path, refusal: str, remaining: int, waits: str
) -> None:
    limits = {"resources": {"core": {"remaining": remaining, "reset": NOW + 3600}}}
    limited = phases({"shown": NEW, "runs": {NEW: GREEN}}, limited={"/pulls/": refusal}, limits=limits)

    status, out, calls = watched(tmp_path, limited, "-i", "0", "--timeout", "10s")

    assert status == UNKNOWN_EXIT
    assert sum(1 for call in calls if "/pulls/" in call[-1]) == 1
    assert last_line(out).endswith(f"would run out in the {waits} before it could read again")


@pytest.mark.parametrize("part", ["/check-runs", "/git/ref/heads/", "headRefName"], ids=["paged", "single", "pull-request"])
def test_watch_reads_again_after_github_answered_with_json_cut_short(tmp_path: Path, part: str) -> None:
    cut = phases({"shown": NEW, "runs": {NEW: GREEN}}, cut={part: 1})

    status, out, _ = watched(tmp_path, cut, "-i", "0")

    assert status == 0
    assert f"checks-watch: passed on {NEW}" in out
    assert "answered with JSON that was cut short" in out


def test_watch_reads_again_after_github_answered_with_json_of_another_shape(tmp_path: Path) -> None:
    null = phases({"shown": NEW, "runs": {NEW: GREEN}}, null={"/pulls/": 1})

    status, out, _ = watched(tmp_path, null, "-i", "0")

    assert status == 0
    assert "answered with NoneType, not the dict it sends" in out


def test_watch_keeps_a_confirmed_failure_when_the_failed_jobs_log_cannot_be_read(tmp_path: Path) -> None:
    unreadable_log = phases({"shown": NEW, "runs": {NEW: RED}}, log_fails=True)

    status, out, _ = watched(tmp_path, unreadable_log, "-i", "0", "--timeout", "30s")

    assert status == 1
    assert f"checks-watch: failed on {NEW}" in out
    assert "slow: failure https://example.invalid/slow\n  Its log could not be read: gh run view failed: " in out


def test_watch_does_not_read_again_what_github_refused(tmp_path: Path) -> None:
    refused = phases({"shown": NEW, "runs": {NEW: GREEN}}, refuse=["/pulls/"])

    status, out, calls = watched(tmp_path, refused, "-i", "0")

    assert status == UNKNOWN_EXIT
    assert "HTTP 403: Resource not accessible by integration" in last_line(out)
    assert sum(1 for call in calls if "/pulls/" in call[-1]) == 1


def test_watch_under_a_rate_limit_whose_reset_has_passed_keeps_waiting_instead_of_failing(tmp_path: Path) -> None:
    limits = {"resources": {"core": {"remaining": 0, "reset": NOW - 100}}}
    refusal = "gh: API rate limit exceeded for installation ID 1. (HTTP 403)"
    limited = phases({"shown": NEW, "runs": {NEW: GREEN}}, limited={"/pulls/": refusal}, limits=limits)

    status, out, calls = watched(tmp_path, limited, "-i", "0", "--timeout", "3s")

    assert status == UNKNOWN_EXIT
    assert sum(1 for call in calls if "/pulls/" in call[-1]) == READS_ONE_SECOND_APART_WITHIN_THREE
    assert "API rate limit exceeded" in last_line(out)


def watch_reading(monkeypatch: pytest.MonkeyPatch, answer: Callable[[list[str], float], subprocess.CompletedProcess[str]]) -> Watch:
    def gh(command: list[str], *, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
        return answer(command[1:], timeout)

    def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr(watch_module.subprocess, "run", gh)
    monkeypatch.setattr(watch_module.time, "sleep", no_wait)
    options = argparse.Namespace(timeout="24h", interval=0, required=False)
    return Watch(options, watch_module.time.monotonic() + 24 * 3600)


def answered(arguments: list[str], stdout: str = "", stderr: str = "", status: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh", *arguments], status, stdout, stderr)


def test_a_failed_jobs_log_that_never_arrives_leaves_the_red_verdict_and_half_the_time_for_the_final_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[float] = []

    def hung(arguments: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        waited.append(timeout)
        raise subprocess.TimeoutExpired(["gh", *arguments], timeout)

    reading = watch_reading(monkeypatch, hung)
    pull = Pull(5, "github.com", "owner/tester", "owner/tester", "t/run", str(PULL["url"]))

    shown = watch_module.failed_step_log(reading, pull, 12, watch_module.time.monotonic() + LOG_BUDGET_SECONDS)

    assert shown == [f"Its log could not be read: gh run view did not answer within {waited[0]:.0f}s"]
    assert waited[0] <= LOG_BUDGET_SECONDS


@pytest.mark.parametrize(
    ("read", "refusal", "waits"),
    [
        (["pr", "view", "5"], "API rate limit exceeded (HTTP 403)", 3601),
        (["api", "repos/owner/tester/pulls/5"], "API rate limit exceeded (HTTP 403)", 31),
        (["api", "repos/owner/tester/pulls/5"], "You have exceeded a secondary rate limit. (HTTP 403)", 60),
    ],
    ids=["graphql read waits for graphql", "rest read waits for core alone", "secondary limit waits as github asks"],
)
def test_a_rate_limited_read_waits_for_its_own_limit(
    monkeypatch: pytest.MonkeyPatch, read: list[str], refusal: str, waits: int
) -> None:
    now = 1_000_000.0
    limits = {"core": {"remaining": 0, "reset": now + 30}, "graphql": {"remaining": 0, "reset": now + 3600}}
    limits |= {"search": {"remaining": 0, "reset": now - 100}} if "secondary" in refusal else {}

    def limited(arguments: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        if arguments[-1] == "rate_limit":
            return answered(arguments, json.dumps({"resources": limits}))
        return answered(arguments, stderr=f"gh: {refusal}", status=1)

    reading = watch_reading(monkeypatch, limited)
    monkeypatch.setattr(watch_module.time, "time", lambda: now)
    with pytest.raises(GitHubReadError) as refused:
        reading.gh_once(*read)

    assert reading.rate_limit_wait(refused.value) == waits


def test_discovery_keeps_reading_through_more_failures_than_python_has_stack_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    failures = sys.getrecursionlimit() + 100
    calls: list[list[str]] = []

    def failing_then_found(arguments: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if len(calls) <= failures:
            return answered(arguments, stderr="gh: HTTP 502: Bad Gateway", status=1)
        return answered(arguments, json.dumps({"number": 5}))

    reading = watch_reading(monkeypatch, failing_then_found)

    assert reading.read_until_answered("pr", "view", "--json", "number") == {"number": 5}


def test_failed_jobs_logs_share_one_budget_and_the_red_verdict_stands_once_it_runs_out(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    asked: list[list[str]] = []

    def hung(arguments: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        asked.append(arguments)
        clock[0] += timeout
        raise subprocess.TimeoutExpired(["gh", *arguments], timeout)

    reading = watch_reading(monkeypatch, hung)
    monkeypatch.setattr(watch_module.time, "monotonic", lambda: clock[0])
    reading.deadline = clock[0] + 60
    pull = Pull(5, "github.com", "owner/tester", "owner/tester", "t/run", str(PULL["url"]))
    failed = tuple(
        watch_module.Check(name, finished=True, conclusion="failure", job=job) for name, job in (("fast", 11), ("slow", 12))
    )
    snap = watch_module.Snapshot(watch_module.Shown(NEW, "main"), watch_module.Required(), failed, combined_pending=False, queued=())

    status, lines = watch_module.result_lines(reading, pull, snap, "what it covers")

    assert status == 1
    assert lines[0] == f"checks-watch: failed on {NEW}"
    assert len(asked) == 1
    assert "  Its log was not read: the time for failed jobs' logs had run out." in lines
    assert reading.seconds_left() >= 60 / 2


def own_run(
    name: str = "CI", outcome: str | None = "success", *, event: str = "push", branch: str = "main", suite: int = 0
) -> dict[str, object]:
    return {
        "id": name,
        "name": name,
        "event": event,
        "head_branch": branch,
        "status": "completed" if outcome else "in_progress",
        "conclusion": outcome,
        "check_suite_id": suite,
        "html_url": f"https://example.invalid/runs/{name}",
    }


def landed(*own: dict[str, object], checks: list[dict[str, object]] | None = None, **extra: object) -> dict[str, object]:
    return {"shown": NEW, "runs": {NEW: checks or []}, "workflows": [{"workflow_runs": list(own)}], **extra}


def merge_watched(folder: Path, *states: dict[str, object], selector: str = NEW, **extra: object) -> tuple[int, str]:
    status, out, _ = watched(folder, phases(*states, **extra), selector, "--merged", "-i", "30", "--timeout", "10m")
    return status, out


def result_block(out: str) -> list[str]:
    lines = out.splitlines()
    return lines[next(index for index, line in enumerate(lines) if line.startswith("checks-watch: ")) :]


def test_a_merge_is_followed_to_its_end_and_a_pass_names_the_commit_and_the_branch(tmp_path: Path) -> None:
    status, out = merge_watched(tmp_path, landed(), landed(own_run(outcome=None), checks=RUNNING), landed(own_run(), checks=GREEN))

    assert (status, result_block(out)[0]) == (0, f"checks-watch: passed on {NEW}, main")
    assert f"No run of main's own has started on {NEW} yet." in out
    assert f"Still running on {NEW}: CI, slow." in out


def test_a_red_run_after_a_merge_is_a_failure_with_the_line_that_shows_why(tmp_path: Path) -> None:
    status, out = merge_watched(tmp_path, landed(own_run(outcome="failure"), checks=RED))

    assert (status, result_block(out)[0]) == (1, f"checks-watch: failed on {NEW}, main")
    assert f"  TESTER-MARKER {NEW}" in out


def test_a_merged_pull_request_leads_to_the_commit_its_merge_made_not_to_its_head(tmp_path: Path) -> None:
    merged = PULL | {"state": "MERGED", "mergeCommit": {"oid": NEW}, "baseRefName": "main"}

    status, out = merge_watched(tmp_path, landed(own_run(), checks=GREEN), selector="5", pull=merged)

    assert (status, result_block(out)[0]) == (0, f"checks-watch: passed on {NEW}, main")


def test_a_pull_request_that_is_not_merged_is_unknown_at_once(tmp_path: Path) -> None:
    still_open = PULL | {"state": "OPEN", "mergeCommit": None, "baseRefName": "main"}

    status, out = merge_watched(tmp_path, landed(), selector="5", pull=still_open)

    assert status == UNKNOWN_EXIT
    assert "is open, not merged" in last_line(out)
    assert seconds_passed(tmp_path) == 0


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(own_run(event="pull_request", branch="work/fix"), id="pull-request"),
        pytest.param(own_run(event="pull_request", branch="main"), id="fork-branch-of-the-same-name"),
        pytest.param(own_run(branch="work/fix"), id="push-to-another-branch"),
        pytest.param(own_run(event="schedule"), id="schedule"),
    ],
)
def test_a_commit_with_no_run_of_the_branchs_own_push_is_not_a_pass_and_is_not_waited_for_to_the_timeout(
    tmp_path: Path, other: dict[str, object]
) -> None:
    status, out = merge_watched(tmp_path, landed(other, checks=GREEN))

    assert status == UNKNOWN_EXIT
    assert "no run of main's own started on this commit in 5 minutes, which is not a pass" in last_line(out)
    assert seconds_passed(tmp_path) == RUN_STARTS_WITHIN


@pytest.mark.parametrize("branch", ["work/fix", "main"])
def test_a_failed_pull_request_run_does_not_make_the_branch_red_even_from_a_branch_of_its_name(tmp_path: Path, branch: str) -> None:
    elsewhere = own_run("PR CI", "failure", event="pull_request", branch=branch, suite=7)
    checks = [run("fast"), in_suite(run("slow", outcome="failure", job=12), 7)]

    status, out = merge_watched(tmp_path, landed(own_run(), elsewhere, checks=checks))

    assert (status, "slow" in out) == (0, False)


def test_a_run_cancelled_before_it_showed_a_check_is_unknown_though_every_check_shown_passed(tmp_path: Path) -> None:
    cancelled = own_run("CI", "cancelled", suite=8)

    status, out = merge_watched(tmp_path, landed(own_run("CodeQL"), cancelled, checks=GREEN, compared="behind", tip=NEWER))

    assert status == UNKNOWN_EXIT
    assert last_line(out).startswith(f"checks-watch: UNKNOWN on {NEW}, main: its run was cancelled before it could answer: CI.")
    assert f"main has moved on to {NEWER}" in last_line(out)
    assert last_line(out).endswith(f"watch.py {NEWER} -R github.com/owner/tester --merged")


def test_a_run_cancelled_by_hand_is_not_blamed_on_a_newer_merge(tmp_path: Path) -> None:
    stopped = [run("fast"), run("slow", outcome="cancelled", job=12), run("gate", outcome="failure", job=13)]

    status, out = merge_watched(tmp_path, landed(own_run(outcome="cancelled"), checks=stopped))

    assert (status, "No newer commit is on main" in last_line(out)) == (UNKNOWN_EXIT, True)


def test_a_failure_beside_a_cancelled_run_is_still_a_failure(tmp_path: Path) -> None:
    status, out = merge_watched(tmp_path, landed(own_run(outcome="failure"), own_run("Deploy", "cancelled", suite=8), checks=RED))

    assert status == 1
    assert "workflow run Deploy: cancelled https://example.invalid/runs/Deploy" in out


def test_a_run_that_failed_without_a_check_is_a_failure(tmp_path: Path) -> None:
    broken = own_run("Broken workflow", "startup_failure", suite=8)

    status, out = merge_watched(tmp_path, landed(own_run(), broken, checks=GREEN))

    assert (status, "workflow run Broken workflow: startup_failure" in out) == (1, True)


def test_a_newer_merge_during_the_reading_does_not_start_it_again_and_is_named(tmp_path: Path) -> None:
    ran = landed(own_run(), checks=GREEN)

    status, out, calls = watched(tmp_path, phases(ran, ran | {"compared": "behind", "tip": NEWER}), NEW, "--merged")

    assert (status, sum("/compare/" in call[-1] for call in calls)) == (0, READS_BEFORE_AN_ANSWER)
    assert f"main has moved on to {NEWER}" in last_line(out)


def test_a_pass_says_so_when_the_branch_has_moved_on(tmp_path: Path) -> None:
    status, out = merge_watched(tmp_path, landed(own_run(), checks=GREEN, compared="behind", tip=NEWER))

    assert (status, f"main has moved on to {NEWER}" in last_line(out)) == (0, True)


@pytest.mark.parametrize("compared", ["ahead", "diverged"])
def test_a_commit_that_is_not_on_the_branch_is_unknown_at_once_though_its_checks_passed(tmp_path: Path, compared: str) -> None:
    status, out = merge_watched(tmp_path, landed(own_run(), checks=GREEN, compared=compared, tip=OLD))

    assert status == UNKNOWN_EXIT
    assert last_line(out) == f"checks-watch: UNKNOWN on {NEW}, main: this commit is not on main, which is at {OLD}"


def test_a_run_that_turns_red_while_the_answer_is_checked_is_not_reported_as_a_pass(tmp_path: Path) -> None:
    status, _ = merge_watched(tmp_path, landed(own_run(), checks=GREEN), landed(own_run(outcome="failure"), checks=RED))

    assert status == 1


def test_a_failed_jobs_log_ends_at_its_error_and_leaves_out_the_inspectors_advice(tmp_path: Path) -> None:
    printed = [
        "app.py:1:1: Unused import [F401]",
        "1 finding",
        "advisory: 90 grammar or style notes, never blocking:",
        *(f"docs.md:{line}:1: Long sentence [GrazieStyle]" for line in range(90)),
        "##[error]Process completed with exit code 1.",
        *(f"[command]git config --unset {line}" for line in range(40)),
    ]
    log = "".join(f"slow\tUNKNOWN STEP\t2026-12-29T04:18:38.1Z {line}\n" for line in printed)

    _, out, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: RED}}, log=log), "-i", "0")

    shown = [line.strip() for line in out.splitlines() if line.startswith("  ")]
    assert shown == ["End of its failed step's log:", *printed[:2], "##[error]Process completed with exit code 1."]

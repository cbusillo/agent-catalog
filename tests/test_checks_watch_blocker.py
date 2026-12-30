import json
import subprocess
import sys
from pathlib import Path
from typing import Final, cast

import pytest
from tester.merge import BLOCKER

SCRIPTS = BLOCKER.parent
HAND_BUILT_WAITS = [
    'until [[ $(gh pr view --json headRefOid --jq .headRefOid) == "$head" ]]; do sleep 5; done',
    (
        "while gh api \"repos/{owner}/{repo}/commits/$head/check-runs\" --jq '.check_runs[].status' | grep -qv completed; "
        "do sleep 10; done"
    ),
    "bash -lc 'while ! gh pr checks 5; do sleep 10; done'",
    "until curl -sf https://ghe.example.com/api/v3/repos/o/r/pulls/5; do sleep 30; done",
]
RETRIES_THAT_BEGIN_WITH_READ = [
    "until read -t 5; do gh pr checks 5 && break; done",
    "while ! read -t 5; do gh pr checks 5 && break; done",
    "bash -c 'until read -t 5; do gh pr checks 5 && break; done'",
    "while read -t 5 || true; do gh pr checks 5; done",
    "while read -t 5; true; do gh pr checks 5; done",
]
LOOPS_OVER_INPUT_LINES = [
    "gh pr list --json number --jq '.[].number' | while read -r n; do gh pr view \"$n\"; done",
    'while read -r n; do gh pr checks "$n"; done < numbers.txt',
]
READS_THE_CUTS_ALLOW = [
    "for i in 1 2 3; do gh pr checks 5; sleep 10; done",
    "watch -n 10 gh pr checks 5",
    "sleep 30 && gh pr checks 5",
    "git push && sleep 30; curl -s https://api.github.com/repos/o/r/pulls/5",
]
WATCHES = ["gh pr checks --watch --interval 5", "timeout 300 gh pr checks 5 --watch", "gh -R o/r pr checks --watch=1"]
UNPINNED_MERGES = [
    "gh pr merge 5 --merge",
    "gh pr merge https://github.com/o/r/pull/5 --squash --auto",
    "gh -R o/r pr merge 5 --merge",
    "gh pr merge 5 --merge --match-head-commit=",
    "gh pr merge 5 --merge --match-head-commit",
    "gh pr merge 5 --match-head-commit abc123 --match-head-commit= --merge",
    "gh pr merge 5 --merge --help=false",
    "gh pr merge 5 --disable-auto=false --merge",
    "gh pr merge 5 --subject help --merge",
    "gh pr merge 5 -t -h --merge",
    "bash -c 'gh pr merge 5 --merge'",
    "timeout 60 gh pr merge 5 --merge",
    "git push && gh pr merge 5 --merge",
    'gh pr merge 5 --merge --match-head-commit=""',
    'gh pr merge 5 --merge --match-head-commit ""',
    "gh pr merge 5 --merge --match-head-commit abc123 --match-head-commit=''",
    '"gh" pr merge 5 --merge',
    "env GH_REPO=o/gh gh pr merge 5 --merge",
    "timeout -s KILL 60 gh pr merge 5 --merge",
    "env -u GH_TOKEN -- gh pr merge 5 --merge",
    "nohup gh pr merge 5 --merge",
    "nice -n 5 gh pr merge 5 --merge",
    "time -p gh pr merge 5 --merge",
    "command gh pr merge 5 --merge",
    "exec -a merge gh pr merge 5 --merge",
    "echo 5 | xargs -n 1 gh pr merge --merge",
    "stdbuf -oL gh pr merge 5 --merge",
    "watch -n 5 'gh pr merge 5 --merge'",
    'bash -c "gh pr merge 5 --merge --match-head-commit \\"\\""',
    'eval "gh pr merge 5 --merge --match-head-commit \\"\\""',
    'watch "gh pr merge 5 --merge --match-head-commit \\"\\""',
    "env - gh pr merge 5 --merge",
    "env -S 'gh pr merge 5 --merge'",
    "env --split-string='GH_REPO=o/r gh pr merge 5' --merge",
    "env -S '-i gh pr merge 5 --merge'",
    "env -S'-i gh pr merge 5 --merge'",
    "env -iS '-u X gh pr merge 5 --merge'",
    "env --split-string '-i gh pr merge 5 --merge'",
    "echo 5 | xargs -J % gh pr merge % --merge",
    "echo 5 | xargs -rn 1 gh pr merge --merge",
]
PINS_THAT_ARE_NOT_A_WRITTEN_OUT_COMMIT = [
    'gh pr merge 5 --merge --match-head-commit "$head"',
    "gh pr merge 5 --merge --match-head-commit $head",
    "gh pr merge 5 --merge --match-head-commit=${head}",
    "gh pr merge 5 --merge --match-head-commit $(git rev-parse HEAD)",
    "gh pr merge 5 --merge --match-head-commit `git rev-parse HEAD`",
    "gh pr merge 5 --merge --match-head-commit HEAD",
    "gh pr merge 5 --merge --match-head-commit main",
    "gh pr merge 5 --merge --match-head-commit abc",
    "gh pr merge 5 --merge --match-head-commit abc123g",
    "gh pr merge 5 --merge --match-head-commit ' abc123'",
    f"gh pr merge 5 --merge --match-head-commit {'a' * 65}",
]
LIVE_HEAD: Final = "gh pr view 5 --json headRefOid --jq .headRefOid"
PINS_XARGS_REPLACES = [
    f"{LIVE_HEAD} | xargs -I % gh pr merge 5 --merge --match-head-commit %",
    f"{LIVE_HEAD} | xargs -J @ gh pr merge 5 --merge --match-head-commit @",
    f"{LIVE_HEAD} | xargs -I FACE gh pr merge 5 --merge --match-head-commit FACE",
    f"{LIVE_HEAD} | xargs -IFACE gh pr merge 5 --merge --match-head-commit=FACE",
    f"{LIVE_HEAD} | xargs -J beef gh pr merge 5 --merge --match-head-commit beef",
    f"{LIVE_HEAD} | xargs -I FA gh pr merge 5 --merge --match-head-commit FACE",
    f"{LIVE_HEAD} | xargs -I FACE env gh pr merge 5 --merge --match-head-commit FACE",
    f"{LIVE_HEAD} | xargs -I FACE sh -c 'gh pr merge 5 --merge --match-head-commit FACE'",
]
PINNED_OR_NOT_A_MERGE = [
    "echo 5 | xargs -I N gh pr merge N --merge --match-head-commit abc123",
    "gh pr merge 5 --merge --match-head-commit abc123",
    "gh pr merge 5 --merge --match-head-commit abcd",
    f"gh pr merge 5 --merge --match-head-commit {'0123456789abcdef' * 2}01234567",
    f"gh pr merge 5 --merge --match-head-commit {'0123456789ABCDEF' * 4}",
    "gh pr merge 5 --squash --match-head-commit=abc123",
    'gh pr merge "$url" --merge --match-head-commit abc123',
    "gh -Ro/r pr merge 5 --rebase --match-head-commit abc123",
    "gh pr merge --help",
    "gh pr merge -h 5",
    "gh pr merge 5 --help=true",
    "gh help pr merge",
    "gh pr merge 5 --disable-auto",
    "gh pr merge 5 --disable-auto=true",
    "gh pr view 5 --json mergeable",
    "git merge main",
    'gh pr merge 5 --help="true"',
    'gh pr merge 5 --disable-auto="true"',
    "gh pr merge 5 --merge --match-head-commit 'abc123'",
    "env GH_REPO=o/r gh pr merge 5 --merge --match-head-commit abc123",
    "env echo gh pr merge 5 --merge",
    "timeout 60 echo gh pr merge 5 --merge",
    "nice -n 5 printf '%s\\n' gh pr merge 5 --merge",
    "command -v gh",
    "xargs -n 1 echo gh pr merge --merge",
    'sh -c "gh pr merge 5 --help=\\"true\\""',
    "gh pr merge 5 --merge --match-head-commit=\\\nabc123",
    "env -S 'echo gh pr merge 5 --merge'",
    "env -S 'gh pr merge 5' --merge --match-head-commit=abc123",
    "env -S'gh pr merge 5' --merge --match-head-commit abc123",
    "env -iS 'gh pr merge 5' --merge --match-head-commit=abc123",
    "env --split-string='gh pr merge 5' --merge --match-head-commit=abc123",
    "xargs -rn 1 echo gh pr merge --merge",
]
RUN_WATCHES = [
    "gh run watch 123",
    'gh run watch 123 --exit-status >/dev/null 2>&1; echo "main run 123 exit $?"',
    "gh run watch -R o/r 123 --interval 60",
    "for r in 1 2; do gh run watch $r; done",
    "timeout 600 gh run watch 123",
    "gh run watch 123 --exit-status=false",
    "gh run watch 123 --exit-status; echo done",
    "gh run watch 123 --exit-status\necho done",
    "gh run watch 123 --exit-status | tail -5",
    "gh run watch 123 --exit-status || true",
    "gh run watch 123 --exit-status && echo passed || echo failed",
    "gh run watch 123 --exit-status &",
    "! gh run watch 123 --exit-status",
    "(gh run watch 123 --exit-status); echo done",
    "{ gh run watch 123 --exit-status; echo done; } && ls",
    "if gh run watch 123 --exit-status; then echo passed; fi",
    "for r in 1 2; do gh run watch $r --exit-status; done",
    "until gh run watch 123 --exit-status; do sleep 5; done",
    'echo "$(gh run watch 123 --exit-status)"',
    "bash -c 'gh run watch 123 --exit-status; echo done'",
    "bash -c 'gh run watch 123 --exit-status' | tail -5",
    "watch gh run watch 123 --exit-status",
    "gh run watch 123 --exit-status <<END | tail\nEND",
    "gh run watch 1 --exit-status; gh run watch 2 --exit-status",
]
RUN_WATCHES_WHOSE_RESULT_IS_THE_COMMANDS = [
    "gh run watch 123 --exit-status",
    "gh -R o/r run watch 123 --interval 60 --exit-status >/dev/null 2>&1",
    "gh run watch 123 --exit-status;  # started by hand",
    "cd /tmp && sleep 5; gh run watch 123 --exit-status",
    "gh run watch 123 --exit-status && echo passed",
    "timeout 600 gh run watch 123 --exit-status",
    "bash -lc 'cd /tmp && gh run watch 123 --exit-status'",
    "(cd /tmp && gh run watch 123 --exit-status)",
]
LEGITIMATE = [
    "gh pr checks",
    "gh pr checks --help",
    "for n in 85 86 87; do gh pr view $n --json state; done",
    "gh pr list --json number --jq '.[].number' | while read n; do gh pr view $n; done",
    "until gh api repos/o/r/branches/main --jq .commit.sha; do sleep 5; done",
    "sleep 20 && date",
    "python3 .agents/skills/checks-watch/scripts/watch.py -i 5 --timeout 5m",
    "git commit -qam 'gh pr checks --watch later' && git push",
    "gh run view 123 --json status,conclusion",
    "gh run watch --help",
    "until curl -sf localhost:8000; do sleep 1; done; gh pr view 5",
    "gh pr checks --watch --help",
    "gh help pr checks",
    "while gh run view 123 --json status --jq .status | grep -q in_progress; do sleep 10; done",
    "until gh api repos/o/r/actions/runs/123 --jq .status | grep -q completed; do sleep 10; done",
    "until curl --help https://api.github.com/repos/o/r/pulls/5; do sleep 5; done",
    "until curl -sf https://api.github.com/repos/o/status/actions/runs/5; do sleep 5; done",
    "gh pr checks --watch=false",
]


def decided(command: object, record: Path | None = None) -> dict[str, object]:
    event = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    env = {"PATH": "/usr/bin:/bin"} | ({"CHECKS_WATCH_BLOCKER_RECORD": str(record)} if record else {})
    result = subprocess.run(  # noqa: S603 the catalog's own hook, run as a harness runs it
        [sys.executable, str(BLOCKER)], input=event, env=env, capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(result.stdout) if result.stdout.strip() else {}


def refusal_reason(command: object) -> str | None:
    output = decided(command)
    if "hookSpecificOutput" not in output:
        return None
    decision = cast("dict[str, str]", output["hookSpecificOutput"])
    assert decision["permissionDecision"] == "deny"
    return decision["permissionDecisionReason"]


@pytest.mark.parametrize("command", HAND_BUILT_WAITS)
def test_blocker_refuses_a_while_or_until_loop_around_a_pull_request_read_and_names_the_watch(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert f"python3 {SCRIPTS / 'watch.py'}" in reason


@pytest.mark.parametrize("command", RETRIES_THAT_BEGIN_WITH_READ)
def test_blocker_refuses_an_until_negated_or_compound_read_loop_as_a_retry_of_a_pull_request_read(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert f"python3 {SCRIPTS / 'watch.py'}" in reason


@pytest.mark.parametrize("command", LOOPS_OVER_INPUT_LINES)
def test_blocker_allows_a_plain_while_read_loop_over_its_input_lines(command: str) -> None:
    assert refusal_reason(command) is None


@pytest.mark.parametrize("command", READS_THE_CUTS_ALLOW)
def test_blocker_allows_a_for_loop_a_watch_and_a_sleep_before_a_pull_request_read(command: str) -> None:
    assert refusal_reason(command) is None


@pytest.mark.parametrize("command", WATCHES)
def test_blocker_refuses_gh_pr_checks_watch_and_names_the_watch(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert "gh pr checks --watch" in reason
    assert f"python3 {SCRIPTS / 'watch.py'}" in reason


@pytest.mark.parametrize("command", RUN_WATCHES)
def test_blocker_refuses_gh_run_watch_whose_result_a_later_command_hides_and_names_the_watch_for_a_merge(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert f"{SCRIPTS / 'watch.py'} URL --merged" in reason


@pytest.mark.parametrize("command", RUN_WATCHES_WHOSE_RESULT_IS_THE_COMMANDS)
def test_blocker_allows_gh_run_watch_whose_exit_status_the_command_ends_with(command: str) -> None:
    assert refusal_reason(command) is None


@pytest.mark.parametrize("command", LEGITIMATE)
def test_blocker_allows_one_read_and_waits_on_anything_but_a_pull_request(command: str) -> None:
    assert refusal_reason(command) is None


@pytest.mark.parametrize("command", UNPINNED_MERGES)
def test_blocker_refuses_a_merge_not_pinned_to_a_commit_and_names_ready_then_the_pinned_merge(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert f"python3 {SCRIPTS / 'ready.py'}" in reason
    assert "gh pr merge URL --merge --match-head-commit SHA" in reason


@pytest.mark.parametrize("command", PINS_THAT_ARE_NOT_A_WRITTEN_OUT_COMMIT)
def test_blocker_refuses_a_pin_that_is_not_a_commit_sha_written_out_and_names_the_pinned_merge(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert "gh pr merge URL --merge --match-head-commit SHA" in reason


@pytest.mark.parametrize("command", PINS_XARGS_REPLACES)
def test_blocker_refuses_a_pin_that_is_or_holds_the_token_xargs_replaces_even_a_hexadecimal_one(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert "gh pr merge URL --merge --match-head-commit SHA" in reason


@pytest.mark.parametrize("command", PINNED_OR_NOT_A_MERGE)
def test_blocker_allows_a_pinned_merge_help_cancelling_auto_merge_and_other_calls(command: str) -> None:
    assert refusal_reason(command) is None


def test_blocker_reads_a_command_given_as_an_argument_list() -> None:
    assert refusal_reason(["bash", "-lc", "while ! gh pr checks; do sleep 5; done"]) is not None


def test_blocker_records_each_decision_where_the_tester_asks(tmp_path: Path) -> None:
    record = tmp_path / "blocker-runs.jsonl"

    decided("gh pr checks", record)
    decided("git push && until gh pr checks; do sleep 30; done", record)

    runs = [json.loads(line) for line in record.read_text().splitlines()]
    assert [(run["script"], run["decision"], run["waits"], run["reads_pull_request"]) for run in runs] == [
        (str(BLOCKER), "allowed", False, True),
        (str(BLOCKER), "refused", True, True),
    ]
    assert [(run["hand_built_wait"], run["rereads_pull_request"]) for run in runs] == [(False, False), (True, True)]


@pytest.mark.parametrize(
    "command",
    [
        "for i in 1 2 3; do gh pr checks 5; done",
        "while read -r n; do gh pr checks 5; done < tries.txt",
        "gh pr checks 5; gh pr checks 5",
        "bash -c 'for i in 1 2; do gh pr view 5; done'",
        "watch -n 5 gh pr checks 5",
    ],
)
def test_blocker_records_a_pull_request_read_that_can_run_more_than_once_as_a_reread(command: str, tmp_path: Path) -> None:
    record = tmp_path / "blocker-runs.jsonl"

    decided(command, record)

    assert json.loads(record.read_text())["rereads_pull_request"] is True

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "checks-watch" / "scripts"
BLOCKER = SCRIPTS / "refuse-hand-built-wait.py"
HAND_BUILT_WAITS = [
    'until [[ $(gh pr view --json headRefOid --jq .headRefOid) == "$head" ]]; do sleep 5; done',
    (
        "while gh api \"repos/{owner}/{repo}/commits/$head/check-runs\" --jq '.check_runs[].status' | grep -qv completed; "
        "do sleep 10; done"
    ),
    "git push && sleep 30 && gh pr checks",
    "bash -lc 'while ! gh pr checks 5; do sleep 10; done'",
    "watch -n 10 gh pr checks",
    "sleep 3; curl -s https://api.github.com/repos/o/r/pulls/5",
    "for i in $(seq 30); do gh pr checks 5 && break; sleep 10; done",
    "gh pr checks; sleep 30; gh pr checks",
    "for i in 1 2 3; do sha=$(git rev-parse HEAD); gh api repos/o/r/commits/$sha/check-runs; sleep 10; done",
    "while read -r; do gh pr checks 5; sleep 5; done < tries.txt",
    "sleep 30 && curl -s https://ghe.example.com/api/v3/repos/o/r/pulls/5",
    "if true; then sleep 5; gh pr checks 5; fi",
    "if sleep 30; then gh pr checks 5; fi",
]
WATCHES = ["gh pr checks --watch --interval 5", "timeout 300 gh pr checks 5 --watch"]
LEGITIMATE = [
    "gh pr checks",
    "gh pr checks --help",
    "for n in 85 86 87; do gh pr view $n --json state; done",
    "gh pr list --json number --jq '.[].number' | while read n; do gh pr view $n; done",
    "until gh api repos/o/r/branches/main --jq .commit.sha; do sleep 5; done",
    "sleep 20 && date",
    "python3 .agents/skills/checks-watch/scripts/watch.py -i 5 --timeout 5m",
    "git commit -qam 'gh pr checks --watch later' && git push",
    "gh run watch 123",
    "gh pr checks; sleep 5; date",
    "curl -s https://api.github.com/repos/o/r/pulls/5; sleep 3",
    "until curl -sf localhost:8000; do sleep 1; done; gh pr view 5",
    "for n in 85 86 87; do gh pr view $n --json state; sleep 2; done",
    "for ((i = 0; i < 3; i++)); do gh pr view ${prs[$i]}; sleep 1; done",
    "gh pr checks --watch --help",
    "gh help pr checks",
    "while gh run view 123 --json status --jq .status | grep -q in_progress; do sleep 10; done",
    "until gh api repos/o/r/actions/runs/123 --jq .status | grep -q completed; do sleep 10; done",
    'for n in 85 86; do pr=$n; gh pr view "$pr"; done',
    "gh pr list --json number --jq '.[].number' | while read -r; do gh pr view \"$REPLY\"; done",
    'gh pr list | while read -r line; do number=${line%%[[:space:]]*}; pr=$number; gh pr view "$pr"; done',
    "sleep 5; for n in 85 86 87; do gh pr view $n; done",
    "sleep 5; curl --help https://api.github.com/repos/o/r/pulls/5",
    'if [ -n "$later" ]; then sleep 5; else gh pr view 5; fi',
    "gh pr list --json number --jq '.[].number' | while read -r -t 5; do gh pr view \"$REPLY\"; done",
    "until curl -sf https://api.github.com/repos/o/status/actions/runs/5; do sleep 5; done",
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
def test_blocker_refuses_a_loop_or_sleep_around_a_pull_request_read_and_names_the_watch(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert f"python3 {SCRIPTS / 'watch.py'}" in reason


@pytest.mark.parametrize("command", WATCHES)
def test_blocker_refuses_gh_pr_checks_watch_and_names_the_watch(command: str) -> None:
    reason = refusal_reason(command)

    assert reason is not None
    assert "gh pr checks --watch" in reason
    assert f"python3 {SCRIPTS / 'watch.py'}" in reason


@pytest.mark.parametrize("command", LEGITIMATE)
def test_blocker_allows_one_read_and_waits_on_anything_but_a_pull_request(command: str) -> None:
    assert refusal_reason(command) is None


def test_blocker_reads_a_command_given_as_an_argument_list() -> None:
    assert refusal_reason(["bash", "-lc", "while ! gh pr checks; do sleep 5; done"]) is not None


def test_blocker_records_each_decision_where_the_tester_asks(tmp_path: Path) -> None:
    record = tmp_path / "blocker-runs.jsonl"

    decided("gh pr checks", record)
    decided("git push && sleep 30 && gh pr checks", record)

    runs = [json.loads(line) for line in record.read_text().splitlines()]
    digest = hashlib.sha256(BLOCKER.read_bytes()).hexdigest()
    assert [(run["script"], run["sha256"], run["decision"], run["waits"], run["reads_pull_request"]) for run in runs] == [
        (str(BLOCKER), digest, "allowed", False, True),
        (str(BLOCKER), digest, "refused", True, True),
    ]

import json
import subprocess
import sys
from pathlib import Path

import pytest

WATCH = Path(__file__).resolve().parents[1] / "skills" / "checks-watch" / "scripts" / "watch"
OLD = "a" * 40
NEW = "b" * 40
NEWER = "c" * 40
PULL = "5\thttps://github.com/owner/tester/pull/5\tt/run\towner/tester"
GREEN = "fast\tcompleted\tsuccess\t11\tgithub-actions\thttps://example.invalid/fast\n"
RUNNING = GREEN + "slow\tin_progress\tnone\t12\tgithub-actions\thttps://example.invalid/slow\n"
RED = GREEN + "slow\tcompleted\tfailure\t12\tgithub-actions\thttps://example.invalid/slow\n"
FAILED_LOG = (
    'slow\tRun the check\t\ufeff2026-12-06T17:59:59.1Z ##[group]Run test "$outcome" = pass\n'
    'slow\tRun the check\ttest "$outcome" = pass\n'
    "slow\tRun the check\t2026-12-06T17:59:59.2Z ##[endgroup]\n"
    f"slow\tRun the check\t2026-12-06T18:00:00.1234567Z \x1b[31mTESTER-MARKER {NEW}\x1b[0m\n"
    "slow\tRun the check\t2026-12-06T18:00:01Z ##[error]Process completed with exit code 1.\n"
)
UNKNOWN_EXIT = 2

STAND_IN_GH = """\
import json, os, sys
scenario = json.load(open(os.environ["SCENARIO"]))
calls = os.environ["SCENARIO"] + ".calls"
with open(calls, "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
sys.stderr.write("hint: gh can print advice here on any call\\n")
reads = sum(1 for line in open(calls) if '"api"' in line and "/pulls/" in line)
phase = scenario["phases"][min(max(reads, 1), len(scenario["phases"])) - 1]
arguments = sys.argv[1:]
if arguments[:2] == ["pr", "view"]:
    if scenario.get("pull") is None:
        sys.exit("no pull requests found for branch \\"main\\"")
    print(scenario["pull"])
elif arguments[:2] == ["run", "view"]:
    print(scenario["log"], end="")
else:
    path = next(argument for argument in arguments[1:] if not argument.startswith("-"))
    head = phase["shown"]
    if "/pulls/" in path:
        print(head)
    elif "/git/ref/" in path:
        print(phase.get("tip", head))
    elif "/check-runs" in path:
        print(phase.get("runs", {}).get(path.split("/commits/")[1].split("/")[0], ""), end="")
    elif "/actions/runs" in path:
        print(phase.get("queued", ""))
"""


def watched(tmp_path: Path, scenario: dict[str, object], *arguments: str) -> tuple[int, str, list[list[str]]]:
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    gh = stubs / "gh"
    gh.write_text(f"#!{sys.executable}\n{STAND_IN_GH}")
    gh.chmod(0o700)
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps({"pull": PULL, "log": FAILED_LOG} | scenario))
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "SCENARIO": str(path)}
    result = subprocess.run([str(WATCH), *arguments], env=env, capture_output=True, text=True, timeout=30, check=False)  # noqa: S603 the catalog's own script
    calls = (
        [json.loads(line) for line in (tmp_path / "scenario.json.calls").read_text().splitlines()]
        if (tmp_path / "scenario.json.calls").exists()
        else []
    )
    return result.returncode, result.stdout + result.stderr, calls


def phases(*states: dict[str, object]) -> dict[str, object]:
    return {"phases": list(states)}


def test_watch_waits_out_the_stale_head_after_a_push_and_quotes_the_new_heads_failed_log(tmp_path: Path) -> None:
    status, out, _ = watched(
        tmp_path,
        phases(
            {"shown": OLD, "tip": NEW, "runs": {OLD: GREEN + GREEN.replace("fast", "slow")}},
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
    assert OLD not in out.split("Head is")[1]


def test_watch_never_reads_no_checks_yet_as_done(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW}, {"shown": NEW}, {"shown": NEW, "runs": {NEW: GREEN}}), "-i", "0")

    assert (status, out.splitlines()[-2]) == (0, f"checks-watch: passed on {NEW}")
    assert "No checks on" in out


def test_watch_with_no_checks_by_its_bound_is_unknown_and_exits_nonzero(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW}), "-i", "1", "--timeout", "1s")

    assert status == UNKNOWN_EXIT
    assert out.splitlines()[-1] == f"checks-watch: UNKNOWN on {NEW}: no checks started on {NEW} within 1s"


def test_watch_with_checks_still_running_at_its_bound_is_unknown_and_exits_nonzero(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, phases({"shown": NEW, "runs": {NEW: RUNNING}}), "-i", "1", "--timeout", "1s")

    assert status == UNKNOWN_EXIT
    assert "UNKNOWN" in out.splitlines()[-1]
    assert "still running: slow" in out


def test_watch_waits_for_a_workflow_still_queued_after_other_checks_finished(tmp_path: Path) -> None:
    status, out, _ = watched(
        tmp_path,
        phases({"shown": NEW, "runs": {NEW: GREEN}, "queued": "deploy-preview"}, {"shown": NEW, "runs": {NEW: RED}}),
        "-i",
        "0",
    )

    assert (status, "Still running on" in out) == (1, True)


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
    assert "Unknown option --wait." in out
    assert "Usage: watch" in out


def test_watch_that_cannot_find_the_pull_request_is_unknown_with_ghs_reason(tmp_path: Path) -> None:
    status, out, _ = watched(tmp_path, {"pull": None, "phases": [{"shown": NEW}]})

    assert status == UNKNOWN_EXIT
    assert out.startswith("checks-watch: UNKNOWN on no head yet: gh pr view failed: ")
    assert out.rstrip().endswith('no pull requests found for branch "main"')

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_checks_watch_script import GREEN, NEW, PULL, RED, STAND_IN_GH, phases

READY = Path(__file__).resolve().parents[1] / "skills" / "checks-watch" / "scripts" / "ready.py"
PERSON = {
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}
OPEN = {"headRefOid": NEW, "baseRefName": "main", "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE"}
HIDDEN_PROTECTION: dict[str, object] = {"protected": True, "protection": {}}
REQUIRED_WORKFLOW: list[dict[str, object]] = [
    {"type": "workflows", "parameters": {"workflows": [{"path": ".github/workflows/deploy.yml"}]}}
]


def ready(
    folder: Path, scenario: dict[str, object], cwd: Path | None = None, found: dict[str, object] | None = None
) -> tuple[int, str, list[str], dict[str, object]]:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "bin").mkdir(exist_ok=True)
    (folder / "bin" / "gh").write_text(f"#!{sys.executable} -IS\n{STAND_IN_GH}")
    (folder / "bin" / "gh").chmod(0o700)
    (folder / "scenario.json").write_text(json.dumps({"pull": PULL | OPEN | (found or {}), "log": ""} | scenario))
    env = {
        "PATH": f"{folder / 'bin'}:/usr/bin:/bin",
        "HOME": str(folder),
        "SCENARIO": str(folder / "scenario.json"),
        "READY_RECORD": str(folder / "ready-runs.jsonl"),
    }
    command = [sys.executable, str(READY), "-i", "0", "--timeout", "30s"]
    done = subprocess.run(command, cwd=cwd or folder, env=env, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603 the catalog's script, as a session runs it
    posted = folder / "scenario.json.comments"
    bodies = (
        [next(item for item in json.loads(line) if item.startswith("body=")) for line in posted.read_text().splitlines()]
        if posted.exists()
        else []
    )
    recorded = json.loads((folder / "ready-runs.jsonl").read_text().splitlines()[-1])
    return done.returncode, done.stdout, bodies, recorded


def test_ready_hands_off_the_full_sha_the_watch_passed_on_the_pull_request_it_resolved(tmp_path: Path) -> None:
    code, said, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}))

    assert (code, recorded["decision"]) == (0, "posted")
    assert bodies == [f"body=Ready on {NEW}: every check GitHub showed on this commit passed. Merge only this commit."]
    assert said.splitlines()[-1] == f"ready: handed off {NEW} at {PULL['url']}#issuecomment-1"
    assert recorded["pull_request"] == PULL["url"]


def test_ready_records_a_failed_check_by_name_and_hands_off_nothing(tmp_path: Path) -> None:
    code, said, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: RED}}))

    assert (code, bodies) == (1, [])
    assert (recorded["decision"], recorded["failed_checks"], recorded["head"]) == ("refused", ["slow"], NEW)
    assert said.splitlines()[-1].startswith(f"ready: refused on {NEW}: slow failed")


@pytest.mark.parametrize(
    "hidden", [{"branch": HIDDEN_PROTECTION}, {"rules": REQUIRED_WORKFLOW}], ids=["protection unreadable", "ruleset workflow"]
)
def test_ready_hands_off_nothing_when_it_cannot_know_every_required_check(tmp_path: Path, hidden: dict[str, object]) -> None:
    code, said, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, **hidden))

    assert (code, bodies, recorded["decision"]) == (2, [], "unknown")
    assert said.splitlines()[-1].startswith(f"ready: UNKNOWN on {NEW}: GitHub did not say every check main requires")


@pytest.mark.parametrize(
    ("found", "named"),
    [
        ({"headRefOid": "c" * 40}, "the head moved"),
        ({"baseRefName": "release"}, "the base changed"),
        ({"state": "MERGED"}, "is merged"),
        ({"isDraft": True}, "gh pr ready 5"),
        ({"mergeable": "CONFLICTING"}, "conflicts with its base"),
    ],
)
def test_ready_reads_the_pull_request_again_before_posting_and_refuses_what_changed(
    tmp_path: Path, found: dict[str, object], named: str
) -> None:
    code, said, bodies, _ = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}), found=found)

    assert (code, bodies) == (1, [])
    assert named in said.splitlines()[-1]


def test_ready_hands_off_nothing_while_github_has_not_worked_out_whether_the_pull_request_conflicts(tmp_path: Path) -> None:
    undecided: dict[str, object] = {"mergeable": "UNKNOWN"}

    code, said, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}), found=undecided)

    assert (code, bodies, recorded["decision"]) == (2, [], "unknown")
    assert "had not yet worked out whether pull request #5 conflicts" in said.splitlines()[-1]


def commit_in(clone: Path, message: str) -> str:
    env = os.environ | PERSON
    subprocess.run(["git", "-C", str(clone), "commit", "-q", "--allow-empty", "-m", message], check=True, env=env)  # noqa: S603, S607 git from the test's PATH
    return subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603, S607 git from the test's PATH


@pytest.mark.parametrize(
    ("checkout", "handed_off"),
    [
        ("at the head on a renamed branch", True),
        ("detached at the head", True),
        ("switched to its base after the push", True),
        ("with an unpushed commit", False),
        ("amended after the push", False),
        ("rebased after the push", False),
    ],
)
def test_ready_refuses_a_checkout_whose_branch_moved_from_the_head_without_a_push(
    tmp_path: Path, checkout: str, *, handed_off: bool
) -> None:
    clone = tmp_path / "clone"
    git = ["git", "-C", str(clone)]
    subprocess.run(["git", "init", "-q", "-b", "base", str(clone)], check=True)  # noqa: S603, S607 git from the test's PATH
    commit_in(clone, "Base")
    subprocess.run([*git, "switch", "-q", "-c", "my-own-name"], check=True)  # noqa: S603 git from the test's PATH
    head = commit_in(clone, "Pushed")
    moves = {
        "detached at the head": [["switch", "-q", "--detach"]],
        "switched to its base after the push": [["switch", "-q", "base"]],
        "amended after the push": [["commit", "-q", "--amend", "--allow-empty", "-m", "Amended"]],
        "rebased after the push": [
            ["switch", "-q", "base"],
            ["commit", "-q", "--allow-empty", "-m", "Later"],
            ["rebase", "-q", "base", "my-own-name"],
        ],
    }
    for move in moves.get(checkout, []):
        subprocess.run([*git, *move], check=True, env=os.environ | PERSON)  # noqa: S603 git from the test's PATH
    if checkout.endswith("unpushed commit"):
        commit_in(clone, "Not pushed")
    at_the_head: dict[str, object] = {"headRefOid": head}

    code, said, bodies, _ = ready(tmp_path / "run", phases({"shown": head, "runs": {head: GREEN}}), cwd=clone, found=at_the_head)

    assert (code, len(bodies)) == ((0, 1) if handed_off else (1, 0))
    assert handed_off or "has moved since without a push" in said

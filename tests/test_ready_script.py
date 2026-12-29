import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import ready as ready_module
from scripted_clock import HUNG_SECONDS, NEVER_ANSWERS, on_a_scripted_clock, seconds_passed
from test_checks_watch_script import GREEN, NEW, PULL, RED, REQUIRE_DEPLOY, SCRIPTED_ANSWERS, STAND_IN_GH, phases
from watch import Pull, Required, Shown, Snapshot, Watch

READY = Path(__file__).resolve().parents[1] / "skills" / "checks-watch" / "scripts" / "ready.py"
PERSON = {
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}
OPEN = {"headRefOid": NEW, "baseRefName": "main", "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE"}
WATCH_SECONDS = 30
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
    (folder / "scenario.json").write_text(
        json.dumps(
            {"pull": PULL | OPEN | (found or {}), "log": "", "answers": SCRIPTED_ANSWERS, "never_answers": NEVER_ANSWERS} | scenario
        )
    )
    env = {
        "PATH": f"{folder / 'bin'}:/usr/bin:/bin",
        "HOME": str(folder),
        "SCENARIO": str(folder / "scenario.json"),
        "READY_RECORD": str(folder / "ready-runs.jsonl"),
    }
    command = on_a_scripted_clock(folder, READY, "-i", "0", "--timeout", f"{WATCH_SECONDS}s")
    done = subprocess.run(command, cwd=cwd or folder, env=env, capture_output=True, text=True, timeout=HUNG_SECONDS, check=False)  # noqa: S603 the catalog's script
    assert seconds_passed(folder) <= WATCH_SECONDS + ready_module.FINAL_CHECK_SECONDS, "ready went on past the time it has"
    posted = folder / "scenario.json.comments"
    bodies = [json.loads(json.loads(line)["input"])["body"] for line in posted.read_text().splitlines()] if posted.exists() else []
    recorded = json.loads((folder / "ready-runs.jsonl").read_text().splitlines()[-1])
    return done.returncode, done.stdout, bodies, recorded


def test_ready_hands_off_the_full_sha_the_watch_passed_on_the_pull_request_it_resolved(tmp_path: Path) -> None:
    code, said, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}))

    assert (code, recorded["decision"]) == (0, "posted")
    assert bodies == [f"Ready on {NEW}: every check GitHub showed on this commit passed. Merge only this commit."]
    assert said.splitlines()[-1] == f"ready: handed off {NEW} at {PULL['url']}#issuecomment-1"
    assert recorded["pull_request"] == PULL["url"]


def test_ready_names_the_command_that_follows_the_base_branch_once_this_pull_request_is_merged(tmp_path: Path) -> None:
    _, said, _, _ = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}))

    watch = READY.with_name("watch.py")
    assert said.splitlines()[-2] == f"Once it is merged, follow main's own run to its end: python3 {watch} {PULL['url']} --merged"


def test_ready_never_puts_the_handoff_on_the_command_line(tmp_path: Path) -> None:
    _, _, [body], _ = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}))

    [post] = (tmp_path / "scenario.json.comments").read_text().splitlines()
    arguments: list[str] = json.loads(post)["arguments"]
    assert not [argument for argument in arguments if any(line and line in argument for line in body.splitlines())]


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


def test_ready_stops_at_its_timeout_when_github_never_answers_and_hands_off_nothing(tmp_path: Path) -> None:
    code, said, bodies, recorded = ready(tmp_path, phases({"shown": NEW}, stall=["repos/"]))

    assert (code, bodies, recorded["decision"]) == (2, [], "unknown")
    assert f"--timeout {WATCH_SECONDS}s ran out" in said.splitlines()[-1]
    assert seconds_passed(tmp_path) == WATCH_SECONDS


HANDOFF_TEXT = ready_module.ready_line(NEW)
SEAT = "seat[bot]"
POSTED_AT = "2027-01-01T00:00:00Z"
EDITED_AT = "2027-01-01T00:05:00Z"


def comment(number: int, body: str = HANDOFF_TEXT, login: str = SEAT, updated_at: str = POSTED_AT) -> dict[str, object]:
    url = f"{PULL['url']}#issuecomment-{number}"
    return {"html_url": url, "user": {"login": login}, "body": body, "created_at": POSTED_AT, "updated_at": updated_at}


def twice(folder: Path, scenario: dict[str, object]) -> tuple[dict[str, object], tuple[int, str, list[str], dict[str, object]]]:
    many_answers = scenario | {"answers": 4 * int(SCRIPTED_ANSWERS)}
    _, _, _, first = ready(folder, many_answers)
    return first, ready(folder, many_answers)


def test_ready_run_twice_on_one_head_posts_one_handoff_and_answers_the_second_time_with_its_address(tmp_path: Path) -> None:
    first, (code, said, bodies, second) = twice(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}))
    address = f"{PULL['url']}#issuecomment-1"

    assert (first["decision"], second["decision"], code, len(bodies)) == ("posted", "found", 0, 1)
    assert second["comment"] == first["comment"] == address
    assert (
        said.splitlines()[-1] == f"ready: handed off {NEW} at {address}, which this account posted earlier; this run posted nothing"
    )


def test_ready_finds_its_earlier_handoff_past_the_first_page_of_comments(tmp_path: Path) -> None:
    others = [comment(100 + number, "Looks good.") for number in range(ready_module.COMMENTS_PAGE)]
    pages = [others, [comment(300)]]

    code, _, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, comment_pages=pages))

    assert (code, bodies, recorded["decision"]) == (0, [], "found")
    assert recorded["comment"] == f"{PULL['url']}#issuecomment-300"


@pytest.mark.parametrize(
    "earlier",
    [
        comment(9, ready_module.ready_line("c" * 40)),
        comment(9, login="someone"),
        comment(9, updated_at=EDITED_AT),
        comment(9) | {"html_url": "https://github.com/owner/tester/pull/6#issuecomment-9"},
    ],
    ids=["another head", "another account", "edited after it was posted", "on another pull request"],
)
def test_ready_posts_its_own_handoff_when_the_earlier_one_is_not_an_unedited_handoff_of_this_head_by_this_account(
    tmp_path: Path, earlier: dict[str, object]
) -> None:
    code, _, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, comments=[earlier]))

    assert (code, bodies, recorded["decision"]) == (0, [HANDOFF_TEXT], "posted")


def test_ready_refuses_a_failed_check_even_when_this_head_was_handed_off_before(tmp_path: Path) -> None:
    code, _, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: RED}}, comments=[comment(9)]))

    assert (code, bodies, recorded["decision"], recorded["comment"]) == (1, [], "refused", "")


def test_ready_refuses_a_head_that_moved_after_the_checks_even_when_it_finds_an_earlier_handoff(tmp_path: Path) -> None:
    moved: dict[str, object] = {"headRefOid": "c" * 40}

    code, said, bodies, _ = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, comments=[comment(9)]), found=moved)

    assert (code, bodies) == (1, [])
    assert "the head moved" in said.splitlines()[-1]


@pytest.mark.parametrize(
    "unread",
    [
        {"refuse": ["/issues/"]},
        {"comment_pages": [{"message": "Not a list"}]},
        {"comment_pages": [["Not a comment"]]},
        {"refuse": ["graphql"]},
        {"viewer": {"data": {"viewer": None}}},
    ],
    ids=["comments refused", "a page not a list", "an entry not a comment", "account refused", "no account named"],
)
def test_ready_answers_unknown_and_posts_nothing_when_it_cannot_read_every_comment_and_whose_they_are(
    tmp_path: Path, unread: dict[str, object]
) -> None:
    code, said, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, **unread))

    assert (code, bodies, recorded["decision"]) == (2, [], "unknown")
    last = said.splitlines()[-1]
    assert last.startswith(f"ready: UNKNOWN on {NEW}: could not read every comment on {PULL['url']} to look for an earlier handoff")
    assert last.endswith("Nothing was handed off by this run; run ready again. UNKNOWN never means it is safe to merge.")


def commit_in(clone: Path, message: str) -> str:
    env = os.environ | PERSON
    subprocess.run(["git", "-C", str(clone), "commit", "-q", "--allow-empty", "-m", message], check=True, env=env)  # noqa: S603, S607 git from the test's PATH
    return subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603, S607 git from the test's PATH


@pytest.mark.parametrize(
    ("checkout", "handed_off"),
    [
        ("at the head", True),
        ("detached at the head", True),
        ("detached elsewhere after reviewing the head", True),
        ("switched to its base after the push", True),
        ("on a stacked branch started at the head", True),
        ("with an unpushed commit", False),
        ("with an unpushed commit and no reflog", False),
        ("amended after the push", False),
        ("rebased after the push", False),
    ],
)
def test_ready_refuses_when_the_pull_requests_own_branch_here_holds_work_the_head_lacks(
    tmp_path: Path, checkout: str, *, handed_off: bool
) -> None:
    clone = tmp_path / "clone"
    git = ["git", "-C", str(clone)]
    subprocess.run(["git", "init", "-q", "-b", "base", str(clone)], check=True)  # noqa: S603, S607 git from the test's PATH
    commit_in(clone, "Base")
    subprocess.run([*git, "switch", "-q", "-c", str(PULL["headRefName"])], check=True)  # noqa: S603 git from the test's PATH
    head = commit_in(clone, "Pushed")
    moves = {
        "detached at the head": [["switch", "-q", "--detach"]],
        "detached elsewhere after reviewing the head": [["switch", "-q", "--detach", "base"]],
        "switched to its base after the push": [["switch", "-q", "base"]],
        "on a stacked branch started at the head": [["switch", "-q", "-c", "next"], ["commit", "-q", "--allow-empty", "-m", "Next"]],
        "amended after the push": [["commit", "-q", "--amend", "--allow-empty", "-m", "Amended"]],
        "rebased after the push": [
            ["switch", "-q", "base"],
            ["commit", "-q", "--allow-empty", "-m", "Later"],
            ["rebase", "-q", "base", str(PULL["headRefName"])],
        ],
    }
    for move in moves.get(checkout, []):
        subprocess.run([*git, *move], check=True, env=os.environ | PERSON)  # noqa: S603 git from the test's PATH
    if "unpushed commit" in checkout:
        commit_in(clone, "Not pushed")
    if checkout.endswith("no reflog"):
        shutil.rmtree(clone / ".git" / "logs")
    at_the_head: dict[str, object] = {"headRefOid": head}

    code, said, bodies, _ = ready(tmp_path / "run", phases({"shown": head, "runs": {head: GREEN}}), cwd=clone, found=at_the_head)

    assert (code, len(bodies)) == ((0, 1) if handed_off else (1, 0))
    assert handed_off or f"this checkout's branch {PULL['headRefName']} is ahead of {head}" in said


def test_ready_reads_its_final_view_again_when_github_answered_with_json_cut_short(tmp_path: Path) -> None:
    code, _, bodies, _ = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, cut={"headRefOid": 1}))

    assert (code, len(bodies)) == (0, 1)


def test_ready_refuses_when_a_requirement_was_added_after_the_checks_passed(tmp_path: Path) -> None:
    added = {"at_rules_read": 7, "rules": REQUIRE_DEPLOY}

    code, said, bodies, _ = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}, added=added))

    assert (code, bodies) == (1, [])
    assert f"the checks on {NEW}, or what main requires, changed after they passed" in said.splitlines()[-1]


def test_ready_records_the_failed_check_when_its_log_cannot_be_read(tmp_path: Path) -> None:
    code, _, bodies, recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: RED}}, log_fails=True))

    assert (code, bodies) == (1, [])
    assert (recorded["decision"], recorded["failed_checks"]) == ("refused", ["slow"])


READY_PULL = Pull(5, "github.com", "owner/tester", "owner/tester", "t/run", str(PULL["url"]))
PASSED = Snapshot(Shown(NEW, "main"), Required(), (), combined_pending=False, queued=())


def ready_watch(monkeypatch: pytest.MonkeyPatch, posts: list[str], answer_to_post: str | None, interval: int = 0) -> Watch:
    def gh(*arguments: str, timeout: float, stdin: str | None) -> str:
        assert stdin is not None
        posts.append(json.loads(stdin)["body"])
        if answer_to_post is None:
            raise subprocess.TimeoutExpired(["gh", *arguments], timeout)
        return answer_to_post

    def no_unpushed_work(_pull: Pull, _head: str) -> bool:
        return False

    def no_earlier_handoff(_watch: Watch, _pull: Pull, _head: str) -> None:
        return None

    monkeypatch.setattr(ready_module.subprocess, "run", gh_with_timeout(gh))
    monkeypatch.setattr(ready_module, "holds_unpushed_work_for", no_unpushed_work)
    monkeypatch.setattr(ready_module, "earlier_handoff", no_earlier_handoff)
    options = argparse.Namespace(timeout="30s", interval=interval, required=False)
    reading = Watch(options, time.monotonic() + 30)
    reading.last = PASSED
    return reading


def gh_with_timeout(gh: Callable[..., str]) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(command: list[str], *, timeout: float, **options: object) -> subprocess.CompletedProcess[str]:
        stdin = options.get("input")
        assert stdin is None or isinstance(stdin, str)
        return subprocess.CompletedProcess(command, 0, gh(*command[1:], timeout=timeout, stdin=stdin), "")

    return run


def test_ready_sees_a_draft_made_while_it_read_the_checks_one_last_time(monkeypatch: pytest.MonkeyPatch) -> None:
    posts: list[str] = []
    reading = ready_watch(monkeypatch, posts, json.dumps({"html_url": f"{PULL['url']}#issuecomment-1"}))
    drafted: list[bool] = []

    def checks_read_while_drafted(_watch: Watch, _pull: Pull) -> Snapshot:
        drafted.append(True)
        return PASSED

    def state(_watch: Watch, _pull: Pull) -> dict[str, Any]:
        return {"number": 5} | OPEN | {"isDraft": bool(drafted)}

    monkeypatch.setattr(ready_module.checks_watch, "snapshot", checks_read_while_drafted)
    monkeypatch.setattr(ready_module, "pull_request_now", state)

    with pytest.raises(ready_module.RefusedError, match="is a draft"):
        ready_module.handed_off(reading, READY_PULL)
    assert posts == []


def posting_after_a_final_check_that_still_passed(
    monkeypatch: pytest.MonkeyPatch, answer_to_post: str | None
) -> tuple[Watch, list[str]]:
    posts: list[str] = []
    reading = ready_watch(monkeypatch, posts, answer_to_post)

    def still_passed(_watch: Watch, _pull: Pull) -> Snapshot:
        return PASSED

    def state(_watch: Watch, _pull: Pull) -> dict[str, Any]:
        return {"number": 5} | OPEN

    def no_reads_after_the_post(*arguments: str, within: float | None = None) -> str:
        message = f"ready read {arguments} within {within} after its post"
        raise AssertionError(message)

    monkeypatch.setattr(ready_module.checks_watch, "snapshot", still_passed)
    monkeypatch.setattr(ready_module, "pull_request_now", state)
    monkeypatch.setattr(reading, "gh_once", no_reads_after_the_post)
    return reading, posts


@pytest.mark.parametrize(
    "answer",
    [
        '{"html_url": "https://github.com/owner',
        "null",
        None,
        "{}",
        '{"html_url": null}',
        '{"html_url": "https://"}',
        json.dumps({"html_url": f"{PULL['url']}/files"}),
    ],
    ids=["cut short", "null", "no answer in time", "no address", "a null address", "a bare scheme", "not a comment"],
)
def test_ready_answers_unknown_and_never_posts_or_reads_again_when_github_does_not_confirm_its_handoff(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: str | None
) -> None:
    reading, posts = posting_after_a_final_check_that_still_passed(monkeypatch, answer)

    with pytest.raises(ready_module.UnconfirmedPostError) as unconfirmed:
        ready_module.handed_off(reading, READY_PULL)
    outcome = ready_module.unknown(NEW, str(PULL["url"]), unconfirmed.value)

    assert (outcome.decision, len(posts)) == ("unknown", 1)
    said = capsys.readouterr().out.splitlines()[-1]
    assert f"if this account's comment 'Ready on {NEW}' is there, unedited, that is the handoff" in said
    assert "and ready run again names it and posts nothing" in said
    assert "If none is there yet, wait a minute and look again before running ready again" in said
    assert said.endswith("UNKNOWN never means it is safe to merge.")
    assert "run ready again." not in said


def test_ready_takes_a_comment_address_github_spells_in_another_case(monkeypatch: pytest.MonkeyPatch) -> None:
    recased = "https://github.com/Owner/Tester/pull/5#issuecomment-7"
    reading, _ = posting_after_a_final_check_that_still_passed(monkeypatch, json.dumps({"html_url": recased}))

    outcome = ready_module.handed_off(reading, READY_PULL)

    assert (outcome.decision, outcome.comment) == ("posted", recased)

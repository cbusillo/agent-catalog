import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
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
    [body] = bodies
    first_line, _, run = body.partition("\n\n")
    assert first_line == f"Ready on {NEW}: every check GitHub showed on this commit passed. Merge only this commit."
    assert re.fullmatch(r"<!-- ready run [0-9a-f]{32} -->", run) is not None
    assert recorded["body"] == body
    assert said.splitlines()[-1] == f"ready: handed off {NEW} at {PULL['url']}#issuecomment-1"
    assert recorded["pull_request"] == PULL["url"]


def test_ready_never_puts_the_handoff_or_its_id_on_the_command_line(tmp_path: Path) -> None:
    _, _, [body], recorded = ready(tmp_path, phases({"shown": NEW, "runs": {NEW: GREEN}}))

    [post] = (tmp_path / "scenario.json.comments").read_text().splitlines()
    arguments: list[str] = json.loads(post)["arguments"]
    assert recorded["body"] == body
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

    monkeypatch.setattr(ready_module.subprocess, "run", gh_with_timeout(gh))
    monkeypatch.setattr(ready_module, "holds_unpushed_work_for", no_unpushed_work)
    options = argparse.Namespace(timeout="30s", interval=interval, fail_fast=False, required=False)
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


POSTER = "tester-app[bot]"


def comment(number: int, body: str, author: str = POSTER, created_after: timedelta = timedelta()) -> dict[str, object]:
    return {
        "id": number,
        "html_url": f"{PULL['url']}#issuecomment-{number}",
        "body": body,
        "user": {"login": author},
        "created_at": f"{datetime.now(UTC) + created_after:%Y-%m-%dT%H:%M:%SZ}",
    }


READS_IN_THE_READBACKS_MINUTE = 3


def handed_off_after_an_unconfirmed_post(
    monkeypatch: pytest.MonkeyPatch,
    answer_to_post: str | None,
    shown: Callable[[str], list[dict[str, object]]],
    shown_from_read: int = 0,
    interval: int = 0,
) -> tuple[list[str], ready_module.Outcome | Exception]:
    posts: list[str] = []
    reading = ready_watch(monkeypatch, posts, answer_to_post, interval)
    monkeypatch.setattr(ready_module, "LISTING_RETRY_SECONDS", 0)
    listings: list[str] = []

    def still_passed(_watch: Watch, _pull: Pull) -> Snapshot:
        return PASSED

    def state(_watch: Watch, _pull: Pull) -> dict[str, Any]:
        return {"number": 5} | OPEN

    def reads(*arguments: str, within: float | None = None) -> str:
        assert within is None
        if arguments[-1] == ready_module.VIEWER:
            return json.dumps({"data": {"viewer": {"login": POSTER}}})
        assert arguments[-1] == "repos/owner/tester/issues/5/comments?per_page=100"
        listings.append(arguments[-1])
        if len(listings) == READS_IN_THE_READBACKS_MINUTE:
            reading.deadline = time.monotonic()
        return json.dumps([shown(posts[-1]) if len(listings) > shown_from_read else []])

    monkeypatch.setattr(ready_module.checks_watch, "snapshot", still_passed)
    monkeypatch.setattr(ready_module, "pull_request_now", state)
    monkeypatch.setattr(reading, "gh_once", reads)
    try:
        return posts, ready_module.handed_off(reading, READY_PULL)
    except ready_module.UnknownError as error:
        return posts, error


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
def test_ready_reads_back_a_handoff_github_posted_without_a_readable_answer(
    monkeypatch: pytest.MonkeyPatch, answer: str | None
) -> None:
    posts, outcome = handed_off_after_an_unconfirmed_post(monkeypatch, answer, lambda posted: [comment(7, posted)])

    assert isinstance(outcome, ready_module.Outcome)
    assert (outcome.decision, outcome.comment, len(posts)) == ("posted", f"{PULL['url']}#issuecomment-7", 1)


def test_ready_never_credits_another_runs_handoff_of_the_same_head_by_the_same_login(monkeypatch: pytest.MonkeyPatch) -> None:
    answered = json.dumps({"html_url": f"{PULL['url']}#issuecomment-1"})
    first_posts, first = handed_off_after_an_unconfirmed_post(monkeypatch, answered, lambda _posted: [])
    assert isinstance(first, ready_module.Outcome)

    posts, outcome = handed_off_after_an_unconfirmed_post(monkeypatch, "null", lambda _posted: [comment(1, first_posts[0])])

    assert isinstance(outcome, ready_module.UnconfirmedPostError)
    assert len(posts) == 1


def test_ready_never_credits_a_copy_of_its_handoff_by_another_login(monkeypatch: pytest.MonkeyPatch) -> None:
    posts, outcome = handed_off_after_an_unconfirmed_post(monkeypatch, "null", lambda posted: [comment(8, posted, "someone-else")])

    assert isinstance(outcome, ready_module.UnconfirmedPostError)
    assert len(posts) == 1


def test_ready_takes_the_earliest_of_several_comments_carrying_its_handoff_and_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def twice(posted: str) -> list[dict[str, object]]:
        return [comment(9, posted, created_after=timedelta(hours=2)), comment(4, posted, created_after=timedelta(hours=1))]

    _, outcome = handed_off_after_an_unconfirmed_post(monkeypatch, "null", twice)

    assert isinstance(outcome, ready_module.Outcome)
    assert outcome.comment == f"{PULL['url']}#issuecomment-4"
    assert (
        f"2 comments by this login carry this run's handoff; taking the earliest, {PULL['url']}#issuecomment-4"
        in capsys.readouterr().out
    )


def another_body(_posted: str) -> list[dict[str, object]]:
    return [comment(5, "Ready on something else.")]


def not_shown_yet(_posted: str) -> list[dict[str, object]]:
    return []


@pytest.mark.parametrize("shown", [another_body, not_shown_yet])
def test_ready_credits_only_its_own_new_handoff_and_otherwise_says_not_to_run_again_yet(
    monkeypatch: pytest.MonkeyPatch, shown: Callable[[str], list[dict[str, object]]]
) -> None:
    posts, outcome = handed_off_after_an_unconfirmed_post(monkeypatch, "null", shown)

    assert isinstance(outcome, ready_module.UnconfirmedPostError)
    assert "run ready again only once" in str(outcome)
    assert len(posts) == 1


def test_ready_reads_back_an_unconfirmed_post_with_time_of_its_own_after_a_final_check_that_used_all_of_its(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posts: list[str] = []
    reading = ready_watch(monkeypatch, posts, None)

    def final_check_using_its_whole_minute(watch: Watch, _pull: Pull) -> Snapshot:
        watch.deadline = time.monotonic() - 1
        return PASSED

    def state(_watch: Watch, _pull: Pull) -> dict[str, Any]:
        return {"number": 5} | OPEN

    def reads(*arguments: str, within: float | None = None) -> str:
        assert within is None
        if reading.seconds_left() <= 0:
            raise ready_module.UnknownError(reading.ran_out(f"before {arguments[-1]}"))
        if arguments[-1] == ready_module.VIEWER:
            return json.dumps({"data": {"viewer": {"login": POSTER}}})
        return json.dumps([[comment(7, posts[-1])]])

    monkeypatch.setattr(ready_module.checks_watch, "snapshot", final_check_using_its_whole_minute)
    monkeypatch.setattr(ready_module, "pull_request_now", state)
    monkeypatch.setattr(reading, "gh_once", reads)

    outcome = ready_module.handed_off(reading, READY_PULL)

    assert (outcome.decision, outcome.comment) == ("posted", f"{PULL['url']}#issuecomment-7")


@pytest.mark.parametrize(
    "created",
    [-timedelta(seconds=5), -timedelta(hours=1)],
    ids=["stamped in the whole second five before", "with this clock an hour ahead"],
)
def test_ready_credits_its_handoff_whatever_time_github_stamped_on_it(monkeypatch: pytest.MonkeyPatch, created: timedelta) -> None:
    posts, outcome = handed_off_after_an_unconfirmed_post(
        monkeypatch, "null", lambda posted: [comment(3, posted, created_after=created)]
    )

    assert isinstance(outcome, ready_module.Outcome)
    assert (outcome.comment, len(posts)) == (f"{PULL['url']}#issuecomment-3", 1)


@pytest.mark.parametrize("interval", [0, 60], ids=["no interval", "a minute's interval"])
def test_ready_reads_the_comments_again_within_its_minute_while_github_has_not_listed_its_handoff_yet(
    monkeypatch: pytest.MonkeyPatch, interval: int
) -> None:
    posts, outcome = handed_off_after_an_unconfirmed_post(
        monkeypatch,
        "null",
        lambda posted: [comment(7, posted)],
        shown_from_read=READS_IN_THE_READBACKS_MINUTE - 1,
        interval=interval,
    )

    assert isinstance(outcome, ready_module.Outcome)
    assert (outcome.comment, len(posts)) == (f"{PULL['url']}#issuecomment-7", 1)


@pytest.mark.parametrize("unconfirmed", [True, False], ids=["read back", "answered"])
def test_ready_takes_a_comment_address_github_spells_in_another_case(monkeypatch: pytest.MonkeyPatch, *, unconfirmed: bool) -> None:
    recased = "https://github.com/Owner/Tester/pull/5#issuecomment-7"

    def shown(posted: str) -> list[dict[str, object]]:
        return [comment(7, posted) | {"html_url": recased}]

    answer = "null" if unconfirmed else json.dumps({"html_url": recased})
    _, outcome = handed_off_after_an_unconfirmed_post(monkeypatch, answer, shown)

    assert isinstance(outcome, ready_module.Outcome)
    assert outcome.comment == recased


NO_ADDRESS = object()


@pytest.mark.parametrize("address", [NO_ADDRESS, None, "https://"], ids=["missing", "null", "a bare scheme"])
def test_ready_answers_unknown_when_its_readback_shows_no_address_for_the_handoff(
    monkeypatch: pytest.MonkeyPatch, address: object
) -> None:
    def shown(posted: str) -> list[dict[str, object]]:
        found = comment(7, posted)
        if address is NO_ADDRESS:
            del found["html_url"]
        else:
            found["html_url"] = address
        return [found]

    posts, outcome = handed_off_after_an_unconfirmed_post(monkeypatch, "null", shown)

    assert isinstance(outcome, ready_module.UnconfirmedPostError)
    assert "no comment on" in str(outcome)
    assert len(posts) == 1

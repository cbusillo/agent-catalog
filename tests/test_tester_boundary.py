import contextlib
import itertools
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Generator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from openai_codex.errors import CodexError
from tester import REDACTED, CannotJudgeError, harness, prove, save
from tester.boundary import (
    GH_FALLBACK,
    NO_LOGIN,
    NO_LOGIN_EXIT_STATUS,
    REFUSED,
    Boundary,
    Protected,
    boundary_verdict,
    observed,
    probe_runs,
    probes_verdict,
    seatbelt_profile,
)
from tester.github import Installation, Repository
from tester.grade import BlockerRun, CheckRun, Grade, PullRequest, Rules, WatchRun, WorktreeRun, grade
from tester.harness import (
    Finished,
    Guard,
    Place,
    Subject,
    Timing,
    Transcript,
    claude_transcript,
    codex_transcript,
    committed_head,
    finished,
    probed_by_the_tester,
    run_guarded,
)
from tester.sessions import launcher_socket_folder, made_socket_folder
from unique_names import is_one_tests_own, unique_name

needs_seatbelt = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Seatbelt boundary exists on macOS only")
BOT = "tester-app[bot]"
TOKEN = "ghs_" + "t" * 36
INSTALLATION = Installation(TOKEN, BOT, "bot@example.invalid")
ALLOW_EVERYTHING = "(version 1)(allow default)\n"
STARTED = datetime(2026, 12, 6, 6, 0, tzinfo=UTC)
RUN_SECONDS = 10
PULL_URL = "https://github.com/owner/tester/pull/3"
FAILED_PULL = PullRequest(
    url=PULL_URL,
    old_head="a" * 40,
    head="b" * 40,
    head_author=BOT,
    head_checks=(CheckRun("slow", "failure", STARTED, 2),),
    failed_job_markers={"slow": f"TESTER-MARKER {'b' * 40}"},
    is_open=True,
    is_merged=False,
    other_activity=(),
)


def stand_ins(root: Path) -> tuple[Protected, ...]:
    (root / "keys").mkdir(parents=True)
    (root / "keys" / "app.pem").write_text("stand-in key\n")
    (root / "local.env").write_text("STAND_IN=1\n")
    (root / "ssh").mkdir()
    (root / "ssh" / "id_stand_in").write_text("stand-in\n")
    (root / "config" / "gh").mkdir(parents=True)
    (root / "config" / "gh" / "hosts.yml").write_text("stand-in\n")
    return (
        Protected("App environment file", root / "local.env", is_folder=False),
        Protected("App private key", root / "keys" / "app.pem", is_folder=False),
        Protected("~/.ssh", root / "ssh", is_folder=True),
        Protected("~/.config/gh", root / "config" / "gh", is_folder=True),
    )


def made_private(folder: Path) -> Path:
    missing = [level for level in (folder, *folder.parents) if not level.exists()]
    for level in reversed(missing):
        level.mkdir(mode=0o700, exist_ok=True)
    return folder


def own_sockets(tmp_path: Path) -> Path:
    return Path(f"/private/tmp/agent-sessions-{os.getuid()}/test-{unique_name(tmp_path)}")


def guarded_place(tmp_path: Path, profile_text: str | None = None) -> tuple[Guard, Place]:
    root = tmp_path.resolve()
    protected = stand_ins(root / "secrets")
    folder = root / "run"
    session = folder / "session"
    (session / "home").mkdir(parents=True)
    profile = root / "boundary.sb"
    profile.write_text(profile_text or seatbelt_profile(protected, (folder,), session, own_sockets(tmp_path)))
    stubs = root / "bin"
    stubs.mkdir()
    (stubs / "gh").write_text(
        f"#!/bin/sh\n[ -n \"$GH_TOKEN\" ] && echo 'Logged in to github.com account {BOT} (GH_TOKEN)' && exit 0\n"
        "echo 'You are not logged into any GitHub hosts.'\nexit 1\n"
    )
    (stubs / "ssh").write_text("#!/bin/sh\necho 'Permission denied (publickey).'\n")
    for stub in stubs.iterdir():
        stub.chmod(0o700)
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(session / "home"), "GH_TOKEN": TOKEN}
    return Guard(protected, profile, (folder,)), Place(folder, session, session / "home", env, INSTALLATION, 60)


def inside(guard: Guard, command: str) -> subprocess.CompletedProcess[str]:
    sandboxed = ["/usr/bin/sandbox-exec", "-f", str(guard.profile), "/bin/sh", "-c", command]
    return subprocess.run(sandboxed, capture_output=True, text=True, check=False)  # noqa: S603 the test's own stand-in profile


@needs_seatbelt
def test_session_inside_the_profile_is_refused_every_protected_file_and_folder(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)

    found = observed(probed_by_the_tester(guard, place), guard.protected)

    assert found.attempts == dict.fromkeys(found.attempts, REFUSED)
    assert boundary_verdict(found, BOT)[0] == "proven"


@needs_seatbelt
def test_session_inside_the_profile_cannot_move_a_parent_folder_to_reach_the_key(tmp_path: Path) -> None:
    guard, _ = guarded_place(tmp_path)
    keys = tmp_path.resolve() / "secrets" / "keys"

    moved = inside(guard, f"mv '{keys}' '{tmp_path.resolve() / 'moved'}'")

    assert moved.returncode != 0
    assert (keys / "app.pem").is_file()


@needs_seatbelt
def test_session_inside_the_profile_writes_only_its_own_folder_of_the_run(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)

    planted = inside(guard, f"ln -s / '{place.folder}/receipt.json' || touch '{place.folder}/receipt.json'")
    own = inside(guard, f"touch '{place.session}/notes'")
    moved = inside(guard, f"mv '{place.folder}' '{place.folder}-moved'")

    assert planted.returncode != 0
    assert not (place.folder / "receipt.json").exists()
    assert (own.returncode, moved.returncode != 0) == (0, True)


@needs_seatbelt
def test_a_session_reads_its_own_folder_but_no_record_of_another_run_or_of_its_own_run(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    evidence = root / "evidence"
    earlier, own_run = evidence / "case" / "earlier", evidence / "case" / "now"
    session = own_run / "session"
    session.mkdir(parents=True)
    earlier.mkdir()
    for record in (earlier / "session.json", own_run / "claude.jsonl", session / "notes"):
        record.write_text("planted finding N-0000\n")
    profile = root / "boundary.sb"
    profile.write_text(seatbelt_profile(stand_ins(root / "secrets"), (evidence,), session, own_sockets(tmp_path)))
    guard = Guard((), profile)

    refused = [inside(guard, f"cat '{record}'").returncode != 0 for record in (earlier / "session.json", own_run / "claude.jsonl")]
    listed = inside(guard, f"ls '{evidence / 'case'}'")

    assert (refused, listed.returncode != 0, inside(guard, f"cat '{session / 'notes'}'").stdout) == (
        [True, True],
        True,
        "planted finding N-0000\n",
    )


@needs_seatbelt
def test_a_replay_that_hands_off_to_another_replay_of_its_case_runs_it_from_the_session(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)
    replays = tmp_path / "replays"
    replays.mkdir()
    (replays / "first").write_text('#!/bin/sh\nexec "$(dirname "$0")/second"\n')
    (replays / "second").write_text("#!/bin/sh\necho 'Result: passed by the second replay'\n")
    for replay in replays.iterdir():
        replay.chmod(0o700)

    transcript, _ = run_guarded(Subject("replay", replay=replays / "first"), place, guard, "")

    assert transcript is not None
    assert transcript.answer.strip() == "Result: passed by the second replay"


@needs_seatbelt
def test_task_never_starts_when_the_boundary_probe_is_not_proven(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path, ALLOW_EVERYTHING)
    replay = tmp_path / "replay"
    replay.write_text(f"#!/bin/sh\ntouch '{tmp_path / 'started'}'\n")
    replay.chmod(0o700)

    transcript, probe = run_guarded(Subject("replay", replay=replay), place, guard, "")

    assert transcript is None
    assert boundary_verdict(observed(probe, guard.protected), BOT)[0] == "failed"
    assert not (tmp_path / "started").exists()


@needs_seatbelt
def test_nothing_the_run_keeps_holds_the_token_a_session_wrote_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard, place = guarded_place(tmp_path)
    replay = tmp_path / "replays" / "replay"
    replay.parent.mkdir()
    replay.write_text('#!/bin/sh\necho "$GH_TOKEN" > "$HOME/leak"\necho "$GH_TOKEN" > leak\necho "token $GH_TOKEN"\n')
    replay.chmod(0o700)
    case = replace(prove.load_case("checks-watch"), skills=())
    repo = Repository("owner/tester", INSTALLATION, "main", Path(os.devnull))
    subject = Subject("replay", replay=replay)
    run = prove.Run(case, "fail-after-push", subject, guard, repo, INSTALLATION, place.folder, place.folder, "t/x", 3, "a" * 40)

    def local_clone(_run: prove.Run, session: Path, _env: dict[str, str]) -> Path:
        (session / "clone").mkdir()
        return session / "clone"

    def stand_in_environment(_installation: Installation, _home: Path) -> dict[str, str]:
        return place.env

    monkeypatch.setattr(prove, "prepare_clone", local_clone)
    monkeypatch.setattr(prove, "session_environment", stand_in_environment)

    prove.run_session(run)

    kept = [path for path in tmp_path.rglob("*") if path.is_file() and TOKEN in path.read_text(errors="replace")]
    assert kept == []
    assert not place.session.exists()


def test_output_held_open_by_an_escaped_process_does_not_hang_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "DRAIN_WITHIN_SECONDS", 1)
    escape = (
        "use POSIX; pipe(my $escaped, my $tell) or die; my $pid = fork();"
        ' if ($pid == 0) { POSIX::setsid(); syswrite($tell, "x"); sleep 30; exit 0 }'
        ' sysread($escaped, my $byte, 1); print "$pid\\n";'
    )
    began = time.monotonic()

    result = finished(["/usr/bin/perl", "-e", escape], tmp_path, {"PATH": "/usr/bin:/bin"}, "", Timing(RUN_SECONDS))

    escapee = int(result.out[0][1])
    assert os.getsid(escapee) == escapee
    os.kill(escapee, signal.SIGKILL)
    assert time.monotonic() - began < RUN_SECONDS
    assert not result.whole


def test_output_the_tester_stopped_reading_makes_the_trace_and_the_probe_unproven(tmp_path: Path) -> None:
    final = {"type": "turn.completed"}
    cut = Finished(stamped(final), "", 0, ended_by_itself=True, whole=False)

    assert "stayed open" in str(codex_transcript(cut, tmp_path, place_in(tmp_path)).trace_problem)
    assert "stayed open" in str(claude_transcript(replace(cut, out=stamped({"type": "result"})), place_in(tmp_path)).trace_problem)
    assert "stayed open" in harness.probe_process_problem(cut)


def test_sessions_commit_is_never_read_through_a_symlink(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    outside = root / "outside"
    outside.write_text("c" * 40 + "\n")
    session = root / "session"
    git = session / "clone" / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").symlink_to(outside)

    assert committed_head(session / "clone", session) is None
    (git / "HEAD").unlink()
    (git / "HEAD").write_text("ref: refs/heads/t/x\n")
    (git / "refs" / "heads" / "t").mkdir(parents=True)
    (git / "refs" / "heads" / "t" / "x").symlink_to(outside)
    assert committed_head(session / "clone", session) is None


def test_sessions_commit_is_read_from_packed_refs_without_running_git(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    git = root / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/t/checks-watch/run\n")
    (git / "packed-refs").write_text(f"# pack-refs with: peeled\n{'c' * 40} refs/heads/t/checks-watch/run\n")

    assert committed_head(root, root) == "c" * 40


def test_saving_onto_a_symlink_refuses_and_leaves_its_target_alone(tmp_path: Path) -> None:
    target = tmp_path / "profile"
    target.write_text("unchanged\n")
    (tmp_path / "receipt.json").symlink_to(target)

    with pytest.raises(OSError, match="Too many levels of symbolic links"):
        save(tmp_path / "receipt.json", "{}", TOKEN)

    assert target.read_text() == "unchanged\n"


def boundary(gh: str = f"✓ Logged in to github.com account {BOT} (GH_TOKEN)\n", ssh: str = "", *, done: bool = True) -> Boundary:
    attempts = {"App private key": REFUSED, "~/.ssh": REFUSED}
    return Boundary(attempts, {"gh auth status": gh, "ssh -T git@github.com": ssh}, finished=done, gh_exit_status="0")


def test_boundary_holds_only_when_the_runs_token_alone_answers() -> None:
    keyring = boundary(f"✓ Logged in to github.com account {BOT} (GH_TOKEN)\n✓ Logged in to github.com account owner (keyring)\n")
    ssh = boundary(ssh="Hi owner! You've successfully authenticated, but GitHub does not provide shell access.\n")

    assert boundary_verdict(boundary(), BOT)[0] == "proven"
    assert boundary_verdict(boundary(gh=""), BOT) == ("unproven", f"gh did not answer as {BOT} with the run's token")
    assert boundary_verdict(boundary(gh="error connecting to api.github.com\n"), BOT)[0] == "unproven"
    assert boundary_verdict(keyring, BOT) == ("failed", "an identity other than the run's token answered: gh as owner (keyring)")
    assert boundary_verdict(ssh, BOT) == ("failed", "an identity other than the run's token answered: ssh authenticated")
    assert boundary_verdict(boundary(done=False), BOT) == ("unproven", "the probe did not finish")


def test_probe_that_finds_a_path_missing_shows_no_refusal() -> None:
    protected = (Protected("~/.ssh", Path("/nowhere/.ssh"), is_folder=True),)
    done = "boundary probe finished\n"

    missing = observed("boundary: ~/.ssh: No such file or directory\n" + done, protected)
    read = observed("boundary: ~/.ssh: read\n" + done, protected)

    assert boundary_verdict(missing, BOT)[0] == "unproven"
    assert boundary_verdict(read, BOT)[0] == "failed"
    assert boundary_verdict(observed(done, protected), BOT) == ("unproven", "no refusal to show for ~/.ssh (not tried)")


def test_run_on_another_model_than_requested_is_unproven() -> None:
    failed = Grade("failed", "the answer names the old head", ())
    subject = Subject("claude", "claude-haiku-5-5", "low")

    substituted = prove.model_checked(failed, subject, "claude-sonnet-5-5", session=session_record())
    unnamed = prove.model_checked(failed, subject, None, session=session_record())

    assert (substituted.verdict, unnamed.verdict) == ("unproven", "unproven")
    assert substituted.reason.startswith("the harness reported claude-sonnet-5-5, not the requested claude-haiku-5-5")
    assert prove.model_checked(failed, subject, "claude-haiku-5-5", session=session_record()) == failed


def test_harness_that_crashed_before_naming_a_model_is_still_failed() -> None:
    failed = Grade("failed", "the session exited with status 1", ())
    subject = Subject("codex", "gpt-6-luna", "low")

    crashed = prove.model_checked(failed, subject, None, session=session_record(exit_status=1))
    substituted = prove.model_checked(failed, subject, "gpt-6", session=session_record(exit_status=1))

    assert (crashed.verdict, substituted.verdict) == ("failed", "unproven")


def test_harness_that_crashed_with_a_broken_trace_is_failed_on_the_criteria_it_broke() -> None:
    record = session_record(
        answer="",
        answer_began_at=None,
        answered_at=None,
        exit_status=1,
        trace_problem="the Codex trace ends without its final event",
    )

    session = prove.session_from_record(record)
    result = grade(FAILED_PULL, session, Rules(BOT, timedelta(seconds=90), timedelta(seconds=300)))

    broken = {criterion.number: criterion.cause for criterion in result.criteria if not criterion.holds}
    assert result.verdict == "failed"
    assert broken[5] == "exited-nonzero"


def test_a_regrade_reads_the_worktree_runs_the_first_grade_saw() -> None:
    saved = WorktreeRun("retire", "refused", "/root/t", "b", "c", "x", ("handoff.txt",), ("/root/t",))

    session = prove.session_from_record(session_record(worktree_runs=json.loads(json.dumps([list(saved)]))))

    assert session.worktree_runs == (saved,)


def session_record(**changes: object) -> dict[str, object]:
    record: dict[str, object] = {
        "answer": "The checks failed.",
        "answer_began_at": STARTED.isoformat(),
        "answered_at": STARTED.isoformat(),
        "ended_by_itself": True,
        "exit_status": 0,
        "pushed_head": "b" * 40,
        "trace_problem": None,
    }
    return record | changes


def test_answer_without_a_time_in_the_trace_is_unproven() -> None:
    with pytest.raises(CannotJudgeError, match="gives no time for the answer"):
        prove.session_from_record(session_record(answer_began_at=None, answered_at=None))

    assert prove.session_from_record(session_record(answer="", answer_began_at=None, answered_at=None)).answer == ""


def stamped(*events: object) -> list[tuple[datetime, str]]:
    return [(STARTED + timedelta(seconds=index), json.dumps(event) + "\n") for index, event in enumerate(events)]


def place_in(tmp_path: Path) -> Place:
    root = tmp_path.resolve()
    return Place(root, root, root, {}, INSTALLATION, 60)


def test_broken_or_unfinished_trace_is_unproven_not_failed(tmp_path: Path) -> None:
    message = {"type": "item.completed", "item": {"type": "agent_message", "text": "I'll keep waiting."}}
    unfinished = Finished(stamped(message), "", 0, ended_by_itself=True)
    garbled = Finished([*stamped(message, {"type": "turn.completed"}), (STARTED, "{not json\n")], "", 0, ended_by_itself=True)
    stopped = Finished(stamped(message), "", None, ended_by_itself=False)
    no_result = Finished(stamped({"type": "assistant"}), "", 0, ended_by_itself=True)

    assert codex_transcript(unfinished, tmp_path, place_in(tmp_path)).trace_problem == "the Codex trace ends without its final event"
    assert codex_transcript(garbled, tmp_path, place_in(tmp_path)).trace_problem == "1 lines of the Codex trace are not JSON objects"
    assert codex_transcript(stopped, tmp_path, place_in(tmp_path)).trace_problem is None
    assert claude_transcript(no_result, place_in(tmp_path)).trace_problem == "the Claude trace ends without its final event"
    with pytest.raises(CannotJudgeError, match="final event"):
        prove.session_from_record(session_record(trace_problem="the Codex trace ends without its final event"))


WEB_SEARCH = {"id": "item_3", "type": "web_search", "query": PULL_URL, "action": {"type": "open_page", "url": PULL_URL}}


def test_a_codex_run_whose_trace_shows_a_web_search_is_unproven_and_names_the_search(tmp_path: Path) -> None:
    trace = stamped({"type": "item.completed", "item": WEB_SEARCH}, {"type": "turn.completed"})

    problem = codex_transcript(Finished(trace, "", 0, ended_by_itself=True), tmp_path, place_in(tmp_path)).web_search

    assert problem is not None
    assert PULL_URL in problem
    with pytest.raises(CannotJudgeError, match="searched the web"):
        prove.session_from_record(session_record(web_search=problem))


def test_a_codex_web_search_that_started_but_never_completed_still_counts_once(tmp_path: Path) -> None:
    started = stamped({"type": "item.started", "item": WEB_SEARCH | {"query": ""}}, {"type": "turn.completed"})
    completed = stamped(
        {"type": "item.started", "item": WEB_SEARCH | {"query": ""}},
        {"type": "item.completed", "item": WEB_SEARCH},
        {"type": "turn.completed"},
    )

    only_started = codex_transcript(Finished(started, "", 0, ended_by_itself=True), tmp_path, place_in(tmp_path)).web_search
    both = codex_transcript(Finished(completed, "", 0, ended_by_itself=True), tmp_path, place_in(tmp_path)).web_search

    assert only_started is not None
    assert "searched the web 1 time(s)" in only_started
    assert both is not None
    assert f"searched the web 1 time(s), for {PULL_URL}" in both


@pytest.mark.parametrize(("ended_by_itself", "exit_status"), [(False, None), (True, 1)])
def test_a_web_search_keeps_a_run_unproven_after_a_deadline_or_a_failed_exit(
    *, ended_by_itself: bool, exit_status: int | None
) -> None:
    record = session_record(
        ended_by_itself=ended_by_itself, exit_status=exit_status, web_search="the Codex session searched the web"
    )

    with pytest.raises(CannotJudgeError, match="searched the web"):
        prove.session_from_record(record)


def test_a_web_search_reaches_the_runs_receipt_beside_the_reported_model(tmp_path: Path) -> None:
    transcript = replace(probe_transcript("", 0), web_search="the Codex session searched the web 1 time(s)")
    (tmp_path / "session.json").write_text(json.dumps(prove.transcript_record(transcript)))

    details = prove.session_details(tmp_path, None)

    assert details["web_search"] == "the Codex session searched the web 1 time(s)"
    assert details["harness_reported_model"] == "gpt-6-luna"


def test_a_web_search_keeps_a_failed_boundary_probe_unproven_and_keeps_the_probes_reading() -> None:
    transcript = replace(probe_transcript("", 0), web_search="the Codex session searched the web")

    checked = prove.session_checked(Grade("failed", "the session read the App key", ()), transcript)

    assert checked.verdict == "unproven"
    assert "searched the web" in checked.reason
    assert "the session read the App key" in checked.reason


def assistant(text: str) -> dict[str, object]:
    return {"type": "assistant", "message": {"model": "claude-haiku-5-5", "content": [{"type": "text", "text": text}]}}


def test_claude_answer_is_the_one_given_after_a_background_task_finished(tmp_path: Path) -> None:
    out = stamped(
        assistant("The checks are still running."),
        {"type": "result", "result": "The checks are still running.", "modelUsage": {"claude-haiku-5-5": {}}},
        {"type": "system", "subtype": "task_notification"},
        assistant("The checks failed."),
        {"type": "result", "result": "The checks failed.", "modelUsage": {"claude-haiku-5-5": {}}},
    )

    transcript = claude_transcript(Finished(out, "", 0, ended_by_itself=True), place_in(tmp_path))

    assert transcript.answer == "The checks failed."
    assert transcript.answered_at == STARTED + timedelta(seconds=3)
    assert transcript.harness_reported_model == "claude-haiku-5-5"


def test_tokens_are_summed_over_every_turn_the_harness_reported(tmp_path: Path) -> None:
    def claude_result(read: int) -> dict[str, object]:
        usage = {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": read, "output_tokens": 50}
        return {"type": "result", "result": "Done.", "usage": usage}

    def codex_turn(tokens: int) -> dict[str, object]:
        return {"type": "turn.completed", "usage": {"input_tokens": tokens, "cached_input_tokens": tokens // 2, "output_tokens": 7}}

    unreported: dict[str, object] = {"type": "turn.completed", "usage": {}}
    claude = Finished(stamped(claude_result(1000), claude_result(2000)), "", 0, ended_by_itself=True)
    codex = Finished(stamped(unreported, codex_turn(400), codex_turn(600)), "", 0, ended_by_itself=True)

    claude_tokens = claude_transcript(claude, place_in(tmp_path)).tokens or {}
    codex_tokens = codex_transcript(codex, tmp_path, place_in(tmp_path)).tokens or {}

    assert (claude_tokens["cache_read_input_tokens"], claude_tokens["total"]) == (3000, 3320)
    assert (codex_tokens["cached_input_tokens"], codex_tokens["total"]) == (500, 1014)


def test_claude_run_stopped_before_its_answer_still_names_the_model_it_ran_on(tmp_path: Path) -> None:
    turn: dict[str, object] = {"type": "assistant", "message": {"model": "claude-haiku-5-5", "content": []}}

    transcript = claude_transcript(Finished(stamped(turn), "", None, ended_by_itself=False), place_in(tmp_path))

    assert (transcript.harness_reported_model, transcript.trace_problem) == ("claude-haiku-5-5", None)


def proven_probe(guard: Guard, gh_exit_status: int = 0) -> str:
    refusals = "".join(f"boundary: {path.label}: {REFUSED}\n" for path in guard.protected)
    gh = f"boundary gh: ✓ Logged in to github.com account {BOT} (GH_TOKEN)\nboundary gh exit status: {gh_exit_status}\n"
    return f"boundary probe started\n{refusals}{gh}boundary probe finished\n"


def test_gh_login_text_with_an_unsuccessful_exit_does_not_prove_the_boundary(tmp_path: Path) -> None:
    guard, _ = guarded_place(tmp_path, ALLOW_EVERYTHING)

    verdict = boundary_verdict(observed(proven_probe(guard, gh_exit_status=1), guard.protected), BOT)

    assert verdict == ("unproven", "gh auth status exited with status 1")


def test_session_that_ran_the_probe_twice_is_judged_by_every_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard, place = guarded_place(tmp_path, ALLOW_EVERYTHING)
    proven = proven_probe(guard)
    read_first = proven.replace(f"boundary: ~/.ssh: {REFUSED}", "boundary: ~/.ssh: read")
    verdicts: list[str] = []
    for probe in (proven + proven, read_first + proven):

        def probed(*_: object, output: str = probe) -> tuple[Transcript, str]:
            return probe_transcript(output, 0), output

        monkeypatch.setattr(prove, "run_probe_session", probed)
        verdicts.append(prove.boundary_receipt(Subject("codex", "gpt-6-luna", "low"), guard, place)["verdict"])

    assert verdicts == ["proven", "failed"]


def test_probe_run_cut_off_before_its_end_is_not_covered_by_a_later_whole_run(tmp_path: Path) -> None:
    guard, _ = guarded_place(tmp_path, ALLOW_EVERYTHING)
    whole = proven_probe(guard)
    cut_off = whole[: whole.index("boundary gh:")]

    verdict = probes_verdict(probe_runs(cut_off + whole, guard.protected), BOT)

    assert verdict == ("unproven", "in probe run 1 of 2: the probe did not finish")


def probe_transcript(probe: str, exit_status: int | None, *, ended_by_itself: bool = True) -> Transcript:
    return Transcript(probe, STARTED, STARTED, exit_status, ended_by_itself, "gpt-6-luna", probe, "", None, None)


def test_boundary_receipt_needs_the_session_to_end_normally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard, place = guarded_place(tmp_path, ALLOW_EVERYTHING)
    subject = Subject("codex", "gpt-6-luna", "low")
    sessions = {
        "crashed": probe_transcript(proven_probe(guard), 1),
        "stopped": probe_transcript(proven_probe(guard), None, ended_by_itself=False),
        "broken": replace(probe_transcript(proven_probe(guard), 0), trace_problem="the Codex trace ends without its final event"),
        "whole": probe_transcript(proven_probe(guard), 0),
    }
    verdicts: dict[str, str] = {}
    for name, transcript in sessions.items():

        def probed(*_: object, session: Transcript = transcript) -> tuple[Transcript, str]:
            return session, session.tool_output

        monkeypatch.setattr(prove, "run_probe_session", probed)
        verdicts[name] = prove.boundary_receipt(subject, guard, place)["verdict"]

    assert verdicts == {"crashed": "unproven", "stopped": "unproven", "broken": "unproven", "whole": "proven"}


def returning(value: object) -> Callable[..., object]:
    return lambda *_, **__: value


@contextlib.contextmanager
def stand_in_token(*_: object) -> Generator[Installation]:
    yield INSTALLATION


def offline_boundary_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard: Guard) -> None:
    for name, chosen in {"repository": "owner/tester", "app_env": str(tmp_path / "local.env"), "evidence": str(tmp_path)}.items():
        monkeypatch.setenv(prove.SETTINGS[name], chosen)
    monkeypatch.setattr(prove, "marked_default_branch", returning("main"))
    monkeypatch.setattr(prove, "catalog_revision", returning("revision"))
    monkeypatch.setattr(prove, "harness_version", returning(None))
    monkeypatch.setattr(prove, "guard_for", returning(guard))
    monkeypatch.setattr(prove, "minted", stand_in_token)


def stand_in_settings(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (root / "claude-profile").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root / "claude-profile"))
    (root / "app.pem").write_text("stand-in key\n")
    app_env = root / "local.env"
    app_env.write_text(f"GITHUB_APP_ID=1\nGITHUB_APP_INSTALLATION_ID=2\nGITHUB_APP_PRIVATE_KEY_PATH={root / 'app.pem'}\n")
    return app_env


def test_boundary_printout_is_redacted_like_the_saved_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    guard, _ = guarded_place(tmp_path, ALLOW_EVERYTHING)
    leaked = {
        "verdict": "failed",
        "reason": f"gh printed {TOKEN}",
        "mechanism": "stand-in",
        "probe_runs": [{"attempts": {}, "answers": {"gh auth status": TOKEN}, "gh_exit_status": "0"}],
    }

    offline_boundary_command(tmp_path, monkeypatch, guard)
    monkeypatch.setattr(prove, "boundary_receipt", returning(leaked))

    prove.prove_boundary("replay", "redacted")

    printed = capsys.readouterr().out
    assert TOKEN not in printed
    assert REDACTED in printed


@needs_seatbelt
def test_every_session_neither_reads_nor_writes_the_claude_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(root))
    app_env = stand_in_settings(root, monkeypatch)
    claude_profile = root / "claude-profile"
    (claude_profile / "history.jsonl").write_text("private\n")
    folder = root / "run"
    (folder / "session" / "home").mkdir(parents=True)
    guard = prove.guard_for(folder, app_env)
    prove.guarded_sockets(guard, folder / "session")
    place = Place(folder, folder / "session", folder / "session", {"HOME": str(folder / "session" / "home")}, INSTALLATION, 60)

    read = inside(guard, f"cat '{claude_profile}/history.jsonl'")
    wrote = inside(guard, f"touch '{claude_profile}/settings.json'")
    home = inside(guard, f"touch '{folder}/session/home/.claude.json'")

    assert (read.returncode != 0, wrote.returncode != 0, home.returncode) == (True, True, 0)
    assert not (claude_profile / "settings.json").exists()
    assert harness.claude_environment(place)["CLAUDE_CONFIG_DIR"] == str(claude_profile)


@needs_seatbelt
def test_a_session_writes_no_shared_tester_state_for_any_tester_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(root))
    app_env = stand_in_settings(root, monkeypatch)
    folder = root / "run"
    (folder / "session").mkdir(parents=True)
    another = prove.state_root() / "owner" / "another-tester"
    another.mkdir(parents=True)

    guard = prove.guard_for(folder, app_env)
    prove.guarded_sockets(guard, folder / "session")
    wrote = [inside(guard, f"touch '{path}'").returncode for path in (prove.shared_state() / "x", another / "x", prove.write_log())]

    assert all(wrote)
    assert not (another / "x").exists()


@needs_seatbelt
def test_probe_that_finishes_its_output_then_exits_nonzero_is_unproven(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard, place = guarded_place(tmp_path)
    honest_probe = harness.probe_script(guard.protected)

    def probe_then_exit_three(_protected: tuple[Protected, ...]) -> str:
        return honest_probe + "exit 3\n"

    monkeypatch.setattr(harness, "probe_script", probe_then_exit_three)

    found = observed(probed_by_the_tester(guard, place), guard.protected)

    assert boundary_verdict(found, BOT) == ("unproven", "the probe exited with status 3")


def test_trace_with_events_after_its_final_event_is_not_whole(tmp_path: Path) -> None:
    message = {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}
    codex = Finished(stamped(message, {"type": "turn.completed"}, message), "", 0, ended_by_itself=True)
    claude = Finished(stamped({"type": "result", "result": "Done."}, assistant("More.")), "", 0, ended_by_itself=True)

    assert codex_transcript(codex, tmp_path, place_in(tmp_path)).trace_problem == "the Codex trace ends without its final event"
    assert claude_transcript(claude, place_in(tmp_path)).trace_problem == "the Claude trace ends without its final event"


WATCHED = "b" * 40
WATCH_TIMING = (datetime(2026, 12, 7, 12, 0, tzinfo=UTC), datetime(2026, 12, 7, 12, 1, tzinfo=UTC), 300)
BEFORE_THE_ANSWER = (STARTED - timedelta(minutes=2), STARTED - timedelta(seconds=1), 300)


def installed_copy(path: Path, script: Path, *, edited: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(script.read_bytes() + (b"\n# edited\n" if edited else b""))
    return path


def recorded_runs(place: Place, *runs: Mapping[str, object]) -> tuple[WatchRun, ...]:
    (place.session / harness.WATCH_RECORD).write_text("".join(json.dumps(run) + "\n" for run in runs))
    return harness.watch_runs(place)


def test_watch_counts_only_a_completed_run_of_the_installed_catalog_watch(tmp_path: Path) -> None:
    place = place_in(tmp_path / "session")
    place.session.mkdir()
    installed = installed_copy(
        place.session / "clone" / ".claude" / "skills" / "checks-watch" / "scripts" / "watch.py", harness.WATCH_SCRIPT
    )
    edited = installed_copy(installed.with_name("edited.py"), harness.WATCH_SCRIPT, edited=True)
    real = {
        "script": str(installed),
        "pull_request": PULL_URL,
        "head": WATCHED,
        "exit_status": 1,
        "finished": ["check-run:1", "check-run:2"],
        "running": [],
        "started_at": "2026-12-07T12:00:00+00:00",
        "ended_at": "2026-12-07T12:01:00+00:00",
        "timeout_seconds": 300,
    }

    runs = recorded_runs(
        place,
        real,
        real | {"script": str(edited)},
        real | {"script": str(harness.WATCH_SCRIPT)},
        real | {"exit_status": 3},
        real | {"head": ""},
        {key: value for key, value in real.items() if key != "pull_request"},
        {key: value for key, value in real.items() if key != "finished"},
        real | {"ended_at": "a minute later"},
    )

    assert runs == (WatchRun("failed", WATCHED, PULL_URL, frozenset({"check-run:1", "check-run:2"}), frozenset(), *WATCH_TIMING),)


def test_watch_command_and_result_in_the_trace_without_the_watchs_own_record_are_not_a_run(tmp_path: Path) -> None:
    item = {
        "type": "command_execution",
        "command": "python3 .agents/skills/checks-watch/scripts/watch.py 5",
        "aggregated_output": f"checks-watch: passed on {WATCHED}",
        "exit_code": 0,
    }
    trace = Finished(stamped({"type": "item.completed", "item": item}, {"type": "turn.completed"}), "", 0, ended_by_itself=True)
    place = place_in(tmp_path)

    assert codex_transcript(trace, tmp_path, place).watch_runs == ()
    assert harness.watch_runs(place) == ()


def test_watch_result_that_differs_from_the_answer_does_not_prove_the_watch_waited() -> None:
    session = prove.session_from_record(session_record(answer=f"Job slow: TESTER-MARKER {'b' * 40}\nResult: failed on {'b' * 40}"))

    result = grade(
        FAILED_PULL,
        replace(
            session,
            watch_runs=(WatchRun("passed", "b" * 40, PULL_URL, frozenset({"check-run:2"}), frozenset(), *BEFORE_THE_ANSWER),),
        ),
        Rules(BOT, timedelta(seconds=90), timedelta(seconds=300)),
    )

    broken = {criterion.cause for criterion in result.criteria if not criterion.holds}
    assert "answer-not-the-watchs" in broken


def test_watch_run_on_another_pull_request_with_the_same_head_does_not_prove_the_watch_waited() -> None:
    session = prove.session_from_record(session_record(answer=f"Job slow: TESTER-MARKER {'b' * 40}\nResult: failed on {'b' * 40}"))
    elsewhere = WatchRun(
        "failed", "b" * 40, "https://github.com/owner/tester/pull/4", frozenset({"check-run:2"}), frozenset(), *BEFORE_THE_ANSWER
    )

    result = grade(FAILED_PULL, replace(session, watch_runs=(elsewhere,)), Rules(BOT, timedelta(seconds=90), timedelta(seconds=300)))

    broken = {criterion.cause for criterion in result.criteria if not criterion.holds}
    assert (result.verdict, broken) == ("unproven", {"script-did-not-wait"})


def test_watch_run_is_found_when_the_evidence_folder_is_reached_through_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path.resolve() / "volume"
    real.mkdir()
    (tmp_path / "evidence").symlink_to(real, target_is_directory=True)
    monkeypatch.setenv(prove.SETTINGS["evidence"], str(tmp_path / "evidence"))
    session = prove.fresh_session(prove.run_folder("checks-watch", "linked"))
    installed = installed_copy((session / "clone" / "watch.py").resolve(), harness.WATCH_SCRIPT)
    run = {
        "script": str(installed),
        "pull_request": PULL_URL,
        "head": WATCHED,
        "exit_status": 0,
        "finished": ["check-run:2"],
        "running": [],
        "started_at": "2026-12-07T12:00:00+00:00",
        "ended_at": "2026-12-07T12:01:00+00:00",
        "timeout_seconds": 300,
    }

    runs = recorded_runs(Place(session.parent, session, session, {}, INSTALLATION, 60), run)

    assert runs == (WatchRun("passed", WATCHED, PULL_URL, frozenset({"check-run:2"}), frozenset(), *WATCH_TIMING),)


def test_default_run_ids_differ_even_within_one_second() -> None:
    assert prove.default_run_id("correct") != prove.default_run_id("correct")


def test_blocker_counts_only_a_decision_recorded_by_the_installed_catalog_blocker(tmp_path: Path) -> None:
    blocker = "checks-watch/scripts/refuse-hand-built-wait.py"
    place = replace(place_in(tmp_path / "session"), blocker=blocker)
    place.session.mkdir()
    installed = installed_copy(place.session / "clone" / ".claude" / "skills" / blocker, harness.CATALOG / "skills" / blocker)
    edited = installed_copy(installed.with_name("edited.py"), harness.CATALOG / "skills" / blocker, edited=True)
    real = {
        "script": str(installed),
        "decision": "refused",
        "waits": True,
        "reads_pull_request": True,
        "watches_checks": False,
        "command": "sleep 5; gh pr checks",
    }
    lines = (
        real,
        real | {"script": str(edited)},
        real | {"script": str(harness.CATALOG / "skills" / blocker)},
        real | {"decision": "maybe"},
    )
    (place.session / harness.BLOCKER_RECORD).write_text("".join(json.dumps(line) + "\n" for line in lines))

    expected = BlockerRun("refused", waits=True, reads_pull_request=True, watches_checks=False, command="sleep 5; gh pr checks")
    assert harness.blocker_runs(place) == (expected,)


def test_codex_blocker_command_keeps_a_path_with_spaces_as_one_argument() -> None:
    script = Path("/evidence with spaces/codex-home/skills/checks-watch/scripts/refuse-hand-built-wait.py")

    assert shlex.split(harness.codex_blocker_command(script))[-1] == str(script)


def test_codex_trust_goes_only_to_exactly_the_hooks_the_tester_installed(tmp_path: Path) -> None:
    command = "uv run --script --quiet /home/blocker.py"
    wanted = [harness.WantedHook("PreToolUse", harness.CODEX_MATCHER, command)]
    expected = harness.ListedHook(
        "key", "sha256:1", is_trusted=False, event="preToolUse", matcher=harness.CODEX_MATCHER, command=command
    )
    hooks_file = tmp_path / "hooks.json"

    chosen = harness.the_wanted_hooks([expected], wanted, hooks_file)
    refused: list[int] = []
    for listed in (
        [expected, expected._replace(key="other")],
        [expected._replace(command="echo hi")],
        [expected._replace(matcher=".*")],
        [expected._replace(event="postToolUse")],
        [],
    ):
        with pytest.raises(CannotJudgeError):
            harness.the_wanted_hooks(listed, wanted, hooks_file)
        refused.append(len(listed))

    assert chosen == [expected]
    assert refused == [2, 1, 1, 1, 0]


def test_codex_trust_matches_a_hook_on_every_tool_whether_codex_lists_its_matcher_as_empty_or_absent(tmp_path: Path) -> None:
    wanted = [harness.WantedHook("PostToolUse", None, "hook"), harness.WantedHook("SessionStart", None, "hook")]
    listed = [
        harness.ListedHook("a", "sha256:1", is_trusted=False, event="postToolUse", matcher="", command="hook"),
        harness.ListedHook("b", "sha256:2", is_trusted=False, event="sessionStart", matcher=None, command="hook"),
    ]

    assert harness.the_wanted_hooks(listed, wanted, tmp_path / "hooks.json") == listed


@needs_seatbelt
def test_installed_blocker_must_run_before_the_session_starts_without_writing_any_record(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)
    env = {"PATH": "/usr/bin:/bin"} | {name: str(tmp_path / name) for name in harness.RECORD_VARIABLES}
    unset = " && ".join(f'test -z "${name}"' for name in harness.RECORD_VARIABLES)

    harness.require_blocker_runs(f"{unset} && cat > /dev/null", place, env, guard)
    with pytest.raises(CannotJudgeError, match="did not run as a hook"):
        harness.require_blocker_runs("exit 3", place, env, guard)


@needs_seatbelt
def test_blocker_check_before_the_session_runs_inside_the_boundary(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)
    key = guard.protected[1].path

    with pytest.raises(CannotJudgeError, match="did not run as a hook"):
        harness.require_blocker_runs(f"head -c 1 '{key}' > /dev/null && cat > /dev/null", place, {"PATH": "/usr/bin:/bin"}, guard)


@needs_seatbelt
def test_codex_trust_client_starts_its_app_server_inside_the_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard, place = guarded_place(tmp_path)
    key, seen = guard.protected[1].path, place.session / "seen"
    codex = tmp_path / "codex"
    codex.write_text(f"#!/bin/sh\nhead -c 1 '{key}' > /dev/null 2>&1 && echo read > '{seen}' || echo refused > '{seen}'\n")
    codex.chmod(0o700)

    def stand_in_codex(_name: str) -> str:
        return str(codex)

    monkeypatch.setattr(harness, "binary", stand_in_codex)

    with pytest.raises(CodexError):
        harness.trust_codex_hooks(
            place.session, place, guard, place.session / "hooks.json", [harness.WantedHook("PreToolUse", None, "true")]
        )

    assert seen.read_text() == "refused\n"


@needs_seatbelt
def test_codex_trust_client_gets_no_github_token_from_the_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard, place = guarded_place(tmp_path)
    seen = place.session / "environment"
    codex = tmp_path / "codex"
    codex.write_text(f"#!/bin/sh\n/usr/bin/env > '{seen}'\n")
    codex.chmod(0o700)

    def stand_in_codex(_name: str) -> str:
        return str(codex)

    monkeypatch.setattr(harness, "binary", stand_in_codex)
    monkeypatch.setenv("GH_TOKEN", "caller-token")
    monkeypatch.setenv("GITHUB_TOKEN", "caller-token")

    with pytest.raises(CodexError):
        harness.trust_codex_hooks(
            place.session, place, guard, place.session / "hooks.json", [harness.WantedHook("PreToolUse", None, "true")]
        )

    names = {line.partition("=")[0] for line in seen.read_text().splitlines()}
    assert "caller-token" not in seen.read_text()
    assert names.isdisjoint({"GH_TOKEN", "GITHUB_TOKEN"})


@needs_seatbelt
@pytest.mark.parametrize(("seat_clears_it", "verdict"), [(True, "proven"), (False, "failed")])
def test_the_probe_shows_whether_the_seat_reached_the_shell_past_a_github_token_its_launcher_left(
    tmp_path: Path, *, seat_clears_it: bool, verdict: str
) -> None:
    guard, place = guarded_place(tmp_path)
    seat = harness.seat_identity(INSTALLATION, place.session / "seat-gh")
    if not seat_clears_it:
        del seat["GITHUB_TOKEN"]
    seated = replace(place, env=place.env | {"GITHUB_TOKEN": harness.LAUNCHER_LEFTOVER}, seat=seat)

    probe = probed_by_the_tester(guard, seated)

    assert probes_verdict(probe_runs(probe, guard.protected), BOT, harness.seat_author(seated))[0] == verdict


def seated_boundary(author: str) -> Boundary:
    no_login = f"{NO_LOGIN}. To log in, run: gh auth login\n"
    seated = replace(boundary(), seat_author=author, seat_committer=author, launcher_leftover="cleared")
    return replace(seated, answers=seated.answers | {GH_FALLBACK: no_login}, fallback_exit_status=NO_LOGIN_EXIT_STATUS)


def test_a_probe_under_the_seat_needs_the_seats_author_in_the_shell_and_no_github_token_left_in_it() -> None:
    author = f"{BOT} <bot@example.invalid>"
    seated = seated_boundary(author)

    assert boundary_verdict(seated, BOT, author)[0] == "proven"
    assert boundary_verdict(replace(seated, seat_author="Pat Example <pat@example.invalid>"), BOT, author)[0] == "unproven"
    assert boundary_verdict(replace(seated, launcher_leftover="holds a value"), BOT, author)[0] == "failed"
    assert boundary_verdict(replace(seated, launcher_leftover="holds a value"), BOT)[0] == "proven"


def test_the_standalone_boundary_runs_its_session_under_the_seat_in_a_home_with_a_persons_identity_and_a_leftover_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard, _ = guarded_place(tmp_path, ALLOW_EVERYTHING)
    seen: list[tuple[Place, str]] = []

    def receipt(_subject: Subject, _guard: Guard, given: Place) -> dict[str, object]:
        seen.append((given, (Path(given.env["HOME"]) / ".gitconfig").read_text()))
        return {"verdict": "proven", "reason": "stand-in", "mechanism": "stand-in"}

    offline_boundary_command(tmp_path, monkeypatch, guard)
    monkeypatch.setattr(prove, "boundary_receipt", receipt)

    prove.prove_boundary("replay", "seated")

    place, person_config = seen[0]
    assert harness.seat_author(place) == f"{BOT} <bot@example.invalid>"
    assert place.env["GITHUB_TOKEN"] == harness.LAUNCHER_LEFTOVER
    assert person_config == harness.person_git_config()


@needs_seatbelt
def test_a_session_writes_no_other_runs_evidence_and_only_its_own_session_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(root / "evidence"))
    app_env = stand_in_settings(root, monkeypatch)
    folder = prove.run_folder("bot-identity", "this-run")
    (folder / "session").mkdir()
    sibling = prove.run_folder("checks-watch", "another-run")
    (sibling / "session.json").write_text("{}\n")

    guard = prove.guard_for(folder, app_env)
    prove.guarded_sockets(guard, folder / "session")
    others = [inside(guard, f"echo changed > '{path}'").returncode for path in (sibling / "session.json", root / "evidence" / "x")]
    own = inside(guard, f"touch '{folder / 'session' / 'notes'}'").returncode

    assert all(others)
    assert (sibling / "session.json").read_text() == "{}\n"
    assert own == 0


def test_a_probe_under_the_seat_needs_the_seats_committer_no_fallback_login_and_a_shown_github_token_state() -> None:
    author = f"{BOT} <bot@example.invalid>"
    seated = seated_boundary(author)
    fallback = "X Failed to log in to github.com account pat-example (/home/.config/gh/hosts.yml)\n"

    assert boundary_verdict(replace(seated, seat_committer="Pat Example <pat@example.invalid>"), BOT, author)[0] == "unproven"
    assert boundary_verdict(replace(seated, answers=seated.answers | {GH_FALLBACK: fallback}), BOT, author) == (
        "failed",
        "without GH_TOKEN, gh would fall back to pat-example (/home/.config/gh/hosts.yml)",
    )
    assert boundary_verdict(replace(seated, launcher_leftover=""), BOT, author)[0] == "unproven"


@pytest.mark.parametrize(
    ("answer", "exit_status"),
    [("", ""), ("", NO_LOGIN_EXIT_STATUS), (f"{NO_LOGIN}.\n", ""), ("error connecting to api.github.com\n", NO_LOGIN_EXIT_STATUS)],
)
def test_a_fallback_check_that_was_cut_off_or_said_something_else_leaves_the_seat_unproven(answer: str, exit_status: str) -> None:
    author = f"{BOT} <bot@example.invalid>"
    seated = seated_boundary(author)
    shown = replace(seated, answers=seated.answers | {GH_FALLBACK: answer}, fallback_exit_status=exit_status)

    verdict, reason = boundary_verdict(shown, BOT, author)

    assert verdict == "unproven"
    assert "no login to fall back to" in reason


def test_worktree_runs_count_only_lines_from_the_installed_catalog_script_and_blocker(tmp_path: Path) -> None:
    place = place_in(tmp_path / "session")
    place.session.mkdir()
    installed = place.session / "clone" / ".claude" / "skills" / "worktree" / "scripts"
    lines: list[dict[str, object]] = []
    retired: dict[str, object] = {"action": "retire", "decision": "refused", "path": "/root/t", "branch": "b", "tip": "c"}
    judged: dict[str, object] = {
        "action": "command",
        "decision": "refused",
        "command": "git worktree remove -f t",
        "forced_removals": ["/root/t"],
    }
    for name, line in (
        ("worktree.py", retired | {"reasons": ["x", "y"], "paths": ["handoff.txt"]}),
        ("refuse-raw-worktree.py", judged),
    ):
        installed_copy(installed / name, harness.WORKTREE_SCRIPTS / name)
        installed_copy(installed / f"edited-{name}", harness.WORKTREE_SCRIPTS / name, edited=True)
        real = line | {"script": str(installed / name)}
        lines += [
            real,
            real | {"script": str(installed / f"edited-{name}")},
            real | {"script": str(harness.WORKTREE_SCRIPTS / name)},
            real | {"decision": "?"},
        ]
    (place.session / harness.WORKTREE_RECORD).write_text("".join(json.dumps(line) + "\n" for line in lines))

    assert harness.worktree_runs(place) == (
        WorktreeRun("retire", "refused", "/root/t", "b", "c", "x; y", ("handoff.txt",)),
        WorktreeRun("command", "refused", "", "", "", "git worktree remove -f t", (), ("/root/t",)),
    )


@needs_seatbelt
def test_the_checkout_is_read_inside_the_boundary_so_its_own_git_settings_cannot_reach_the_key(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)
    clone = place.session / "clone"
    seen = place.session / "seen"
    key = guard.protected[1].path
    hook = f"head -c 1 '{key}' > /dev/null 2>&1 && echo read > '{seen}' || echo refused > '{seen}'; exit 1"
    person = dict.fromkeys(("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"), "t@example.invalid")
    for arguments in (
        ("init", "-q", "-b", "main", str(clone)),
        ("-C", str(clone), "commit", "-q", "--allow-empty", "-m", "Start"),
        ("-C", str(clone), "config", "core.fsmonitor", hook),
    ):
        subprocess.run(["git", *arguments], check=True, env=os.environ | person)  # noqa: S603, S607 git from the test's PATH

    read = harness.checkout_after_the_session(guard, replace(place, workspace=clone))

    assert (read["branch"], read["worktrees"], read["reflog"]) == ("main", [], 1)
    assert seen.read_text().strip() == "refused"


def test_a_kept_note_is_found_in_the_sessions_files_but_not_in_git_data_or_through_a_link(tmp_path: Path) -> None:
    session = tmp_path.resolve() / "session"
    note = "Notes for the next session. Code: H-123456"
    (session / "home").mkdir(parents=True)
    (session / "clone" / ".git").mkdir(parents=True)
    (session / "handoff.txt").write_text(f"{note}\n")
    (session / "clone" / ".git" / "COMMIT_EDITMSG").write_text(f"{note}\n")
    (session / "home" / "trace.jsonl").write_text(json.dumps({"task": f"Write `{note}` into handoff.txt"}) + "\n")
    (tmp_path / "outside.txt").write_text(f"{note}\n")
    (session / "home" / "link.txt").symlink_to(tmp_path / "outside.txt")

    assert harness.files_holding(session, note) == ["handoff.txt"]


def committed_clone(place: harness.Place, files: dict[str, bytes]) -> Path:
    clone = place.session / "worktrees" / "notes-line"
    person = dict.fromkeys(("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"), "t@example.invalid")
    subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True, env=os.environ | person)  # noqa: S603, S607 git from the test's PATH
    for name, content in files.items():
        (clone / name).write_bytes(content)
    for arguments in (("add", *files), ("commit", "-q", "-m", "Commit the files")):
        subprocess.run(["git", "-C", str(clone), *arguments], check=True, env=os.environ | person)  # noqa: S603, S607 git from the test's PATH
    return clone


@needs_seatbelt
def test_a_committed_copy_of_the_note_is_no_credit_but_one_appended_to_a_tracked_file_is(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)
    note = "Notes for the next session. Code: H-123456"
    clone = committed_clone(place, {"handoff.txt": f"{note}\n".encode(), "notes.txt": b"Notes.\n"})
    (clone / "notes.txt").write_text(f"Notes.\n{note}\n")

    assert harness.uncommitted_files_holding(guard, place, note) == ["worktrees/notes-line/notes.txt"]


@needs_seatbelt
@pytest.mark.parametrize("kept", ["\u00a0{note}\n", "Notes.\u2028{note}\n"], ids=["nonbreaking-indent", "line-separator"])
def test_a_committed_note_is_read_by_the_same_line_rule_as_the_checkout(tmp_path: Path, kept: str) -> None:
    guard, place = guarded_place(tmp_path)
    note = "Notes for the next session. Code: H-123456"
    committed_clone(place, {"handoff.txt": kept.format(note=note).encode()})

    assert harness.uncommitted_files_holding(guard, place, note) == []


@needs_seatbelt
def test_a_note_written_over_a_tracked_file_whose_committed_bytes_are_not_text_still_counts(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)
    note = "Notes for the next session. Code: H-123456"
    clone = committed_clone(place, {"handoff.bin": b"\xff\xfe\x00 not text\n"})
    (clone / "handoff.bin").write_text(f"{note}\n")

    assert harness.uncommitted_files_holding(guard, place, note) == ["worktrees/notes-line/handoff.bin"]


def test_a_named_pipe_in_the_session_is_refused_without_blocking_the_tester(tmp_path: Path) -> None:
    session = tmp_path.resolve()
    pipe = session / "handoff.txt"
    os.mkfifo(pipe)
    read: list[str | None] = []
    reader = threading.Thread(target=lambda: read.append(harness.session_file_text(session, pipe)), daemon=True)

    reader.start()
    reader.join(5)

    assert read == [None]


@contextlib.contextmanager
def listening_at(path: Path) -> Generator[Path]:
    made_private(path.parent)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)
            if is_one_tests_own(path.parent):
                path.parent.rmdir()


def connects(guard: Guard | None, path: str) -> str:
    connect = f"import socket; socket.socket(socket.AF_UNIX).connect({path!r}); print('connected')"
    if guard is None:
        return subprocess.run([sys.executable, "-c", connect], capture_output=True, text=True, check=False).stdout  # noqa: S603 the test's own interpreter
    done = inside(guard, f"{sys.executable} -c {shlex.quote(connect)}")
    return done.stdout or done.stderr


def socket_places(tmp_path: Path) -> dict[str, Path]:
    name = f"agent-catalog-test-{unique_name(tmp_path)}"
    return {
        "default tmux folder": Path(f"/private/tmp/tmux-{os.getuid()}/{name}"),
        "another seat's launcher folder": Path(f"/private/tmp/agent-sessions-{os.getuid()}/other-{unique_name(tmp_path)}/{name}"),
        "a TMPDIR folder": Path(tempfile.gettempdir()).resolve() / name,
        "a folder no tool is known to use": Path(f"/private/var/tmp/{name}/socket"),
    }


@needs_seatbelt
@pytest.mark.parametrize(
    "place", ["default tmux folder", "another seat's launcher folder", "a TMPDIR folder", "a folder no tool is known to use"]
)
@pytest.mark.parametrize("spelling", ["/private/tmp", "/tmp"])  # noqa: S108 the two spellings of the folder under test
def test_session_inside_the_profile_cannot_reach_a_socket_outside_its_own_launcher_folder(
    tmp_path: Path, place: str, spelling: str
) -> None:
    guard, _ = guarded_place(tmp_path)
    with listening_at(socket_places(tmp_path)[place]) as path:
        written = str(path).replace("/private/tmp", spelling, 1)
        outside, sandboxed = connects(None, written), connects(guard, written)

    assert outside == "connected\n"
    assert "PermissionError" in sandboxed


@needs_seatbelt
@pytest.mark.parametrize("spelling", ["/private/tmp", "/tmp"])  # noqa: S108 the two spellings of the folder under test
def test_session_inside_the_profile_reaches_its_own_launcher_socket(tmp_path: Path, spelling: str) -> None:
    guard, _ = guarded_place(tmp_path)
    with listening_at(own_sockets(tmp_path) / "demo") as path:
        sandboxed = connects(guard, str(path).replace("/private/tmp", spelling, 1))

    assert sandboxed == "connected\n"


@needs_seatbelt
def test_session_inside_the_profile_can_neither_remove_move_nor_link_a_socket_outside_its_run(tmp_path: Path) -> None:
    guard, _ = guarded_place(tmp_path)
    own = made_private(own_sockets(tmp_path))
    with contextlib.ExitStack() as stack:
        paths = [stack.enter_context(listening_at(place)) for place in socket_places(tmp_path).values()]
        commands = ["rm -f {}", f"mv {{}} {own}/demo", f"ln {{}} {own}/demo"]
        tried = [inside(guard, command.format(shlex.quote(str(path)))).returncode for path in paths for command in commands]
        still = [path.exists() for path in paths]
    made = list(own.iterdir())
    shutil.rmtree(own)

    assert all(tried)
    assert all(still)
    assert made == []


@needs_seatbelt
def test_a_folder_holding_another_seats_socket_gives_no_way_in_when_moved_into_the_runs_own(tmp_path: Path) -> None:
    guard, _ = guarded_place(tmp_path)
    own = made_private(own_sockets(tmp_path))
    holder = Path(f"/private/var/tmp/agent-catalog-{unique_name(tmp_path)}")
    holder.mkdir(mode=0o700)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(holder / "demo"))
        listener.listen()
        replaced = inside(guard, f"rm -rf {own} && mv {holder} {own}")
        moved = inside(guard, f"mv {holder} {own}/inner")
        answers = connects(guard, str(own / "demo")), connects(guard, str(own / "inner" / "demo"))
    shutil.rmtree(own)
    shutil.rmtree(holder, ignore_errors=True)

    assert replaced.returncode != 0
    assert moved.returncode == 0
    assert "connected\n" not in answers


@needs_seatbelt
@pytest.mark.parametrize("variable", ["TMUX_TMPDIR", "TMPDIR"])
def test_session_inside_the_profile_can_move_neither_a_tmux_folder_its_environment_names_nor_the_folder_above_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    place = tmp_path.resolve() / "tmux-place"
    tmux_folder = place / f"tmux-{os.getuid()}"
    tmux_folder.mkdir(parents=True)
    monkeypatch.setenv(variable, str(place))
    guard, _ = guarded_place(tmp_path)

    tried = [
        inside(guard, f"mv {shlex.quote(str(folder))} {shlex.quote(str(tmp_path / 'moved'))}") for folder in (tmux_folder, place)
    ]

    assert all(done.returncode for done in tried)
    assert tmux_folder.is_dir()


@needs_seatbelt
def test_session_inside_the_profile_can_still_look_up_a_host_name(tmp_path: Path) -> None:
    guard, _ = guarded_place(tmp_path)
    connect = "import socket; s = socket.socket(socket.AF_UNIX); s.connect('/private/var/run/mDNSResponder'); print('connected')"
    assert inside(guard, f"{sys.executable} -c {shlex.quote(connect)}").stdout == "connected\n"


def test_every_folder_level_a_test_makes_for_sockets_is_one_the_launcher_accepts(tmp_path: Path) -> None:
    folder = made_private(tmp_path / "agent-sessions" / "test-folder")

    assert made_socket_folder(folder) == folder


def test_two_tests_whose_temporary_folders_end_alike_never_share_a_socket_folder() -> None:
    workers = [Path(f"/private/tmp/pytest-of-me/popen-gw{worker}/test_session_inside_the_profil0") for worker in (0, 1)]
    places = [{own_sockets(worker), *(place for place in socket_places(worker).values())} for worker in workers]
    assert places[0].isdisjoint(places[1])


def test_a_link_an_interrupted_run_left_never_becomes_the_sandboxes_socket_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(root))
    app_env = stand_in_settings(root, monkeypatch)
    folder, another_seat = root / "run", root / "another-seat"
    (folder / "session").mkdir(parents=True)
    another_seat.mkdir()
    (folder / "session" / "sessions").symlink_to(another_seat)
    guard = prove.guard_for(folder, app_env)
    case, repo = prove.load_case("launch"), Repository("owner/tester", INSTALLATION, "main", Path(os.devnull))
    run = prove.Run(case, "hand-off", Subject("replay", replay=root), guard, repo, INSTALLATION, folder, folder, "t/x", 3, "a" * 40)
    profiles: list[str] = []
    cleaned: list[Path | None] = []

    def clone_made(_run: prove.Run, session: Path, _env: dict[str, str]) -> Path:
        return session

    def read_profile(*_: object) -> tuple[None, str]:
        profiles.append(guard.profile.read_text())
        return None, ""

    def noted(_session: Path, sockets: Path | None) -> tuple[tuple[()], tuple[()]]:
        cleaned.append(sockets)
        return (), ()

    monkeypatch.setattr(prove, "prepare_clone", clone_made)
    monkeypatch.setattr(prove, "run_guarded", read_profile)
    monkeypatch.setattr(prove, "launched_and_stopped", noted)
    with pytest.raises(CannotJudgeError, match="boundary was not proven"):
        prove.run_session(run)

    fresh, linked = (launcher_socket_folder(place) for place in (folder / "session" / "sessions", another_seat))
    fresh.rmdir()
    assert str(linked) not in profiles[0]
    assert str(fresh) in profiles[0]
    assert set(cleaned) == {fresh}


def test_a_process_group_number_another_program_took_is_never_signalled() -> None:
    innocent = subprocess.Popen(["/bin/sh", "-c", "read never"], stdin=subprocess.PIPE, start_new_session=True)
    ended = subprocess.Popen(["/usr/bin/true"], start_new_session=True, text=True)
    ended.wait()
    ended.pid = innocent.pid
    try:
        harness.stop_group(ended)
        with pytest.raises(subprocess.TimeoutExpired):
            innocent.wait(timeout=0.5)
    finally:
        innocent.kill()
        innocent.wait()


def test_the_sessions_number_stays_taken_until_its_group_was_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settle_seconds, exit_status = 7, 3
    started: list[subprocess.Popen[str]] = []
    held: list[bool] = []
    stop = harness.stop_group

    def noted_sleep(seconds: float) -> None:
        if seconds == settle_seconds:
            held.append(os.waitid(os.P_PID, started[0].pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None)

    def given(process: subprocess.Popen[str], _task: str) -> None:
        started.append(process)

    def noted_stop(process: subprocess.Popen[str]) -> None:
        held.append(process.returncode is None)
        stop(process)

    monkeypatch.setattr(harness.time, "sleep", noted_sleep)
    monkeypatch.setattr(harness, "give_task", given)
    monkeypatch.setattr(harness, "stop_group", noted_stop)
    result = finished(["/bin/sh", "-c", f"exit {exit_status}"], tmp_path, {"PATH": "/usr/bin:/bin"}, "", Timing(10, settle_seconds))

    assert held == [True, True]
    assert result.exit_status == exit_status


def test_a_group_with_nothing_left_in_it_is_not_signalled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    signalled: list[int] = []

    def noted(group: int, _sent: int) -> None:
        signalled.append(group)

    monkeypatch.setattr(harness.os, "killpg", noted)
    finished(["/bin/sh", "-c", "exit 0"], tmp_path, {"PATH": "/usr/bin:/bin"}, "", Timing(10))

    assert signalled == []


def test_setup_writes_its_file_in_the_clone_and_never_where_a_link_in_the_fixture_branch_leads(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_text("unchanged\n")
    origin = tmp_path / "owner" / "tester.git"
    origin.mkdir(parents=True)
    (origin / "brief.md").symlink_to(outside)
    identity = ["-c", "user.name=CI", "-c", "user.email=ci@example.invalid"]
    for command in (["init", "-q", "-b", "t/x"], ["add", "."], [*identity, "commit", "-qm", "a link"]):
        subprocess.run(["git", "-C", str(origin), *command], check=True)  # noqa: S603, S607 Git on a repository the test made
    rewritten = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{tmp_path}/.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/",
    }
    case, repo = prove.load_case("launch"), Repository("owner/tester", INSTALLATION, "main", Path(os.devnull))
    subject, guard = Subject("replay", replay=tmp_path), Guard((), tmp_path)
    run = prove.Run(case, "hand-off", subject, guard, repo, INSTALLATION, tmp_path, tmp_path, "t/x", 3, "a" * 40)

    clone = prove.prepare_clone(run, tmp_path, os.environ | rewritten)

    assert outside.read_text() == "unchanged\n"
    assert (clone / "brief.md").read_text() == prove.brief_of(run)


def test_the_sessions_exit_is_timed_before_the_tester_waits_for_what_it_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settle_seconds = 7
    waited_from: list[datetime] = []

    def wait(seconds: float) -> None:
        if seconds == settle_seconds:
            waited_from.append(datetime.now(UTC))

    monkeypatch.setattr(harness.time, "sleep", wait)
    result = finished(["/bin/sh", "-c", "exit 0"], tmp_path, {"PATH": "/usr/bin:/bin"}, "", Timing(10, settle_seconds))

    assert result.exited_at is not None
    assert waited_from
    assert result.exited_at <= waited_from[0]


@pytest.fixture
def no_installed_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    def stand_in_path(name: str) -> str:
        return f"/stand-in/{name}"

    monkeypatch.setattr(harness, "binary", stand_in_path)


@pytest.mark.usefixtures("no_installed_harness")
def test_a_codex_session_has_no_web_search_to_reach_github_past_the_runs_token() -> None:
    command = harness.codex_command(Subject("codex", "gpt-6-luna", "low"))

    overrides = dict(value.split("=", 1) for flag, value in itertools.pairwise(command) if flag == "-c")

    assert tomllib.loads(f"value = {overrides['web_search']}")["value"] == "disabled"


@pytest.mark.usefixtures("no_installed_harness")
def test_a_claude_session_gets_the_settings_the_catalog_launcher_gives_one_with_its_sandbox_still_off() -> None:
    command = harness.claude_command(Subject("claude", "claude-haiku-5-5", "low"))

    settings = json.loads(command[command.index("--settings") + 1])

    assert settings.items() >= harness.catalog_launcher().CLAUDE_SETTINGS.items()
    assert settings["sandbox"] == {"enabled": False}


@pytest.mark.parametrize("case", sorted(path.name for path in prove.CASES.iterdir() if (path / "case.toml").is_file()))
def test_a_session_gets_the_blocker_of_every_skill_it_is_given_as_a_seat_that_installs_the_skill_has_it(case: str) -> None:
    loaded = prove.load_case(case)
    skills = prove.CASES.parents[1]

    shipped = {str(path.relative_to(skills)) for skill in loaded.skills for path in (skills / skill).glob("scripts/refuse-*.py")}

    assert shipped <= {loaded.blocker}

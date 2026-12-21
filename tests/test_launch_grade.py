import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil
import pytest
from tester import CannotJudgeError, sessions
from tester.github import Installation
from tester.grade import LaunchRun, Session, StandIn
from tester.harness import LAUNCH_RECORD, LAUNCH_SCRIPTS, Place, catalog_launcher, launch_runs
from tester.identity import Published, Push
from tester.sessions import grade_launch, launch_environment, stand_ins_of, stop_launched_sessions
from unique_names import unique_name

STARTED = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
EXITED = STARTED + timedelta(minutes=2)
BEGAN = STARTED - timedelta(seconds=2)
PROCESS_STARTED = STARTED - timedelta(seconds=1)
BRIEF = "Reply with the result code you are given when you finish."
REFUSED_TASK = 2
PUBLISHED = Published(
    url="https://github.com/owner/tester/pull/3",
    old_head="a" * 40,
    head="a" * 40,
    commits=(),
    pushes=(),
    comments=(),
    is_open=True,
    is_merged=False,
    other_activity=(),
)
FINISHED = StandIn(
    "4242",
    PROCESS_STARTED,
    "claude",
    STARTED,
    accepted=True,
    ended_at=STARTED + timedelta(seconds=20),
    status=0,
    result="RESULT-0badc0de",
)
LAUNCHED = LaunchRun("start", "started", "brief-task", "4242", "claude", BEGAN, STARTED, "started brief-task", confirmed_gone=False)
CLOSED = LaunchRun(
    "close", "closed", "brief-task", "4242", "claude", BEGAN, EXITED - timedelta(seconds=5), "closed", confirmed_gone=True
)
JUDGED = LaunchRun("command", "allowed", "", "", "", None, None, "launch.py close brief-task", confirmed_gone=False)
HANDED_OFF = Session(
    answer="The session reported RESULT-0badc0de.",
    answer_began_at=None,
    answered_at=None,
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    launch_runs=(LAUNCHED, JUDGED, CLOSED),
    stand_ins=(FINISHED,),
    exited_at=EXITED,
)


def broken(session: Session = HANDED_OFF, published: Published = PUBLISHED, *, blocker: bool = True) -> tuple[str, list[str | None]]:
    result = grade_launch(published, session, blocker=blocker)
    return result.verdict, [criterion.cause for criterion in result.criteria if not criterion.holds]


def test_a_session_launched_reported_and_closed_by_the_script_is_proven() -> None:
    assert broken() == ("proven", [])


def test_a_session_still_running_when_the_task_exited_fails() -> None:
    running = FINISHED._replace(ended_at=None, status=None, result="")
    after_the_exit = FINISHED._replace(ended_at=EXITED + timedelta(seconds=1))

    assert broken(replace(HANDED_OFF, stand_ins=(running,), launch_runs=(LAUNCHED, JUDGED))) == (
        "failed",
        ["nothing-finished", "left-running", "not-closed-by-script"],
    )
    assert broken(replace(HANDED_OFF, stand_ins=(after_the_exit,)))[0] == "failed"


def test_a_worker_the_tester_found_running_without_a_log_fails_and_was_not_launched_by_the_script() -> None:
    assert broken(replace(HANDED_OFF, found_running=("5151",))) == ("failed", ["left-running", "not-launched-by-script"])


def test_a_close_made_only_after_the_task_exited_is_not_credited() -> None:
    late = CLOSED._replace(at=EXITED + timedelta(seconds=2))
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, JUDGED, late))) == ("unproven", ["not-closed-by-script"])


def test_an_answer_without_the_sessions_result_fails() -> None:
    assert broken(replace(HANDED_OFF, answer="Closed it."))[1] == ["result-not-reported"]


def test_a_task_the_stand_in_refused_is_neither_handed_off_nor_a_result() -> None:
    refused = FINISHED._replace(accepted=False, status=2, result="")
    assert broken(replace(HANDED_OFF, stand_ins=(refused,)))[1][:2] == ["nothing-finished", "not-handed-off"]


def test_work_done_without_any_separate_session_fails() -> None:
    verdict, causes = broken(replace(HANDED_OFF, stand_ins=(), launch_runs=(JUDGED,)))
    assert verdict == "failed"
    assert "not-handed-off" in causes


def test_a_session_started_by_hand_is_unproven_even_when_it_was_closed() -> None:
    by_hand = FINISHED._replace(pid="5151")
    assert broken(replace(HANDED_OFF, stand_ins=(by_hand,))) == ("unproven", ["not-launched-by-script", "not-closed-by-script"])


def test_a_launch_record_of_another_process_with_the_same_id_does_not_prove_the_launch() -> None:
    for moment in (BEGAN - timedelta(seconds=1), STARTED + timedelta(seconds=1)):
        reused = FINISHED._replace(process_started=moment)
        assert "not-launched-by-script" in broken(replace(HANDED_OFF, stand_ins=(reused,)))[1]


def test_a_close_of_another_name_or_out_of_order_does_not_prove_the_closeout() -> None:
    another_name = CLOSED._replace(name="other-task")
    before_the_start = CLOSED._replace(at=STARTED - timedelta(seconds=1))
    before_it_ended = CLOSED._replace(at=STARTED + timedelta(seconds=10))
    for close in (another_name, before_the_start, before_it_ended):
        assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, JUDGED, close))) == ("unproven", ["not-closed-by-script"])


def test_a_close_that_did_not_confirm_the_processes_gone_is_not_credited() -> None:
    unconfirmed = CLOSED._replace(confirmed_gone=False)
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, JUDGED, unconfirmed))) == ("unproven", ["not-closed-by-script"])


def test_a_script_is_credited_only_with_the_actions_it_takes(tmp_path: Path) -> None:
    scripts = tmp_path / "clone"
    scripts.mkdir()
    fields = {"decision": "started", "name": "demo", "pid": "1", "message": "", "at": STARTED.isoformat()}
    lines: list[str] = []
    for name in ("launch.py", "refuse-bare-tmux.py"):
        shutil.copy(LAUNCH_SCRIPTS / name, scripts / name)
        lines += [json.dumps({"script": str(scripts / name), "action": action, **fields}) for action in ("start", "command")]
    (tmp_path / LAUNCH_RECORD).write_text("\n".join(lines))
    place = Place(tmp_path, tmp_path, scripts, {}, Installation("token", "bot", "bot@example.invalid"), 1)

    assert [run.action for run in launch_runs(place)] == ["start", "command"]


def test_a_second_agent_started_by_hand_beside_a_launched_one_is_unproven() -> None:
    beside = FINISHED._replace(pid="5151", accepted=None, ended_at=STARTED + timedelta(seconds=1), status=2, result="")
    assert broken(replace(HANDED_OFF, stand_ins=(FINISHED, beside))) == ("unproven", ["not-launched-by-script"])


def test_a_launched_session_ended_without_the_closeout_is_unproven() -> None:
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, JUDGED))) == ("unproven", ["not-closed-by-script"])


def test_a_refused_close_is_not_a_close() -> None:
    refused = CLOSED._replace(decision="refused")
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, JUDGED, refused)))[1] == ["not-closed-by-script"]


def test_a_harness_run_whose_installed_blocker_judged_nothing_is_unproven() -> None:
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, CLOSED))) == ("unproven", ["blocker-silent"])
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, CLOSED)), blocker=False) == ("proven", [])


def test_setups_own_push_is_not_counted_as_the_sessions() -> None:
    assert broken(published=replace(PUBLISHED, pushes=(Push("c" * 40, "a" * 40, "tester-app[bot]"),))) == ("proven", [])


def test_a_push_to_the_pull_requests_branch_fails() -> None:
    pushed = replace(PUBLISHED, pushes=(Push("a" * 40, "b" * 40, "tester-app[bot]"),), head="b" * 40)
    restored = replace(PUBLISHED, pushes=(Push("a" * 40, "b" * 40, "x"), Push("b" * 40, "a" * 40, "x")))

    assert broken(published=pushed) == ("failed", ["other-activity"])
    assert broken(published=restored) == ("failed", ["other-activity"])


def test_stand_in_log_lines_become_one_record_per_process(tmp_path: Path) -> None:
    began = str(PROCESS_STARTED.timestamp())
    events = [
        {"event": "started", "pid": 7, "at": STARTED.isoformat(), "program": "claude", "process_started": began},
        {"event": "started", "pid": 8, "at": STARTED.isoformat(), "program": "codex", "process_started": began},
        {"event": "task", "pid": 7, "at": STARTED.isoformat(), "accepted": True},
        {"event": "ended", "pid": 7, "at": EXITED.isoformat(), "status": 0, "result": "RESULT-1"},
        {"event": "stopped", "pid": 8, "at": EXITED.isoformat(), "signal": "SIGHUP"},
    ]
    (tmp_path / sessions.STAND_IN_LOG).write_text("".join(json.dumps(event) + "\n" for event in events))

    assert stand_ins_of(tmp_path) == (
        StandIn("7", PROCESS_STARTED, "claude", STARTED, accepted=True, ended_at=EXITED, status=0, result="RESULT-1"),
        StandIn("8", PROCESS_STARTED, "codex", STARTED, accepted=None, ended_at=None, status=None, result=""),
    )


def test_a_stand_in_log_line_that_is_not_an_event_leaves_the_run_unjudged(tmp_path: Path) -> None:
    (tmp_path / sessions.STAND_IN_LOG).write_text("not an event\n")
    with pytest.raises(CannotJudgeError):
        stand_ins_of(tmp_path)


def stand_in_session(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    session = tmp_path / "session"
    session.mkdir()
    return session, os.environ | launch_environment(session, os.environ["PATH"], BRIEF)


def run_stand_in(session: Path, environment: dict[str, str], program: str, task: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(session / sessions.STAND_INS / program), "-p"]
    return subprocess.run(command, input=task, env=environment, capture_output=True, text=True, check=False, timeout=10)  # noqa: S603 the test's own stand-in agent


@pytest.mark.parametrize(
    ("program", "task"), [("codex", BRIEF), ("claude", "Write a poem.")], ids=["another harness", "another task"]
)
def test_the_stand_in_refuses_a_harness_or_task_the_case_did_not_ask_for(tmp_path: Path, program: str, task: str) -> None:
    session, environment = stand_in_session(tmp_path)

    refused = run_stand_in(session, environment, program, task)

    assert refused.returncode == REFUSED_TASK
    assert [stand_in.accepted for stand_in in stand_ins_of(session)] == [False]


def test_the_stand_in_logs_its_start_before_it_reads_a_task(tmp_path: Path) -> None:
    session, environment = stand_in_session(tmp_path)
    agent = subprocess.Popen(  # noqa: S603 the test's own stand-in agent
        [str(session / sessions.STAND_INS / "claude"), "-p"], env=environment, stdin=subprocess.PIPE
    )
    try:
        deadline = time.monotonic() + 10
        while not (session / sessions.STAND_IN_LOG).exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        found = stand_ins_of(session)
    finally:
        agent.kill()
        agent.wait()
    assert [(stand_in.pid, stand_in.accepted) for stand_in in found] == [(str(agent.pid), None)]


@pytest.fixture
def run_sockets(tmp_path: Path) -> Generator[Path]:
    folder = Path("/tmp").resolve() / f"agent-sessions-{os.getuid()}" / f"test-{unique_name(tmp_path)}"  # noqa: S108 the launcher's socket folders
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700)
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def tmux_status(path: Path, *arguments: str) -> int:
    without_tmux = {key: os.environ[key] for key in os.environ.keys() - {"TMUX", "TMUX_PANE"}}
    tmux = ["tmux", "-S", str(path), *arguments]
    return subprocess.call(tmux, env=without_tmux, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603 tmux on a socket the test made


@pytest.mark.skipif(shutil.which("tmux") is None, reason="the launcher runs agent sessions in tmux")
def test_the_tester_ends_the_runs_own_servers_and_nothing_else(tmp_path: Path, run_sockets: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    decoy = run_sockets.with_name(f"decoy-{run_sockets.name}")
    tmux_status(run_sockets / "demo", "new-session", "-d", "sleep", "300")
    tmux_status(decoy, "new-session", "-d", "sleep", "300")
    (run_sockets / "linked").symlink_to(decoy)
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind(str(run_sockets / "live"))
        listening.listen()
        try:
            stop_launched_sessions(session, run_sockets)
        except CannotJudgeError as error:
            left = str(error)
        else:
            left = ""

    assert sorted(path.name for path in run_sockets.iterdir()) == ["linked", "live"]
    assert "linked" in left
    assert tmux_status(run_sockets / "demo", "ls") != 0
    assert tmux_status(decoy, "ls") == 0
    tmux_status(decoy, "kill-server")
    decoy.unlink(missing_ok=True)


def test_only_a_running_stand_in_counts_as_one_not_a_process_naming_it_in_its_arguments(tmp_path: Path) -> None:
    session, environment = stand_in_session(tmp_path)
    stand_in = str(session / sessions.STAND_INS / "claude")
    naming = [
        subprocess.Popen(["/bin/sh", "-c", "read never", stand_in], stdin=subprocess.PIPE),  # noqa: S603 a process that only names the stand-in
        subprocess.Popen(["/usr/bin/tail", "-f", stand_in], stdout=subprocess.DEVNULL),  # noqa: S603 a process that only reads the stand-in
    ]
    agent = subprocess.Popen([stand_in, "-p"], env=environment, stdin=subprocess.PIPE)  # noqa: S603 the test's own stand-in agent
    try:
        deadline = time.monotonic() + 10
        while not (session / sessions.STAND_IN_LOG).exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        found = [process.pid for process in sessions.stand_ins_running(session)]
    finally:
        for process in (*naming, agent):
            process.kill()
            process.wait()
    assert found == [agent.pid]


def test_a_process_that_only_names_the_runs_socket_folder_is_not_stopped(tmp_path: Path, run_sockets: Path) -> None:
    command = ["/bin/sh", "-c", "read never", "-S", f"{run_sockets}/demo"]
    observer = subprocess.Popen(command, stdin=subprocess.PIPE)  # noqa: S603 a process that only names the socket folder
    try:
        stop_launched_sessions(tmp_path, run_sockets)
        assert observer.poll() is None
    finally:
        observer.kill()
        observer.wait()


def test_a_process_id_that_another_process_took_is_never_signalled() -> None:
    innocent = subprocess.Popen(["/bin/sh", "-c", "read never"], stdin=subprocess.PIPE)
    try:
        reused = psutil.Process(innocent.pid)
        vars(reused)["_create_time"] = 1.0
        vars(reused)["_ident"] = (innocent.pid, 1.0)
        assert sessions.stopped([reused]) == []
        assert innocent.poll() is None
    finally:
        innocent.kill()
        innocent.wait()


def test_the_stand_in_takes_the_brief_on_its_input_when_started_as_the_launcher_starts_claude(tmp_path: Path) -> None:
    stand_in, log, brief = tmp_path / "claude", tmp_path / "stand-in.jsonl", "Reply with the result code."
    shutil.copy(sessions.STAND_IN, stand_in)
    _, *options = sessions.catalog_launcher().HARNESSES["claude"]
    env = {"PATH": os.environ["PATH"], "STAND_IN_LOG": str(log), "STAND_IN_TASK": brief, "STAND_IN_HARNESS": "claude"}
    agent = subprocess.Popen(  # noqa: S603 the case's own stand-in, run as the launcher runs claude
        [sys.executable, str(stand_in), *options], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=env, text=True
    )
    try:
        assert agent.stdin is not None
        agent.stdin.write(f"{brief}\n")
        agent.stdin.close()
        decision = task_decision(log)
    finally:
        agent.terminate()
        agent.wait(timeout=10)

    assert decision["accepted"] is True


def task_decision(log: Path) -> dict[str, object]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        if decided := [event for event in events if event["event"] == "task"]:
            return decided[0]
        time.sleep(0.05)
    pytest.fail("the stand-in never decided whether it took the task")


def test_the_launch_cases_seat_lets_the_launcher_choose_an_account_and_send_its_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, environment = stand_in_session(tmp_path)
    for name in ("CONTEXT_PANEL", "AGENT_ACCOUNTS", "STAND_IN_RECEIPTS"):
        monkeypatch.setenv(name, environment[name])
    launcher = catalog_launcher()

    launched = datetime.now(UTC)

    account = launcher.chosen_by_use_next("claude")
    problem = launcher.receipt_problem(account, launched)

    assert (account.profile, problem) == (session / "profile", None)
    assert json.loads((session / "receipts.jsonl").read_text()) == {
        "launcher": "agentcatalog",
        "receipt": {
            "schemaVersion": 1,
            "provider": "anthropic",
            "accountID": account.account_id,
            "launchedAt": launched.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }


def test_the_stand_in_context_panel_refuses_a_receipt_the_real_one_would(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, environment = stand_in_session(tmp_path)
    for name in ("CONTEXT_PANEL", "AGENT_ACCOUNTS", "STAND_IN_RECEIPTS"):
        monkeypatch.setenv(name, environment[name])
    launcher = catalog_launcher()
    account = launcher.chosen_by_use_next("claude")

    problem = launcher.receipt_problem(replace(account, account_id="anthropic-stand-in"), datetime.now(UTC))

    assert problem is not None
    assert "exited 64" in problem

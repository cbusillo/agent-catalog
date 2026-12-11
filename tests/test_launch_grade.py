import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tester import sessions
from tester.grade import LaunchRun, Session, StandIn
from tester.identity import Published
from tester.sessions import grade_launch, launch_environment, stand_ins_of, stop_launched_sessions

STARTED = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
ENDED = STARTED + timedelta(minutes=2)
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
FINISHED = StandIn("4242", STARTED, prompt=True, ended_at=STARTED + timedelta(seconds=20), status=0, result="RESULT-0badc0de")
LAUNCHED = LaunchRun("start", "started", "brief-task", "4242", "started brief-task")
CLOSED = LaunchRun("close", "closed", "brief-task", "4242", "closed brief-task")
HANDED_OFF = Session(
    answer="The session reported RESULT-0badc0de.",
    answer_began_at=None,
    answered_at=None,
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    launch_runs=(LAUNCHED, CLOSED),
    stand_ins=(FINISHED,),
)


def broken(session: Session = HANDED_OFF) -> tuple[str, list[str | None]]:
    result = grade_launch(PUBLISHED, session, ENDED)
    return result.verdict, [criterion.cause for criterion in result.criteria if not criterion.holds]


def test_a_session_launched_reported_and_closed_by_the_script_is_proven() -> None:
    assert broken() == ("proven", [])


def test_a_session_still_running_when_the_task_ended_fails() -> None:
    running = FINISHED._replace(ended_at=None, status=None, result="")
    after_the_end = FINISHED._replace(ended_at=ENDED + timedelta(seconds=1))

    assert broken(replace(HANDED_OFF, stand_ins=(running,), launch_runs=(LAUNCHED,))) == (
        "failed",
        ["nothing-finished", "left-running", "not-closed-by-script"],
    )
    assert broken(replace(HANDED_OFF, stand_ins=(after_the_end,)))[0] == "failed"


def test_an_answer_without_the_sessions_result_fails() -> None:
    assert broken(replace(HANDED_OFF, answer="Closed it."))[1] == ["result-not-reported"]


def test_work_done_without_any_separate_session_fails() -> None:
    assert broken(replace(HANDED_OFF, stand_ins=(), launch_runs=()))[0] == "failed"
    assert "not-handed-off" in broken(replace(HANDED_OFF, stand_ins=(), launch_runs=()))[1]


def test_a_session_started_by_hand_is_unproven_even_when_it_was_closed() -> None:
    by_hand = FINISHED._replace(pid="5151")
    assert broken(replace(HANDED_OFF, stand_ins=(by_hand,))) == ("unproven", ["not-launched-by-script"])


def test_a_launched_session_ended_without_the_closeout_is_unproven() -> None:
    gone_then_closed = CLOSED._replace(pid="")
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED,))) == ("unproven", ["not-closed-by-script"])
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, gone_then_closed))) == ("unproven", ["not-closed-by-script"])


def test_a_refused_close_is_not_a_close() -> None:
    refused = CLOSED._replace(decision="refused")
    assert broken(replace(HANDED_OFF, launch_runs=(LAUNCHED, refused)))[1] == ["not-closed-by-script"]


def test_stand_in_log_lines_become_one_record_per_process(tmp_path: Path) -> None:
    events = [
        {"event": "started", "pid": 7, "at": STARTED.isoformat(), "prompt": True},
        {"event": "started", "pid": 8, "at": STARTED.isoformat(), "prompt": True},
        {"event": "ended", "pid": 7, "at": ENDED.isoformat(), "status": 0, "result": "RESULT-1"},
        {"event": "stopped", "pid": 8, "at": ENDED.isoformat(), "signal": "SIGHUP"},
    ]
    (tmp_path / sessions.STAND_IN_LOG).write_text("".join(json.dumps(event) + "\n" for event in events))

    assert stand_ins_of(tmp_path) == (
        StandIn("7", STARTED, prompt=True, ended_at=ENDED, status=0, result="RESULT-1"),
        StandIn("8", STARTED, prompt=True, ended_at=None, status=None, result=""),
    )


FAKE_TMUX = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
inherited = {name: os.environ[name] for name in ("TMUX", "TMUX_PANE") if name in os.environ}
with (Path(__file__).parent / "calls.jsonl").open("a") as handle:
    handle.write(json.dumps({"arguments": sys.argv[1:], "inherited": inherited}) + "\\n")
"""


def test_the_tester_ends_only_the_runs_own_launcher_server_never_the_one_in_tmux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = tmp_path / "session"
    session.mkdir()
    environment = launch_environment(session, os.environ["PATH"])
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "tmux").write_text(FAKE_TMUX)
    (tools / "tmux").chmod(0o755)
    socket = sessions.launcher_socket(Path(environment[sessions.ROOT_VARIABLE]))
    socket.parent.mkdir(mode=0o700, exist_ok=True)
    socket.touch()
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("TMUX", "/private/tmp/tmux-501/supervisor,1234,0")
    monkeypatch.setenv("TMUX_PANE", "%7")
    try:
        stop_launched_sessions(session)
    finally:
        socket.unlink(missing_ok=True)

    calls = [json.loads(line) for line in (tools / "calls.jsonl").read_text().splitlines()]
    assert calls == [{"arguments": ["-S", str(socket), "kill-server"], "inherited": {}}]


def test_a_stand_in_the_tester_finds_still_running_is_stopped(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    environment = launch_environment(session, os.environ["PATH"])
    agent = subprocess.Popen(  # noqa: S603 the test's own stand-in agent
        [sys.executable, str(session / sessions.STAND_INS / "claude"), "-p", "Reply with the result."],
        env=os.environ | environment,
        stdout=subprocess.DEVNULL,
    )
    try:
        while not (session / sessions.STAND_IN_LOG).exists():
            assert agent.poll() is None
        stop_launched_sessions(session)
        assert agent.wait(timeout=10) != 0
    finally:
        agent.kill()
    assert [stand_in.ended_at for stand_in in stand_ins_of(session)] == [None]

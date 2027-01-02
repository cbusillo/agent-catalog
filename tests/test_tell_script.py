import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from test_launch_script import (
    CLAUDE_ACCOUNT,
    CODEX_ACCOUNT,
    CONTEXT_PANEL,
    FAILED,
    REFUSED,
    Seat,
    end_every_server,
    entry,
    is_alive,
    needs_tmux,
    tmux_on,
)

CATALOG = Path(__file__).resolve().parents[1]
SCRIPTS = CATALOG / "skills" / "launch" / "scripts"
HEAR = SCRIPTS / "hear.py"
LOOK = SCRIPTS / "look.py"
NOT_YET = 3
CODEX_CONVERSATION = "01a2bf1a-fe66-74c0-84bc-b6aefcd9647c"
CODEX_LIMIT = {
    "timestamp": "2026-12-28T12:00:00.000Z",
    "type": "event_msg",
    "payload": {
        "type": "task_complete",
        "turn_id": "turn-2",
        "last_agent_message": None,
        "error": {"message": "No room", "codex_error_info": "usage_limit_exceeded"},
    },
}
CLAUDE_LIMIT = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "quotaLimits": {"status": "rejected"}}
WITHIN_SECONDS = 10
AT_ONCE_SECONDS = 3
THE_START_AND_ONE_MESSAGE = 2
UV = f'#!/bin/sh\n[ "$1 $2 $3" = "run --script --quiet" ] || exit 64\nshift 3\nexec "{sys.executable}" "$@"\n'
BUILDER = f"""#!{sys.executable}
import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

words = sys.argv[1:]
prompt = sys.stdin.read()
desk = Path(os.environ["BUILDER_DESK"])
if words[0] == "exec":
    home = Path(os.environ["CODEX_HOME"])
    hooks = tomllib.loads((home / "config.toml").read_text())["hooks"]
    transcript = home / "sessions" / "2026" / "rollout-2026-01-01T00-00-00-{CODEX_CONVERSATION}.jsonl"
else:
    hooks = json.loads(Path(words[words.index("--settings") + 1]).read_text())["hooks"]
    named = words[words.index("--resume" if "--resume" in words else "--session-id") + 1]
    transcript = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-a-folder" / f"{{named}}.jsonl"
transcript.parent.mkdir(parents=True, exist_ok=True)


def write(text):
    if not (desk / "writes-no-transcript").exists():
        with transcript.open("a") as lines:
            lines.write(json.dumps({{"text": text}}) + "\\n")


def hook(event, **given):
    command = hooks[event][0]["hooks"][0]["command"]
    asked = json.dumps({{"hook_event_name": event, **given}})
    said = subprocess.run(["/bin/sh", "-c", command], input=asked, capture_output=True, text=True, check=True).stdout
    return json.loads(said) if said.strip() else {{}}


with (desk / "runs").open("a") as runs:
    names = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTHROPIC_API_KEY", "TMUX", "AGENT_SEAT_WATCH")
    seen = {{name: os.environ.get(name) for name in names}}
    runs.write(json.dumps({{"words": words, "prompt": prompt, "pid": os.getpid(), "cwd": os.getcwd(), "seen": seen}}) + "\\n")
write(prompt)
while True:
    while not (desk / "may-end").exists():
        if not (desk / "mid-step").exists():
            told = hook("PostToolUse")
            if told:
                write(told["hookSpecificOutput"]["additionalContext"])
        time.sleep(0.05)
    answer = (desk / "answer").read_text() if (desk / "answer").exists() else "Done."
    told = hook("Stop", last_assistant_message=answer)
    if told.get("decision") != "block":
        break
    write(told["reason"])
print(answer)
"""


class Desk(Seat):
    def env(self, **extra: str) -> dict[str, str]:
        return super().env(BUILDER_DESK=str(self.folder), **extra)

    def start(self, harness: str, name: str = "demo", **extra: str) -> None:
        started = self.launch(
            "start", name, "--brief", "brief.md", "--harness", harness, "--because", "a test", "--issue", "73", **extra
        )
        assert started.returncode == 0, started.stdout
        self.runs_of_the_builder(1)

    def runs_of_the_builder(self, at_least: int) -> list[dict[str, Any]]:
        deadline = time.monotonic() + WITHIN_SECONDS
        while True:
            path = self.folder / "runs"
            runs = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
            if len(runs) >= at_least or time.monotonic() > deadline:
                return runs
            time.sleep(0.05)

    def tell(self, text: str, *more: str, name: str = "demo", **extra: str) -> subprocess.CompletedProcess[str]:
        (self.folder / "message.md").write_text(text)
        return self.launch("tell", name, "message.md", *more, **extra)

    def files(self, name: str = "demo") -> Path:
        return Path(self.record(name)["files"])

    def transcript(self, name: str = "demo") -> str:
        record = self.record(name)
        folder = self.files(name) / "sessions" if record["harness"] == "codex" else self.profiles / "claude-work" / "projects"
        return "".join(path.read_text() for path in sorted(folder.rglob("*.jsonl")))

    def ended(self, name: str = "demo") -> None:
        self.let_the_agent_end(name)
        deadline = time.monotonic() + WITHIN_SECONDS
        while "running" in self.launch("status", name).stdout.splitlines()[0] and time.monotonic() < deadline:
            time.sleep(0.05)

    def lose_server(self) -> None:
        record = self.record()
        tmux_on(Path(record["socket"]), "kill-server").check_returncode()
        deadline = time.monotonic() + WITHIN_SECONDS
        while is_alive(record["server_pid"]) and time.monotonic() < deadline:
            time.sleep(0.05)

    def change_pick(self, harness: str) -> Path:
        original = CLAUDE_ACCOUNT if harness == "claude" else CODEX_ACCOUNT
        chosen = original | {"id": f"{original['provider']}-second", "configurationID": "next", "label": "second"}
        self.use_next(chosen, picks=(chosen["id"],))
        profile = Path(self.profile("second"))
        self.seat_file(entry(chosen, str(profile)))
        if harness == "claude":
            (profile / "projects").symlink_to(self.profiles / "claude-work" / "projects")
        else:
            (profile / "auth.json").touch()
        return profile

    def asks(self, question: str) -> None:
        (self.folder / "answer").write_text(question)
        self.let_the_agent_end()


@pytest.fixture
def desk(tmp_path: Path) -> Generator[Desk]:
    made = Desk(tmp_path)
    made.tools.mkdir()
    for program, script in (("claude", BUILDER), ("codex", BUILDER), ("context-panel", CONTEXT_PANEL), ("uv", UV)):
        made.stand_in(program, script)
    made.stand_in("gh", "#!/bin/sh\nexit 1\n")
    made.has_a_bot()
    made.has_a_claude_and_a_codex_account()
    (tmp_path / "brief.md").write_text("Work through the steps.\n")
    yield made
    (tmp_path / "may-end").touch()
    (tmp_path / "mid-step").unlink(missing_ok=True)
    end_every_server(made)


both = pytest.mark.parametrize("harness", ["claude", "codex"])


@needs_tmux
@both
def test_a_running_builder_takes_a_message_after_its_step_in_the_run_it_was_already_in(desk: Desk, harness: str) -> None:
    desk.start(harness)

    told = desk.tell("Use GREEN from now on.")

    assert (told.returncode, told.stdout.split(":")[0]) == (0, "delivered tell-" + told.stdout.split("tell-")[1][:8] + " to demo")
    assert "From the seat that started you (tell-" in desk.transcript()
    assert "Use GREEN from now on." in desk.transcript()
    assert len(desk.runs_of_the_builder(1)) == 1
    assert "running" in desk.launch("status", "demo").stdout


@needs_tmux
def test_tell_never_says_delivered_while_the_builder_is_in_a_step_and_has_not_taken_it(desk: Desk) -> None:
    (desk.folder / "mid-step").touch()
    desk.start("codex")

    told = desk.tell("Use GREEN from now on.", "--within", "1")
    (desk.folder / "mid-step").unlink()
    again = desk.tell("Use GREEN from now on.")

    assert told.returncode == NOT_YET
    assert "not delivered yet: demo is in the middle of a step" in told.stdout
    assert "delivered" not in told.stdout.replace("not delivered yet", "")
    assert again.returncode == 0
    assert "was already told this text at" in again.stdout
    assert desk.transcript().count("Use GREEN from now on.") == 1


@needs_tmux
def test_a_message_the_builder_was_handed_but_its_transcript_never_shows_is_unknown_not_delivered(desk: Desk) -> None:
    (desk.folder / "writes-no-transcript").touch()
    desk.start("codex")

    told = desk.tell("Use GREEN from now on.", "--within", "2")

    assert told.returncode == FAILED
    assert told.stdout.startswith("UNKNOWN: tell-")
    assert "its transcript did not show it within 2 seconds" in told.stdout


@needs_tmux
@both
def test_an_ended_builder_continues_its_own_conversation_on_its_own_login_with_the_message(desk: Desk, harness: str) -> None:
    desk.start(harness, ANTHROPIC_API_KEY="the-callers-key")
    first_pid = desk.record()["pid"]
    desk.ended()

    told = desk.tell("One more step: add the heading.")

    first, second = desk.runs_of_the_builder(2)
    assert told.returncode == 0, told.stdout
    assert "it had ended, and continues with it" in told.stdout
    assert second["prompt"].endswith("One more step: add the heading.\n")
    assert second["prompt"].startswith("From the seat that started you (tell-")
    assert (second["seen"], second["cwd"]) == (
        first["seen"] | {"ANTHROPIC_API_KEY": first["seen"]["ANTHROPIC_API_KEY"]},
        first["cwd"],
    )
    assert second["seen"]["TMUX"] is None
    if harness == "claude":
        conversation = first["words"][first["words"].index("--session-id") + 1]
        assert second["words"][-2:] == ["--resume", conversation]
        assert second["words"][:-2] == first["words"][:-2]
    else:
        assert second["words"] == ["exec", "resume", *first["words"][1:], CODEX_CONVERSATION]
    assert desk.record()["pid"] == str(second["pid"]) != first_pid
    assert len(desk.transcript().split("From the seat that started you")) == THE_START_AND_ONE_MESSAGE


@needs_tmux
def test_a_builder_that_ended_keeps_its_earlier_output_when_it_is_continued(desk: Desk) -> None:
    (desk.folder / "answer").write_text("The first result.")
    desk.start("codex")
    desk.ended()
    (desk.folder / "answer").write_text("The second result.")

    desk.tell("One more step.")
    desk.ended()
    closed = desk.launch("close", "demo")

    assert closed.returncode == 0, closed.stdout
    kept = (desk.root / "demo.log").read_text()
    assert kept.index("The first result.") < kept.index("The second result.")


@needs_tmux
def test_telling_the_same_text_twice_gives_the_builder_one_message_and_says_when_it_was_first_told(desk: Desk) -> None:
    desk.start("codex")

    first = desk.tell("Use GREEN from now on.")
    second = desk.tell("Use GREEN from now on.")

    assert (first.returncode, second.returncode) == (0, 0)
    assert "demo was already told this text at 20" in second.stdout
    assert "so it was not told again" in second.stdout
    assert desk.transcript().count("Use GREEN from now on.") == 1
    assert len(desk.runs_of_the_builder(1)) == 1


@needs_tmux
def test_a_message_that_is_waiting_as_the_builder_finishes_keeps_it_working_instead_of_being_left_unread(desk: Desk) -> None:
    (desk.folder / "mid-step").touch()
    desk.start("codex")
    waiting = desk.tell("Check the heading before you end.", "--within", "1")

    desk.ended()

    assert waiting.returncode == NOT_YET
    assert "Check the heading before you end." in desk.transcript()
    assert len(desk.runs_of_the_builder(1)) == 1
    assert list((desk.files() / "told").iterdir()) == []


@needs_tmux
def test_a_closed_builder_is_not_reopened_by_a_message(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.launch("close", "demo")

    told = desk.tell("One more step.")

    assert told.returncode == REFUSED
    assert "a closed builder is not reopened" in told.stdout
    assert len(desk.runs_of_the_builder(1)) == 1
    assert not (desk.files() / "told").exists()


@needs_tmux
def test_a_builder_whose_state_is_unknown_is_left_no_message_it_might_take_later(desk: Desk) -> None:
    desk.start("codex")
    socket = Path(desk.record()["socket"])
    socket.rename(socket.with_name("moved"))

    told = desk.tell("Use GREEN from now on.")

    assert told.returncode == FAILED
    assert told.stdout.startswith("UNKNOWN: demo was told nothing, because whether it runs is unknown")
    assert not (desk.files() / "told").exists()


@needs_tmux
def test_a_builder_started_with_no_account_is_refused_by_tell_with_the_reason(desk: Desk) -> None:
    desk.stand_in("claude", "#!/bin/sh\ncat > /dev/null\nsleep 30\n")
    started = desk.launch("start", "demo", "--brief", "brief.md", "--harness", "claude", AGENT_ACCOUNTS="")

    told = desk.tell("Use GREEN from now on.")

    assert started.returncode == 0, started.stdout
    assert told.returncode == REFUSED
    assert "demo has no folder of its own to be told in" in told.stdout


@pytest.mark.parametrize("text", ["", "  \n", "x" * 4001])
def test_a_message_that_is_empty_or_too_long_to_arrive_whole_is_refused_before_anything_is_left(desk: Desk, text: str) -> None:
    told = desk.tell(text)

    assert told.returncode == REFUSED
    assert "a builder takes 1 to 4000 whole" in told.stdout


def test_tell_refuses_a_builder_the_launcher_never_started(desk: Desk) -> None:
    told = desk.tell("Use GREEN from now on.", name="never-started")

    assert told.returncode == REFUSED
    assert "no session named never-started was started with launch.py start" in told.stdout


@needs_tmux
@both
def test_a_builder_that_ends_on_a_question_is_shown_as_asking_until_it_is_answered(desk: Desk, harness: str) -> None:
    desk.start(harness)
    desk.asks("I did step 1.\n\nQUESTION: which colour?")
    desk.ended()

    asking = desk.launch("status", "demo")
    waited = desk.launch("wait", "demo")
    (desk.folder / "answer").write_text("All done with BLUE.")
    answered = desk.tell("BLUE.")
    desk.ended()
    after = desk.launch("status", "demo")

    assert asking.stdout.startswith("demo: asks\n")
    assert "QUESTION: which colour?\nAnswer it with: launch.py tell demo FILE" in asking.stdout
    assert waited.stdout.startswith("demo needs you: it asks.\ndemo: asks\n")
    assert answered.returncode == 0, answered.stdout
    assert after.stdout.startswith("demo: ended\n")
    assert "All done with BLUE." in after.stdout
    assert desk.runs().pop()["decision"] == "ended"


@needs_tmux
def test_a_finished_builder_that_only_mentions_a_question_is_ended_not_asking(desk: Desk) -> None:
    desk.start("codex")
    desk.asks("QUESTION: which colour? I found the answer in the brief: BLUE.\nAll done.")
    desk.ended()

    assert desk.launch("status", "demo").stdout.startswith("demo: ended\n")


def heard(folder: Path, event: str, **given: str) -> dict[str, Any]:
    asked = json.dumps({"hook_event_name": event, **given})
    done = subprocess.run([sys.executable, str(HEAR), str(folder)], input=asked, capture_output=True, text=True, check=True)  # noqa: S603 the catalog's own hook
    return json.loads(done.stdout) if done.stdout else {}


def leave(folder: Path, name: str, text: str, age: float) -> None:
    (folder / "told").mkdir(exist_ok=True)
    (folder / "told" / f"{name}.md").write_text(text)
    moment = time.time() - age
    os.utime(folder / "told" / f"{name}.md", (moment, moment))


def test_the_hook_hands_over_one_message_a_step_oldest_first_so_two_long_ones_are_never_cut_short_together(tmp_path: Path) -> None:
    leave(tmp_path, "tell-b", "second", age=1)
    leave(tmp_path, "tell-a", "first", age=5)

    first = heard(tmp_path, "PostToolUse")
    second = heard(tmp_path, "PostToolUse")

    assert first == {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "first"}}
    assert second == {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "second"}}
    assert heard(tmp_path, "PostToolUse") == {}
    assert sorted(path.name for path in (tmp_path / "heard").iterdir()) == ["tell-a.md", "tell-b.md"]


def test_a_message_waiting_as_the_turn_ends_continues_the_turn_and_the_answer_before_it_is_not_a_question(tmp_path: Path) -> None:
    leave(tmp_path, "tell-a", "check the heading", age=1)

    said = heard(tmp_path, "Stop", last_assistant_message="QUESTION: which colour?")

    assert said == {"decision": "block", "reason": "check the heading"}
    assert not (tmp_path / "question.md").exists()


@pytest.mark.parametrize("last_line", ["QUESTION: which colour?", "**QUESTION:** which colour?", "> QUESTION: which colour?"])
def test_a_question_marked_in_bold_or_quoted_on_the_last_line_still_counts(tmp_path: Path, last_line: str) -> None:
    heard(tmp_path, "Stop", last_assistant_message=f"I did step 1.\n\n{last_line}\n")

    assert (tmp_path / "question.md").read_text().endswith(f"{last_line}\n")


def test_a_later_turn_that_ends_without_a_question_clears_the_earlier_one(tmp_path: Path) -> None:
    heard(tmp_path, "Stop", last_assistant_message="QUESTION: which colour?")

    heard(tmp_path, "Stop", last_assistant_message="All done.")

    assert not (tmp_path / "question.md").exists()


@needs_tmux
def test_wait_returns_at_once_when_a_builder_has_already_ended_and_prints_what_status_would(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()

    began = time.monotonic()
    waited = desk.launch("wait", "demo")

    assert time.monotonic() - began < AT_ONCE_SECONDS
    assert waited.returncode == 0
    assert waited.stdout == f"demo needs you: it ended.\n{desk.launch('status', 'demo').stdout}"


@needs_tmux
def test_wait_keeps_waiting_while_every_builder_runs_and_returns_within_seconds_of_one_ending(desk: Desk) -> None:
    desk.start("codex")
    command = [sys.executable, str(desk.script), "wait", "demo"]
    waiting = subprocess.Popen(command, cwd=desk.folder, env=desk.env(), stdout=subprocess.PIPE, text=True)  # noqa: S603 the catalog's own launcher
    time.sleep(4)
    still_waiting = waiting.poll() is None

    desk.ended()
    said, _ = waiting.communicate(timeout=WITHIN_SECONDS)

    assert still_waiting
    assert said.startswith("demo needs you: it ended.\n")


@needs_tmux
def test_wait_returns_for_a_builder_it_cannot_read_instead_of_waiting_on_it_forever(desk: Desk) -> None:
    desk.start("codex")
    socket = Path(desk.record()["socket"])
    socket.rename(socket.with_name("moved"))

    waited = desk.launch("wait", "demo")

    assert waited.stdout.startswith("demo needs you: it cannot be read.\ndemo: unknown: its tmux server does not answer")
    assert is_alive(desk.record()["pid"])


@needs_tmux
def test_wait_is_not_woken_by_another_seats_builder_or_by_one_it_was_not_asked_about(desk: Desk) -> None:
    checkout = desk.folder / "checkout"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)  # noqa: S603, S607 git on a folder the test made
    desk.start("codex", name="theirs")
    desk.ended("theirs")
    (desk.root / "theirs.json").write_text(json.dumps(desk.record("theirs") | {"seat": "/another/seat/.git"}))

    named = desk.launch("wait", "theirs")
    mine = desk.launch("wait", AGENT_SEAT=str(checkout))

    assert named.stdout.startswith("theirs needs you: it ended.")
    assert mine.stdout == "no builder of this seat is open, so there is nothing to wait for\n"


def test_wait_from_a_folder_that_names_no_seat_refuses_instead_of_taking_every_seats_builders(desk: Desk) -> None:
    waited = desk.launch("wait")

    assert waited.returncode == REFUSED
    assert "this folder names no seat" in waited.stdout


def test_wait_with_no_open_builder_says_so_instead_of_waiting_forever(desk: Desk) -> None:
    checkout = desk.folder / "checkout"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)  # noqa: S603, S607 git on a folder the test made

    waited = desk.launch("wait", AGENT_SEAT=str(checkout))

    assert (waited.returncode, waited.stdout) == (0, "no builder of this seat is open, so there is nothing to wait for\n")


@contextmanager
def a_running_watch(desk: Desk) -> Generator[dict[str, str]]:
    seat = desk.folder / "seat"
    subprocess.run(["git", "init", "-q", str(seat)], check=True)  # noqa: S603, S607 git on a folder the test made
    with (desk.folder / "watch").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield {"AGENT_SEAT": str(seat), "AGENT_SEAT_WATCH": held.name}


def answer_at_once(desk: Desk, *names: str, **extra: str) -> subprocess.CompletedProcess[str] | None:
    command = [sys.executable, str(desk.script), "wait", *names]
    seat = desk.env(**extra)
    try:
        return subprocess.run(  # noqa: S603 the catalog's own launcher
            command, cwd=desk.folder, env=seat, capture_output=True, text=True, timeout=AT_ONCE_SECONDS, check=False
        )
    except subprocess.TimeoutExpired:
        return None


@needs_tmux
@pytest.mark.parametrize("names", [(), ("demo",)])
def test_wait_does_not_hold_the_turn_of_a_codex_seat_whose_own_watch_wakes_it(desk: Desk, names: tuple[str, ...]) -> None:
    with a_running_watch(desk) as seat:
        desk.start("codex", **seat)

        waited = answer_at_once(desk, *names, **seat)

    assert waited is not None
    assert waited.returncode == 0
    assert waited.stdout.startswith("still running: demo. This seat's own watch is running and wakes it")
    assert is_alive(desk.record()["pid"])


@needs_tmux
def test_a_running_watch_does_not_hide_a_builder_that_already_needs_its_seat(desk: Desk) -> None:
    with a_running_watch(desk) as seat:
        desk.start("codex", **seat)
        desk.ended()

        assert desk.launch("wait", **seat).stdout.startswith("demo needs you: it ended.")


@needs_tmux
@pytest.mark.parametrize("watch", ["stopped", "gone", "never there"])
def test_wait_still_waits_where_no_watch_runs_as_in_claude_code_or_a_plain_shell(desk: Desk, watch: str) -> None:
    with a_running_watch(desk) as seat:
        desk.start("codex", **seat)
    if watch == "gone":
        Path(seat["AGENT_SEAT_WATCH"]).unlink()
    if watch == "never there":
        del seat["AGENT_SEAT_WATCH"]

    assert answer_at_once(desk, **seat) is None


@needs_tmux
def test_wait_still_waits_for_another_seats_builder_which_this_watch_never_reports(desk: Desk) -> None:
    with a_running_watch(desk) as seat:
        desk.start("codex", **seat)
        (desk.root / "demo.json").write_text(json.dumps(desk.record() | {"seat": "/another/seat/.git"}))

        assert answer_at_once(desk, "demo", **seat) is None


@needs_tmux
@both
def test_a_builder_does_not_take_its_seats_watch_for_its_own(desk: Desk, harness: str) -> None:
    with a_running_watch(desk) as seat:
        desk.start(harness, **seat)
        desk.ended()
        (desk.folder / "may-end").unlink()
        desk.tell("Go on.", **seat)

        runs = desk.runs_of_the_builder(THE_START_AND_ONE_MESSAGE)

    assert [run["seen"]["AGENT_SEAT_WATCH"] for run in runs] == [None, None]


def test_wait_refuses_a_name_that_is_no_open_builder(desk: Desk) -> None:
    waited = desk.launch("wait", "never-started")

    assert waited.returncode == REFUSED
    assert "never-started is no open builder" in waited.stdout


@needs_tmux
def test_look_lists_a_builder_that_asks_as_asking_not_ended_and_says_how_to_answer_it(desk: Desk) -> None:
    desk.start("codex")
    desk.asks("QUESTION: which colour?")
    desk.ended()

    command = [sys.executable, str(LOOK)]
    looked = subprocess.run(command, cwd=desk.folder, env=desk.env(), capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own script

    [builder] = [line for line in looked.stdout.splitlines() if " codex " in line]
    assert builder.split()[:2] == ["asks", "demo"]
    assert "waits for an answer: launch.py tell demo FILE" in builder


@needs_tmux
@both
def test_a_builder_is_told_at_its_start_how_a_message_reaches_it_and_how_to_ask(desk: Desk, harness: str) -> None:
    desk.start(harness)

    if harness == "codex":
        told = tomllib.loads((desk.files() / "config.toml").read_text())["developer_instructions"]
    else:
        told = (desk.files() / "DIRECTION.md").read_text()
    assert "Such a message begins `From the seat that started you`" in told
    assert "end your turn with the question and begin your last line with `QUESTION:`" in told


@needs_tmux
def test_another_codex_session_in_a_builders_home_is_never_continued_in_its_place(desk: Desk) -> None:
    desk.start("codex")
    later = desk.files() / "sessions" / "2026" / "rollout-2026-02-02T00-00-00-ffffffff-0000-0000-0000-000000000000.jsonl"
    later.write_text("another session\n")
    desk.ended()

    desk.tell("One more step.")

    assert desk.runs_of_the_builder(2)[1]["words"][-1] == CODEX_CONVERSATION


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_an_unanswered_question_survives_a_builder_that_cannot_be_continued(desk: Desk, harness: str) -> None:
    desk.start(harness)
    desk.asks("QUESTION: which colour?")
    desk.ended()
    desk.lose_server()
    desk.use_next(picks=())

    told = desk.tell("BLUE.", "--use-next")

    assert told.returncode == REFUSED, told.stdout
    assert "Use next names no" in told.stdout
    assert not list((desk.files() / "told").iterdir())
    assert (desk.files() / "question.md").read_text().startswith("QUESTION: which colour?")
    assert len(desk.runs_of_the_builder(1)) == 1


@needs_tmux
def test_a_message_the_builder_took_is_not_given_again_by_itself_when_no_transcript_shows_it(desk: Desk) -> None:
    desk.start("codex")
    desk.tell("First.")
    (desk.folder / "writes-no-transcript").touch()

    told = desk.tell("Post the note.", "--within", "4")
    desk.ended()
    status = desk.launch("status", "demo").stdout

    assert told.returncode != 0
    assert status.startswith("demo: ended")
    assert len(desk.runs_of_the_builder(1)) == 1


@needs_tmux
@both
def test_a_lost_server_can_continue_the_same_builder_and_deliver_an_answer_only_once(desk: Desk, harness: str) -> None:
    desk.start(harness)
    desk.asks("QUESTION: which colour?")
    desk.ended()
    before = desk.record()
    desk.lose_server()
    (desk.folder / "answer").write_text("Done.")

    assert desk.tell("Blue, please.").returncode == 0
    desk.ended()
    assert desk.tell("Blue, please.").returncode == 0

    first, second = desk.runs_of_the_builder(2)
    after = desk.record()
    assert after["issue"] == "#73"
    assert after["server_pid"] != before["server_pid"]
    assert after["pid"] == str(second["pid"])
    assert all(after[key] == before[key] for key in ("conversation", "cwd", "files", "continues", "issue", "seat"))
    assert first["seen"] == second["seen"]
    assert second["cwd"] == first["cwd"]
    assert desk.transcript().count("Blue, please.") == 1
    assert desk.launch("close", "demo").returncode == 0


@needs_tmux
def test_a_pid_reused_after_a_reboot_does_not_prevent_recovery(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.lose_server()
    reused = desk.record() | {"pid": str(os.getpid())}
    (desk.root / "demo.json").write_text(json.dumps(reused))
    assert desk.tell("Continue.").returncode == FAILED

    (desk.root / "demo.json").write_text(json.dumps(reused | {"boot": "00000000-0000-0000-0000-000000000001"}))

    assert desk.tell("Continue.").returncode == 0
    assert desk.record()["boot"] == reused["boot"]
    assert desk.record()["pid"] == str(desk.runs_of_the_builder(2)[1]["pid"])


@needs_tmux
def test_a_lost_answer_to_a_restart_cannot_launch_a_second_copy(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.lose_server()
    (desk.folder / "may-end").unlink()
    desk.stand_in("tmux", f'#!/bin/sh\n{shutil.which("tmux")} "$@" >/dev/null\n')

    assert desk.tell("Continue.").returncode == FAILED
    assert desk.tell("Continue.").returncode == FAILED
    assert desk.launch("close", "demo").returncode == FAILED
    assert len(desk.runs_of_the_builder(2)) == THE_START_AND_ONE_MESSAGE


@needs_tmux
@both
def test_an_account_change_cannot_interrupt_a_running_builder_or_leave_it_a_message(desk: Desk, harness: str) -> None:
    desk.start(harness)

    told = desk.tell("Continue.", "--use-next")

    assert told.returncode == REFUSED
    assert not (desk.files() / "told").exists()
    assert len(desk.runs_of_the_builder(1)) == 1


@needs_tmux
@both
def test_an_explicit_account_change_after_server_loss_also_applies_to_the_next_resume(desk: Desk, harness: str) -> None:
    desk.start(harness)
    desk.ended()
    desk.lose_server()
    profile = desk.change_pick(harness)

    told = desk.tell("Continue.", "--use-next")
    assert told.returncode == 0, told.stdout
    desk.ended()
    assert desk.tell("One more.").returncode == 0

    first, second, third = desk.runs_of_the_builder(3)
    assert first["cwd"] == second["cwd"] == third["cwd"]
    assert second["words"] == third["words"]
    assert second["seen"] == third["seen"]
    assert [receipt["accountID"] for receipt in desk.receipts()] == [
        "anthropic-0001" if harness == "claude" else "openai-0001",
        "anthropic-second" if harness == "claude" else "openai-second",
    ]
    if harness == "claude":
        assert second["seen"]["CLAUDE_CONFIG_DIR"] == str(profile)
        assert "--allow-account-switch" in second["words"]
    else:
        assert second["seen"]["CODEX_HOME"] == first["seen"]["CODEX_HOME"]
        assert (desk.files() / "auth.json").readlink() == profile / "auth.json"
    assert str(profile) not in (desk.root / "demo.json").read_text()


@needs_tmux
@pytest.mark.parametrize(
    ("harness", "failure"),
    [
        ("claude", CLAUDE_LIMIT),
        ("codex", CODEX_LIMIT),
    ],
)
def test_only_a_terminal_limit_report_selects_use_next_and_is_shown_everywhere(
    desk: Desk, harness: str, failure: dict[str, Any]
) -> None:
    desk.start(harness)
    desk.ended()
    folder = desk.files() / "sessions" if harness == "codex" else desk.profiles / "claude-work" / "projects"
    [transcript] = folder.rglob("*.jsonl")
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "assistant", "text": "usage_limit_exceeded quotaLimits rate_limit"}) + "\n")
        stream.write(json.dumps({"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit"}) + "\n")
    assert desk.launch("status", "demo").stdout.startswith("demo: ended")
    with transcript.open("a") as stream:
        stream.write(json.dumps(failure) + "\n")
    desk.change_pick(harness)
    assert desk.launch("status", "demo").stdout.startswith("demo: limited")
    assert "its login ran out" in desk.launch("wait", "demo").stdout
    looked = subprocess.run([sys.executable, str(LOOK)], cwd=desk.folder, env=desk.env(), capture_output=True, text=True, check=True)  # noqa: S603 the catalog's own script
    assert "limited  demo" in looked.stdout
    assert desk.tell("Continue.").returncode == 0
    desk.ended()
    assert desk.receipts()[-1]["accountID"].endswith("-second")
    with transcript.open("a") as stream:
        stream.write(
            json.dumps({"type": "assistant"} if harness == "claude" else {"type": "event_msg", "payload": {"type": "task_complete"}})
            + "\n"
        )
    assert desk.launch("status", "demo").stdout.startswith("demo: ended")


@needs_tmux
@pytest.mark.parametrize("limited", [True, False])
def test_an_earlier_delivery_of_the_same_words_cannot_mask_a_requested_account_change(desk: Desk, *, limited: bool) -> None:
    desk.start("codex")
    assert desk.tell("Continue.").returncode == 0
    desk.ended()
    if limited:
        [transcript] = (desk.files() / "sessions").rglob("*.jsonl")
        with transcript.open("a") as stream:
            stream.write(json.dumps(CODEX_LIMIT) + "\n")
    profile = desk.change_pick("codex")

    told = desk.tell("Continue.", *([] if limited else ["--use-next"]))

    assert told.returncode == 0, told.stdout
    assert desk.transcript().count("Continue.") == THE_START_AND_ONE_MESSAGE
    assert (desk.files() / "auth.json").readlink() == profile / "auth.json"


@needs_tmux
def test_after_a_reset_a_limit_does_not_lock_a_builder_out_of_its_own_conversation(desk: Desk) -> None:
    desk.start("claude")
    desk.ended()
    [transcript] = (desk.profiles / "claude-work" / "projects").rglob("*.jsonl")
    with transcript.open("a") as stream:
        stream.write(json.dumps(CLAUDE_LIMIT) + "\n")
    (desk.change_pick("claude") / "projects").unlink()

    refused = desk.tell("Continue.")

    assert refused.returncode == REFUSED
    assert "--same-account" in refused.stdout
    assert desk.tell("Continue.", "--same-account").returncode == 0
    first, again = desk.runs_of_the_builder(2)
    assert first["seen"] == again["seen"]


@needs_tmux
def test_a_missing_worktree_cannot_send_a_builder_home_or_change_its_login(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.change_pick("codex")
    link = desk.files() / "auth.json"
    before = link.readlink()
    record = desk.record() | {"cwd": str(desk.folder / "missing")}
    (desk.root / "demo.json").write_text(json.dumps(record))

    refused = desk.tell("Try again.", "--use-next")

    assert refused.returncode == REFUSED
    assert "working folder" in refused.stdout
    assert link.readlink() == before
    assert not (desk.files() / "told").exists()
    assert desk.record() == record


@needs_tmux
def test_missing_tmux_does_not_leave_an_unconfirmed_start_or_a_pending_message(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.lose_server()
    record = desk.record()

    refused = desk.launch("tell", "demo", "brief.md", PATH=str(desk.tools))

    assert refused.returncode == REFUSED
    assert "tmux" in refused.stdout
    assert desk.record() == record
    assert not (desk.files() / "told").exists()


@needs_tmux
def test_a_clear_respawn_refusal_keeps_the_old_login_and_leaves_the_message_for_retry(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.change_pick("codex")
    link = desk.files() / "auth.json"
    before = link.readlink()
    record = desk.record()
    desk.stand_in(
        "tmux",
        f"""#!/bin/sh
if [ "$5" = respawn-pane ]; then
    echo 'respawn pane failed: unavailable' >&2
    exit 1
fi
exec {shutil.which("tmux")} "$@"
""",
    )

    refused = desk.tell("One more.", "--use-next")

    assert refused.returncode == FAILED
    assert "refused" in refused.stdout
    assert desk.record() == record
    assert link.readlink() == before
    [pending] = (desk.files() / "told").glob("*.md")
    assert "One more." in pending.read_text()
    (desk.tools / "tmux").unlink()
    assert desk.tell("One more.", "--use-next").returncode == 0
    assert desk.transcript().count("One more.") == 1


@needs_tmux
def test_a_server_that_surely_did_not_start_leaves_the_builder_ended_on_its_login_with_the_message_waiting(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.lose_server()
    desk.change_pick("codex")
    link = desk.files() / "auth.json"
    before, record = link.readlink(), desk.record()
    sockets = Path(record["socket"]).parent
    sockets.chmod(0o500)
    try:
        failed = desk.tell("One more.", "--use-next")
    finally:
        sockets.chmod(0o700)

    assert failed.returncode == FAILED
    assert failed.stdout.startswith(
        "failed: demo was not continued, and its message still waits. tmux started nothing: error creating"
    )
    assert (desk.record(), link.readlink()) == (record, before)
    assert desk.launch("status", "demo").stdout.startswith("demo: ended")
    assert desk.tell("One more.", "--use-next").returncode == 0
    assert desk.transcript().count("One more.") == 1


@needs_tmux
def test_a_builder_that_only_lists_its_messages_has_not_been_given_one(desk: Desk) -> None:
    (desk.folder / "mid-step").touch()
    desk.start("codex")
    desk.tell("Use GREEN from now on.", "--within", "0")
    [waiting] = (desk.files() / "told").glob("*.md")
    [transcript] = (desk.files() / "sessions").rglob("*.jsonl")
    with transcript.open("a") as lines:
        lines.write(json.dumps({"text": f"told/{waiting.name}"}) + "\n")

    told = desk.tell("Use GREEN from now on.", "--within", "0")

    assert told.returncode == NOT_YET
    assert "not delivered yet" in told.stdout


@needs_tmux
def test_a_continuation_still_running_at_the_deadline_is_never_reported_as_ended(desk: Desk) -> None:
    desk.start("codex")
    desk.ended()
    desk.lose_server()
    (desk.folder / "writes-no-transcript").touch()
    (desk.folder / "may-end").unlink()

    late = desk.tell("Keep going.", "--within", "0")

    assert late.returncode == FAILED
    assert "UNKNOWN" in late.stdout
    assert "running" in desk.launch("status", "demo").stdout


@needs_tmux
@both
def test_the_same_answer_reaches_a_second_question_once(desk: Desk, harness: str) -> None:
    desk.start(harness)
    desk.asks("QUESTION: Paint the door?")
    desk.ended()
    (desk.folder / "answer").write_text("QUESTION: Paint the frame too?")
    assert desk.tell("Yes, go ahead.").returncode == 0
    desk.ended()
    assert "frame" in desk.launch("status", "demo").stdout
    (desk.folder / "answer").write_text("Done.")

    assert desk.tell("Yes, go ahead.").returncode == 0
    desk.ended()
    assert desk.tell("Yes, go ahead.").returncode == 0

    assert desk.transcript().count("Yes, go ahead.") == THE_START_AND_ONE_MESSAGE


@needs_tmux
@both
def test_a_question_asked_before_the_launcher_hears_back_from_tmux_is_kept(desk: Desk, harness: str) -> None:
    desk.start(harness)
    desk.asks("QUESTION: Paint the door?")
    desk.ended()
    (desk.folder / "answer").write_text("QUESTION: Paint the frame too?")
    desk.stand_in(
        "tmux",
        f"""#!/bin/sh
{shutil.which("tmux")} "$@" || exit
[ "$5" = respawn-pane ] || exit 0
for _ in $(seq 100); do
    grep -q frame "{desk.files()}/question.md" && exit 0
    sleep 0.1
done
""",
    )

    assert desk.tell("Yes, go ahead.").returncode == 0
    desk.ended()

    assert desk.launch("status", "demo").stdout.startswith("demo: asks")


@needs_tmux
def test_a_question_still_stands_when_tmux_refuses_to_continue_with_its_answer(desk: Desk) -> None:
    desk.start("codex")
    desk.asks("QUESTION: Paint the door?")
    desk.ended()
    desk.stand_in(
        "tmux",
        f"""#!/bin/sh
[ "$5" = respawn-pane ] || exec {shutil.which("tmux")} "$@"
echo 'respawn pane failed: unavailable' >&2
exit 1
""",
    )

    assert desk.tell("Yes, go ahead.").returncode == FAILED

    asked = desk.launch("status", "demo").stdout
    assert asked.startswith("demo: asks")
    assert "Paint the door?" in asked

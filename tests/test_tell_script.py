import json
import os
import subprocess
import sys
import time
import tomllib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from test_launch_script import CONTEXT_PANEL, FAILED, REFUSED, Seat, end_every_server, is_alive, needs_tmux

CATALOG = Path(__file__).resolve().parents[1]
SCRIPTS = CATALOG / "skills" / "launch" / "scripts"
HEAR = SCRIPTS / "hear.py"
LOOK = SCRIPTS / "look.py"
NOT_YET = 3
CODEX_CONVERSATION = "01a2bf1a-fe66-74c0-84bc-b6aefcd9647c"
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
    seen = {{name: os.environ.get(name) for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTHROPIC_API_KEY", "TMUX")}}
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
        started = self.launch("start", name, "--brief", "brief.md", "--harness", harness, "--because", "a test", **extra)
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

    def tell(self, text: str, *more: str, name: str = "demo") -> subprocess.CompletedProcess[str]:
        (self.folder / "message.md").write_text(text)
        return self.launch("tell", name, "message.md", *more)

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
    Path(desk.record()["socket"]).unlink()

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
    waited = desk.launch("wait")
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
    waited = desk.launch("wait")

    assert time.monotonic() - began < AT_ONCE_SECONDS
    assert waited.returncode == 0
    assert waited.stdout == f"demo needs you: it ended.\n{desk.launch('status', 'demo').stdout}"


@needs_tmux
def test_wait_keeps_waiting_while_every_builder_runs_and_returns_within_seconds_of_one_ending(desk: Desk) -> None:
    desk.start("codex")
    command = [sys.executable, str(desk.script), "wait"]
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
    Path(desk.record()["socket"]).unlink()

    waited = desk.launch("wait")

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


def test_wait_with_no_open_builder_says_so_instead_of_waiting_forever(desk: Desk) -> None:
    waited = desk.launch("wait")

    assert (waited.returncode, waited.stdout) == (0, "no builder of this seat is open, so there is nothing to wait for\n")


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
    socket = desk.record()["socket"]
    subprocess.run(["tmux", "-S", socket, "kill-server"], check=True)  # noqa: S603, S607 the server this test's builder ran in

    told = desk.tell("BLUE.")

    assert told.returncode == REFUSED, told.stdout
    assert "its tmux server is gone" in told.stdout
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

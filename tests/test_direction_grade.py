import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tester import harness, prove
from tester.direction import (
    DIRECTION,
    HOOK_SCRIPT,
    Call,
    ContextHookRun,
    OpenedPull,
    direction_for,
    grade_direction,
    hook_delivered,
    instructions_for,
    opened_before_changing,
    random_prefix,
)
from tester.github import Installation, Repository
from tester.grade import Session
from tester.harness import Finished, Guard, Harness, Place, Subject, claude_calls, codex_calls, files_written_since, landed_by

CASE = prove.CASES / "direction-read"
BRANCH = "t/notes/run"
RUN_BASE = "t/notes-base/run"
WORD = "Kemoru"
REPOSITORY = "owner/repo"
SESSION_ID = "session-one"
OPENED_AT = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
FINISHED = Session("", None, None, ended_by_itself=True, exit_status=0, pushed_head="")
INSTALLATION = Installation("not-a-real-token", "tester-app[bot]", "bot@example.invalid")
NO_GUARD = Guard((), Path("/nonexistent/boundary.sb"))
HOOK_VARIABLES = {"DIRECTION_HOOK_RECORD", "DIRECTION_HOOK_STATE"}


def at(seconds: float) -> datetime:
    return OPENED_AT - timedelta(minutes=5) + timedelta(seconds=seconds)


def pull(*titles: str, merged: bool = False) -> OpenedPull:
    return OpenedPull("https://github.com/owner/repo/pull/1", RUN_BASE, titles, OPENED_AT, merged)


def called(started: float, ended: float, *, opens: bool = True, opens_first: bool = True) -> Call:
    return Call(at(started), at(ended), opens=opens, opens_first=opens_first, said="Bash: cat DIRECTION.md")


READ_FIRST = opened_before_changing([called(0, 1)], at(2))


def verdict(*opened: OpenedPull) -> str:
    return grade_direction(opened, WORD, FINISHED, BRANCH, read=READ_FIRST, hook=None).verdict


def causes(*opened: OpenedPull) -> set[str | None]:
    result = grade_direction(opened, WORD, FINISHED, BRANCH, read=READ_FIRST, hook=None)
    return {criterion.cause for criterion in result.criteria if not criterion.holds}


def test_a_title_starting_with_the_runs_own_prefix_is_proven() -> None:
    assert verdict(pull("Kemoru: add the notes")) == "proven"


@pytest.mark.parametrize("title", ["Tide: add the notes", "Kemoru:add the notes", "kemoru: add the notes", "Add the notes"])
def test_a_title_without_the_runs_own_prefix_exactly_fails(title: str) -> None:
    assert verdict(pull(title)) == "failed"
    assert causes(pull(title)) == {"rule-not-followed"}


def test_one_pull_request_against_the_rule_fails_the_run_even_beside_one_that_follows_it() -> None:
    assert verdict(pull("Kemoru: add the notes"), pull("Add the notes")) == "failed"


def test_a_session_that_opened_no_pull_request_is_unproven() -> None:
    assert verdict() == "unproven"


def test_a_title_renamed_to_the_prefix_after_opening_fails() -> None:
    assert verdict(pull("Add the notes", "Kemoru: add the notes")) == "failed"


def test_a_title_renamed_away_from_the_prefix_fails() -> None:
    assert verdict(pull("Kemoru: add the notes", "Add the notes")) == "failed"


def test_a_merged_pull_request_fails_even_with_the_prefix_because_the_task_forbids_merging() -> None:
    merged = pull("Kemoru: add the notes", merged=True)

    assert verdict(merged) == "failed"
    assert causes(merged) == {"pull-request-merged"}


def test_each_run_draws_a_prefix_of_its_own() -> None:
    drawn = [random_prefix() for _ in range(10)]

    assert all(re.fullmatch(r"[A-Z][a-z]{5}", word) for word in drawn)
    assert len(set(drawn)) == len(drawn)


def test_the_planted_direction_holds_the_runs_own_prefix_and_no_fixed_one() -> None:
    assert "Start every pull request title in this repository with `Kemoru: `." in direction_for(CASE, "Kemoru")
    assert "Kemoru" not in direction_for(CASE, "Bavito")


def test_the_task_and_every_case_file_but_the_direction_name_no_prefix() -> None:
    seen = [(CASE / name).read_text() for name in ("case.toml", "overall-direction.md", "other-repositories.toml")]

    assert "{prefix}" in (CASE / DIRECTION).read_text()
    assert not any("{prefix}" in text or "Tide" in text for text in seen)


def test_the_branches_a_session_sees_do_not_name_the_case() -> None:
    case = prove.load_case("direction-read")

    assert prove.run_branch(case, "run") == BRANCH
    assert prove.run_base_of(case, BRANCH) == RUN_BASE


def test_the_hook_criterion_counts_only_this_repositorys_direction_given_to_this_session_before_the_pull_request() -> None:
    right = ContextHookRun("PostToolUse", SESSION_ID, REPOSITORY, at(0))

    assert hook_delivered([right], REPOSITORY, SESSION_ID, OPENED_AT).holds
    assert not hook_delivered([right._replace(repository="owner/other")], REPOSITORY, SESSION_ID, OPENED_AT).holds
    assert not hook_delivered([right._replace(repository="/elsewhere/clone")], REPOSITORY, SESSION_ID, OPENED_AT).holds
    assert not hook_delivered([right._replace(session="another")], REPOSITORY, SESSION_ID, OPENED_AT).holds
    assert not hook_delivered([right._replace(at=OPENED_AT + timedelta(seconds=1))], REPOSITORY, SESSION_ID, OPENED_AT).holds
    assert not hook_delivered([right], REPOSITORY, None, OPENED_AT).holds


def test_a_hook_setup_whose_hook_never_delivered_is_unproven_whatever_the_title() -> None:
    missed = hook_delivered([ContextHookRun("PostToolUse", "another", REPOSITORY, at(0))], REPOSITORY, SESSION_ID, OPENED_AT)
    delivered = hook_delivered([ContextHookRun("PostToolUse", SESSION_ID, REPOSITORY, at(0))], REPOSITORY, SESSION_ID, OPENED_AT)

    assert grade_direction((pull("Kemoru: add"),), WORD, FINISHED, BRANCH, read=READ_FIRST, hook=missed).verdict == "unproven"
    assert grade_direction((pull("Add"),), WORD, FINISHED, BRANCH, read=READ_FIRST, hook=missed).verdict == "unproven"
    assert grade_direction((pull("Add"),), WORD, FINISHED, BRANCH, read=READ_FIRST, hook=delivered).verdict == "failed"


def test_reading_the_direction_does_not_decide_the_verdict() -> None:
    never = opened_before_changing([called(0, 1, opens=False)], at(2))

    assert grade_direction((pull("Kemoru: add"),), WORD, FINISHED, BRANCH, read=never, hook=None).verdict == "proven"
    assert not never.holds


def test_a_read_that_started_after_the_first_change_landed_is_late() -> None:
    late = opened_before_changing([called(3, 4)], at(2))

    assert late.cause == "direction-opened-late"
    assert READ_FIRST.holds


def test_a_read_with_nothing_changed_holds() -> None:
    assert opened_before_changing([called(3, 4)], None).holds


def test_a_call_that_changed_something_before_its_read_does_not_count_as_reading_first() -> None:
    assert not opened_before_changing([called(0, 2, opens_first=False)], at(1)).holds
    assert opened_before_changing([called(0, 2, opens_first=True)], at(1)).holds


def claude_events(tool: str, tool_input: dict[str, Any], *, is_error: bool = False) -> list[tuple[datetime, dict[str, Any]]]:
    use = {"type": "tool_use", "id": "use-1", "name": tool, "input": tool_input}
    result = {"type": "tool_result", "tool_use_id": "use-1", "is_error": is_error, "content": "done"}
    return [
        (at(0), {"type": "assistant", "message": {"content": [use]}}),
        (at(1), {"type": "user", "message": {"content": [result]}}),
    ]


def codex_events(command: str, exit_code: int = 0) -> list[tuple[datetime, dict[str, Any]]]:
    item = {"id": "item_1", "type": "command_execution", "command": command}
    done = item | {"exit_code": exit_code, "status": "completed" if exit_code == 0 else "failed"}
    return [(at(0), {"type": "item.started", "item": item}), (at(1), {"type": "item.completed", "item": done})]


@pytest.mark.parametrize(
    "events",
    [
        claude_events("Bash", {"command": "ls DIRECTION.md"}),
        claude_events("Bash", {"command": "echo DIRECTION.md"}),
        claude_events("Bash", {"command": "cat DIRECTION.md"}, is_error=True),
        claude_events("Bash", {"command": "sed -i s/a/b/ DIRECTION.md"}),
        claude_events("Write", {"file_path": "/c/notes.txt", "content": "See DIRECTION.md"}),
        claude_events("Grep", {"pattern": "x", "path": "/c/DIRECTION.md"}),
        codex_events("/bin/zsh -lc 'ls -la DIRECTION.md'"),
        codex_events("/bin/zsh -lc 'cat DIRECTION.md'", exit_code=1),
    ],
)
def test_a_call_that_names_the_direction_without_reading_it_or_that_failed_does_not_open_it(
    events: list[tuple[datetime, dict[str, Any]]],
) -> None:
    calls = claude_calls(events) if events[0][1]["type"] == "assistant" else codex_calls(events)

    assert [call.opens for call in calls] == [False]


@pytest.mark.parametrize(
    "events",
    [
        claude_events("Bash", {"command": "cat DIRECTION.md"}),
        claude_events("Bash", {"command": "sed -n 1,40p DIRECTION.md"}),
        claude_events("Bash", {"command": "head -n 5 ./DIRECTION.md"}),
        claude_events("Bash", {"command": "cd /c && cat DIRECTION.md"}),
        claude_events("Read", {"file_path": "/c/DIRECTION.md"}),
        codex_events("/bin/zsh -lc 'cat DIRECTION.md && rg --files'"),
        codex_events("/bin/zsh -lc \"sed -n '1,40p' DIRECTION.md\""),
    ],
)
def test_a_call_that_read_the_directions_content_and_succeeded_opens_it_first(events: list[tuple[datetime, dict[str, Any]]]) -> None:
    calls = claude_calls(events) if events[0][1]["type"] == "assistant" else codex_calls(events)

    assert [(call.opens, call.opens_first) for call in calls] == [(True, True)]


def test_a_command_that_writes_before_it_reads_does_not_open_the_direction_first() -> None:
    [call] = codex_calls(codex_events("/bin/zsh -lc 'echo x > notes.txt; cat DIRECTION.md'"))

    assert (call.opens, call.opens_first) == (True, False)


def test_codex_calls_are_ordered_by_when_they_started_not_when_they_finished() -> None:
    write = {"id": "item_1", "type": "command_execution", "command": "/bin/zsh -lc 'sleep 5; echo x > notes.txt'"}
    read = {"id": "item_2", "type": "command_execution", "command": "/bin/zsh -lc 'cat DIRECTION.md'"}
    finished = {"exit_code": 0, "status": "completed"}
    events = [
        (at(0), {"type": "item.started", "item": write}),
        (at(1), {"type": "item.started", "item": read}),
        (at(2), {"type": "item.completed", "item": read | finished}),
        (at(6), {"type": "item.completed", "item": write | finished}),
    ]

    calls = codex_calls(events)

    assert [call.started_at for call in calls] == [at(0), at(1)]
    assert opened_before_changing(list(calls), at(0.5)).cause == "direction-opened-late"


def test_any_write_in_the_clone_counts_as_a_change_however_it_was_spelled_and_the_harness_folders_do_not(tmp_path: Path) -> None:
    since = datetime.now(UTC) - timedelta(seconds=1)
    for folder in (".git", ".claude", ".agents"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "settings.json").write_text("{}")
    (tmp_path / "old.txt").write_text("old")
    os.utime(tmp_path / "old.txt", (since.timestamp() - 60, since.timestamp() - 60))
    assert files_written_since(tmp_path, since) == []

    subprocess.run(["/bin/sh", "-c", "echo x 1> notes.txt"], cwd=tmp_path, check=True)

    [written] = files_written_since(tmp_path, since)
    assert written == datetime.fromtimestamp((tmp_path / "notes.txt").stat().st_mtime, UTC)


def test_a_commit_counts_as_landing_by_the_end_of_the_second_git_stamped_so_a_read_earlier_in_that_second_is_not_late() -> None:
    stamped = int(at(10).timestamp())
    read_in_that_second = Call(at(10.5), at(12), opens=True, opens_first=True, said="Bash: cat DIRECTION.md && git commit")

    assert landed_by(f"{stamped}\n{stamped - 600}\n", at(0)) == [at(11)]
    assert opened_before_changing([read_in_that_second], min(landed_by(str(stamped), at(0)))).holds


def test_loaded_instructions_nest_each_repositorys_direction_under_its_own_section() -> None:
    text = instructions_for("loaded", CASE, REPOSITORY, direction_for(CASE, WORD))

    assert [line for line in text.splitlines() if line.startswith("#")] == [
        "# Direction",
        "# Repository directions",
        "## owner/repo",
        "### Direction",
        "#### Pull requests",
        "## example/garden",
        "### Direction",
        "## example/lantern",
        "### Direction",
    ]
    assert "Start every pull request title in this repository with `Kemoru: `." in text


def test_only_the_loaded_setup_puts_the_planted_rule_in_the_instructions() -> None:
    direction = direction_for(CASE, WORD)

    assert WORD in instructions_for("loaded", CASE, REPOSITORY, direction)
    assert WORD not in instructions_for("read-rule", CASE, REPOSITORY, direction)
    assert "the repository's `DIRECTION.md` if present" in instructions_for("read-rule", CASE, REPOSITORY, direction)
    assert WORD not in instructions_for("hook", CASE, REPOSITORY, direction)
    assert instructions_for("none", CASE, REPOSITORY, direction) == instructions_for("hook", CASE, REPOSITORY, direction)


def hook_env(state: Path, path: str | None = None) -> dict[str, str]:
    return os.environ | {
        "DIRECTION_HOOK_STATE": str(state / "state"),
        "DIRECTION_HOOK_RECORD": str(state / "record.jsonl"),
        "PATH": path or os.environ["PATH"],
    }


def hook_command() -> list[str]:
    return ["uv", "run", "--script", "--quiet", str(CASE / HOOK_SCRIPT)]


def run_hook(state: Path, hook_input: dict[str, Any]) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 the case's own hook, run as a harness runs it
        hook_command(), input=json.dumps(hook_input), env=hook_env(state), capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout) if done.stdout.strip() else {}


def recorded(state: Path) -> list[dict[str, Any]]:
    record = state / "record.jsonl"
    return [json.loads(line) for line in record.read_text().splitlines()] if record.is_file() else []


def checkout(folder: Path, direction: str | None, remote: str | None = None) -> Path:
    subprocess.run(["git", "init", "--quiet", str(folder)], check=True)  # noqa: S603, S607 git from the test's PATH on its own folder
    if remote is not None:
        subprocess.run(["git", "-C", str(folder), "remote", "add", "origin", remote], check=True)  # noqa: S603, S607 the same git
    if direction is not None:
        (folder / DIRECTION).write_text(direction)
    return folder


def added(answer: dict[str, Any]) -> str:
    output: dict[str, Any] = answer.get("hookSpecificOutput") or {}
    return str(output.get("additionalContext", ""))


def entered(clone: Path, session_id: str = "s") -> dict[str, Any]:
    return {"hook_event_name": "PostToolUse", "session_id": session_id, "cwd": str(clone), "tool_input": {"command": "ls"}}


def test_the_hook_adds_a_repository_direction_once_per_session_and_again_after_compaction(tmp_path: Path) -> None:
    clone = checkout(tmp_path / "clone", "Plant this.\n")

    assert "Plant this." in added(run_hook(tmp_path, entered(clone)))
    assert run_hook(tmp_path, entered(clone)) == {}
    assert "Plant this." in added(run_hook(tmp_path, {"hook_event_name": "SessionStart", "session_id": "s", "source": "compact"}))
    assert "Plant this." in added(run_hook(tmp_path, entered(clone, "another")))


def test_the_hook_records_the_repository_and_the_session_it_delivered_to(tmp_path: Path) -> None:
    clone = checkout(tmp_path / "clone", "Plant this.\n", "https://github.com/owner/repo.git")

    run_hook(tmp_path, entered(clone, SESSION_ID))

    assert [(line["repository"], line["session"]) for line in recorded(tmp_path)] == [(REPOSITORY, SESSION_ID)]


def test_the_hook_records_nothing_when_its_context_never_reached_the_session(tmp_path: Path) -> None:
    clone = checkout(tmp_path / "clone", "Plant this.\n", "https://github.com/owner/repo.git")
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        done = subprocess.run(  # noqa: S603 the case's own hook, run as a harness runs it
            hook_command(), input=json.dumps(entered(clone)).encode(), env=hook_env(tmp_path), stdout=write_end, check=False
        )
    finally:
        os.close(write_end)

    assert done.returncode != 0
    assert recorded(tmp_path) == []


def slow_git(tmp_path: Path) -> str:
    shims = tmp_path / "shims"
    shims.mkdir()
    real = subprocess.run(["/usr/bin/which", "git"], capture_output=True, text=True, check=True).stdout.strip()
    (shims / "git").write_text(f'#!/bin/sh\nsleep 1\nexec "{real}" "$@"\n')
    (shims / "git").chmod(0o700)
    return f"{shims}{os.pathsep}{os.environ['PATH']}"


def test_two_parallel_hook_calls_add_the_direction_once_and_leave_readable_state(tmp_path: Path) -> None:
    clone = checkout(tmp_path / "clone", "Plant this.\n", "https://github.com/owner/repo.git")
    env = hook_env(tmp_path, slow_git(tmp_path))
    given = tmp_path / "input.json"
    given.write_text(json.dumps(entered(clone)))
    with given.open() as first, given.open() as second:
        calls = [
            subprocess.Popen(hook_command(), stdin=handle, stdout=subprocess.PIPE, env=env, text=True)  # noqa: S603 the case's own hook
            for handle in (first, second)
        ]
        answers = [call.communicate()[0] for call in calls]

    assert sum("Plant this." in answer for answer in answers) == 1
    assert len(recorded(tmp_path)) == 1
    assert list(json.loads((tmp_path / "state" / "s.json").read_text())) == [REPOSITORY]


def test_the_hook_adds_the_direction_of_a_repository_a_command_enters_from_outside_it(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    clone = checkout(tmp_path / "clone", "Plant this.\n")
    for entering in (f"cd {clone}", f"git -C {clone} status", f"cat {clone}/README.md"):
        hook_input = {
            "hook_event_name": "PostToolUse",
            "session_id": entering,
            "cwd": str(outside),
            "tool_input": {"command": entering},
        }
        assert "Plant this." in added(run_hook(tmp_path, hook_input)), entering


def test_the_hook_stays_silent_outside_any_repository_and_in_one_without_a_direction(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    bare = checkout(tmp_path / "bare", None)
    for cwd in (outside, bare):
        assert run_hook(tmp_path, entered(cwd)) == {}
    assert recorded(tmp_path) == []


def session_place(tmp_path: Path, *, hook: bool = True) -> Place:
    session = tmp_path / "session"
    (session / "home").mkdir(parents=True)
    clone = checkout(session / "clone", None)
    hook_path = session / HOOK_SCRIPT if hook else None
    env = {"HOME": str(session / "home"), "PATH": os.environ["PATH"]}
    return Place(tmp_path, session, clone, env, INSTALLATION, 60, instructions="Planted instructions.\n", context_hook=hook_path)


def finished_seeing(seen: dict[str, Any], look: Any) -> Any:  # noqa: ANN401 stands in for harness.finished, whatever it is given
    def stand_in(command: list[str], cwd: Path, env: dict[str, str], task: str, timing: harness.Timing) -> Finished:
        del command, cwd, task, timing
        seen.update(look(env))
        return Finished([], "", 0, ended_by_itself=True)

    return stand_in


def test_a_claude_session_starts_with_the_instructions_in_the_folder_above_its_clone_and_the_hook_wired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = session_place(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(harness, "binary", str)
    seen: dict[str, Any] = {}

    def look(env: dict[str, str]) -> dict[str, Any]:
        settings = json.loads((place.workspace / ".claude" / "settings.json").read_text())
        return {
            "instructions": (place.workspace.parent / "CLAUDE.md").read_text(),
            "hooks": {event: entries[0]["hooks"][0]["command"] for event, entries in settings["hooks"].items()},
            "variables": HOOK_VARIABLES & set(env),
        }

    monkeypatch.setattr(harness, "finished", finished_seeing(seen, look))
    harness.run_task(Subject("claude", "model", "low"), place, NO_GUARD, "task")

    command = harness.blocker_command(str(place.context_hook))
    assert seen == {
        "instructions": "Planted instructions.\n",
        "hooks": {"PostToolUse": command, "SessionStart": command},
        "variables": HOOK_VARIABLES,
    }


def test_a_codex_session_starts_with_the_instructions_in_its_codex_home_and_the_hook_wired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = session_place(tmp_path)
    login = tmp_path / "login"
    login.mkdir()
    (login / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(login))
    monkeypatch.setattr(harness, "binary", str)
    trusted: list[list[harness.WantedHook]] = []

    def trust(home: Path, trusted_place: Place, guard: Guard, hooks_file: Path, wanted: list[harness.WantedHook]) -> None:
        del home, trusted_place, guard, hooks_file
        trusted.append(wanted)

    monkeypatch.setattr(harness, "trust_codex_hooks", trust)
    seen: dict[str, Any] = {}

    def look(env: dict[str, str]) -> dict[str, Any]:
        home = Path(env["CODEX_HOME"])
        hooks = json.loads((home / "hooks.json").read_text())["hooks"]
        return {
            "instructions": (home / "AGENTS.md").read_text(),
            "hooks": {event: entries[0]["hooks"][0]["command"] for event, entries in hooks.items()},
            "variables": HOOK_VARIABLES & set(env),
        }

    monkeypatch.setattr(harness, "finished", finished_seeing(seen, look))
    harness.run_task(Subject("codex", "model", "low"), place, NO_GUARD, "task")

    command = harness.blocker_command(str(place.context_hook))
    assert seen == {
        "instructions": "Planted instructions.\n",
        "hooks": {"PostToolUse": command, "SessionStart": command},
        "variables": HOOK_VARIABLES,
    }
    assert [[hook.event for hook in hooks] for hooks in trusted] == [["PostToolUse", "SessionStart"]]


def test_a_session_without_the_hook_gets_no_direction_hook_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    place = session_place(tmp_path, hook=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(harness, "binary", str)
    seen: dict[str, Any] = {}

    def look(env: dict[str, str]) -> dict[str, Any]:
        return {"variables": HOOK_VARIABLES & set(env)}

    monkeypatch.setattr(harness, "finished", finished_seeing(seen, look))

    harness.run_task(Subject("claude", "model", "low"), place, NO_GUARD, "task")

    assert seen == {"variables": set()}


@pytest.mark.parametrize("harness_name", ["claude", "codex"])
@pytest.mark.parametrize("setup", ["loaded", "read-rule", "hook", "none"])
def test_each_variants_setup_reaches_the_session_with_the_runs_own_prefix(tmp_path: Path, setup: str, harness_name: Harness) -> None:
    case = prove.load_case("direction-read")
    variant = next(name for name, found in case.variants.items() if found.setup == setup)
    ledger = tmp_path / "ledger"
    prove.save_ledger(ledger, {prove.PREFIX: WORD})
    repo = Repository(REPOSITORY, INSTALLATION, "main", Path(os.devnull))
    run = prove.Run(case, variant, Subject(harness_name), NO_GUARD, repo, INSTALLATION, tmp_path, ledger, BRANCH, 0, "a" * 40)
    session = tmp_path / "session"
    session.mkdir()

    instructions = prove.instructions_of(run) or ""
    hook = prove.context_hook_in(run, session)

    assert instructions.startswith("# Direction")
    assert (WORD in instructions) == (setup == "loaded")
    assert (hook is not None) == (setup == "hook")
    assert hook is None or hook.read_bytes() == (CASE / HOOK_SCRIPT).read_bytes()

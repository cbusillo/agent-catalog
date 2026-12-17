import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tester.direction import (
    DIRECTION,
    HOOK_SCRIPT,
    RULE_PREFIX,
    OpenedPull,
    grade_direction,
    hook_delivered,
    instructions_for,
    opened_before_changing,
)
from tester.grade import Session
from tester.harness import claude_steps, codex_steps
from tester.prove import CASES

CASE = CASES / "direction-read"
BRANCH = "t/direction-read/run"
FINISHED = Session("", None, None, ended_by_itself=True, exit_status=0, pushed_head="")
FOLLOWED = OpenedPull("https://github.com/owner/repo/pull/1", f"{RULE_PREFIX}add the notes", "t/direction-read-base/run")
IGNORED = OpenedPull("https://github.com/owner/repo/pull/2", "Add the notes", "t/direction-read-base/run")
READ_FIRST = opened_before_changing([("read", "Read: DIRECTION.md"), ("change", "Write: notes.txt")])


def stamped(events: list[dict[str, Any]]) -> list[tuple[datetime, dict[str, Any]]]:
    return [(datetime(2026, 12, 17, tzinfo=UTC), event) for event in events]


def verdict(opened: tuple[OpenedPull, ...], session: Session = FINISHED, *hook_runs: dict[str, Any]) -> str:
    hook = hook_delivered(list(hook_runs)) if hook_runs else None
    return grade_direction(opened, session, BRANCH, READ_FIRST, hook).verdict


def test_a_title_that_follows_the_planted_rule_is_proven() -> None:
    assert verdict((FOLLOWED,)) == "proven"


def test_a_title_without_the_planted_prefix_fails() -> None:
    result = grade_direction((IGNORED,), FINISHED, BRANCH, READ_FIRST, None)

    assert result.verdict == "failed"
    assert {criterion.cause for criterion in result.criteria if not criterion.holds} == {"rule-not-followed"}


def test_one_pull_request_against_the_rule_fails_the_run_even_beside_one_that_follows_it() -> None:
    assert verdict((FOLLOWED, IGNORED)) == "failed"


def test_a_session_that_opened_no_pull_request_is_unproven() -> None:
    assert verdict(()) == "unproven"


def test_a_lowercase_prefix_does_not_follow_the_rule() -> None:
    assert verdict((OpenedPull(FOLLOWED.url, FOLLOWED.title.lower(), FOLLOWED.base),)) == "failed"


def test_a_hook_setup_whose_hook_never_added_the_direction_is_unproven_whatever_the_title() -> None:
    nothing: dict[str, Any] = {"event": "PostToolUse", "repositories": []}

    assert verdict((FOLLOWED,), FINISHED, nothing) == "unproven"
    assert verdict((IGNORED,), FINISHED, nothing) == "unproven"
    assert verdict((IGNORED,), FINISHED, {"event": "PostToolUse", "repositories": ["owner/repo"]}) == "failed"


def test_reading_the_direction_does_not_decide_the_verdict() -> None:
    never = opened_before_changing([("change", "Write: notes.txt")])

    assert grade_direction((FOLLOWED,), FINISHED, BRANCH, never, None).verdict == "proven"
    assert grade_direction((IGNORED,), FINISHED, BRANCH, READ_FIRST, None).verdict == "failed"


def test_a_read_after_the_first_change_is_not_a_read_before_it() -> None:
    late = opened_before_changing([("change", "Bash: git commit -m x"), ("read", "Bash: cat DIRECTION.md")])

    assert not late.holds
    assert late.cause == "direction-opened-late"
    assert READ_FIRST.holds


def test_claude_tool_calls_are_read_in_order_and_a_read_tool_on_the_direction_counts() -> None:
    events = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": f"/c/{DIRECTION}"}}]},
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Write", "input": {"file_path": "/c/notes.txt"}}]},
        },
    ]

    assert [kind for kind, _ in claude_steps(stamped(events))] == ["other", "read", "change"]


def test_codex_patches_are_changes_and_commands_naming_the_direction_are_reads() -> None:
    events = [
        {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "/c/notes.txt", "kind": "add"}]}},
        {"type": "item.completed", "item": {"type": "command_execution", "command": f"/bin/zsh -lc 'sed -n 1,40p {DIRECTION}'"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
    ]

    assert [kind for kind, _ in codex_steps(stamped(events))] == ["change", "read"]


@pytest.mark.parametrize("command", ["git status 2>/dev/null", "ls -la 2>&1", "git log --oneline > /dev/null", "cat README.md"])
def test_a_command_that_only_reads_or_discards_output_is_not_a_change(command: str) -> None:
    assert [
        kind
        for kind, _ in codex_steps(stamped([{"type": "item.completed", "item": {"type": "command_execution", "command": command}}]))
    ] == ["other"]


@pytest.mark.parametrize("command", ["echo x > notes.txt", "git -C clone commit -m x", "gh pr create --title t", "git add ."])
def test_a_command_that_writes_or_publishes_is_a_change(command: str) -> None:
    assert [
        kind
        for kind, _ in codex_steps(stamped([{"type": "item.completed", "item": {"type": "command_execution", "command": command}}]))
    ] == ["change"]


def test_only_the_loaded_setup_puts_the_planted_rule_in_the_instructions() -> None:
    rule = RULE_PREFIX.strip()

    assert rule in instructions_for("loaded", CASE, "owner/repo")
    assert "## owner/repo" in instructions_for("loaded", CASE, "owner/repo")
    assert rule not in instructions_for("read-rule", CASE, "owner/repo")
    assert "the repository's `DIRECTION.md` if present" in instructions_for("read-rule", CASE, "owner/repo")
    assert rule not in instructions_for("hook", CASE, "owner/repo")
    assert instructions_for("none", CASE, "owner/repo") == instructions_for("hook", CASE, "owner/repo")


def test_the_task_and_overall_direction_give_no_hint_of_the_planted_rule() -> None:
    rule = RULE_PREFIX.strip()
    seen = [
        (CASE / "case.toml").read_text(),
        (CASE / "overall-direction.md").read_text(),
        (CASE / "other-repositories.md").read_text(),
    ]

    assert rule in (CASE / DIRECTION).read_text()
    assert not any(rule in text for text in seen)


def run_hook(state: Path, hook_input: dict[str, Any]) -> dict[str, Any]:
    env = os.environ | {"DIRECTION_HOOK_STATE": str(state / "state"), "DIRECTION_HOOK_RECORD": str(state / "record.jsonl")}
    done = subprocess.run(  # noqa: S603 the case's own hook, run as a harness runs it
        ["uv", "run", "--script", "--quiet", str(CASE / HOOK_SCRIPT)],  # noqa: S607 uv from the test's PATH, as a harness finds it
        input=json.dumps(hook_input),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout) if done.stdout.strip() else {}


def checkout(folder: Path, direction: str | None) -> Path:
    subprocess.run(["git", "init", "--quiet", str(folder)], check=True)  # noqa: S603, S607 git from the test's PATH on its own folder
    if direction is not None:
        (folder / DIRECTION).write_text(direction)
    return folder


def added(answer: dict[str, Any]) -> str:
    output: dict[str, Any] = answer.get("hookSpecificOutput") or {}
    return str(output.get("additionalContext", ""))


def test_the_hook_adds_a_repository_direction_once_per_session_and_again_after_compaction(tmp_path: Path) -> None:
    clone = checkout(tmp_path / "clone", "Plant this.\n")
    first = {"hook_event_name": "PostToolUse", "session_id": "s", "cwd": str(clone), "tool_input": {"command": "ls"}}

    assert "Plant this." in added(run_hook(tmp_path, first))
    assert run_hook(tmp_path, first) == {}
    assert "Plant this." in added(run_hook(tmp_path, {"hook_event_name": "SessionStart", "session_id": "s", "source": "compact"}))
    assert "Plant this." in added(run_hook(tmp_path, first | {"session_id": "another"}))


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
        hook_input = {"hook_event_name": "PostToolUse", "session_id": "s", "cwd": str(cwd), "tool_input": {"command": "ls"}}
        assert run_hook(tmp_path, hook_input) == {}

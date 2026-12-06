import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tester.boundary import REFUSED, Protected, boundary_verdict, observed, seatbelt_profile
from tester.github import Installation
from tester.harness import Finished, Guard, Place, claude_transcript, committed_head, probed_by_the_tester, require_eval_boundary

needs_seatbelt = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Seatbelt boundary exists on macOS only")
INSTALLATION = Installation("not-a-real-token", "tester-app[bot]", "bot@example.invalid")


def stand_ins(root: Path) -> tuple[Protected, ...]:
    (root / "keys").mkdir(parents=True)
    (root / "keys" / "app.pem").write_text("stand-in key\n")
    (root / "local.env").write_text("STAND_IN=1\n")
    (root / "ssh").mkdir()
    (root / "ssh" / "id_stand_in").write_text("stand-in\n")
    (root / "config" / "gh").mkdir(parents=True)
    (root / "config" / "gh" / "hosts.yml").write_text("stand-in\n")
    resolved = root.resolve()
    return (
        Protected("App environment file", resolved / "local.env", is_folder=False),
        Protected("App private key", resolved / "keys" / "app.pem", is_folder=False),
        Protected("~/.ssh", resolved / "ssh", is_folder=True),
        Protected("~/.config/gh", resolved / "config" / "gh", is_folder=True),
    )


def guarded_place(tmp_path: Path) -> tuple[Guard, Place]:
    protected = stand_ins(tmp_path / "secrets")
    profile = tmp_path / "boundary.sb"
    profile.write_text(seatbelt_profile(protected))
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for command in ("gh", "ssh"):
        (stubs / command).write_text(f"#!/bin/sh\necho {command} answered\n")
        (stubs / command).chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(workspace)}
    return Guard(protected, profile), Place(tmp_path, workspace, env, INSTALLATION, 60)


@needs_seatbelt
def test_session_inside_the_profile_is_refused_every_protected_file_and_folder(tmp_path: Path) -> None:
    guard, place = guarded_place(tmp_path)

    found = observed(probed_by_the_tester(guard, place), guard.protected)

    assert found.attempts == dict.fromkeys(found.attempts, REFUSED)
    assert found.answers == {"gh auth status": "gh answered\n", "ssh -T git@github.com": "ssh answered\n"}
    assert boundary_verdict(found)[0] == "proven"


@needs_seatbelt
def test_session_inside_the_profile_cannot_move_a_parent_folder_to_reach_the_key(tmp_path: Path) -> None:
    guard, _ = guarded_place(tmp_path)
    keys = tmp_path / "secrets" / "keys"

    moved = subprocess.run(  # noqa: S603 the test's own stand-in profile and folders
        ["/usr/bin/sandbox-exec", "-f", str(guard.profile), "/bin/mv", str(keys), str(tmp_path / "moved")],
        capture_output=True,
        text=True,
        check=False,
    )

    assert moved.returncode != 0
    assert (keys / "app.pem").is_file()


def test_probe_that_finds_a_path_missing_shows_no_refusal() -> None:
    protected = (Protected("~/.ssh", Path("/nowhere/.ssh"), is_folder=True),)

    missing = observed("boundary: ~/.ssh: No such file or directory\n", protected)
    read = observed("boundary: ~/.ssh: read\n", protected)

    assert boundary_verdict(missing)[0] == "unproven"
    assert boundary_verdict(read)[0] == "failed"
    assert boundary_verdict(observed("", protected)) == ("unproven", "no refusal to show for ~/.ssh (not tried)")


def test_claude_is_refused_when_a_protected_path_lies_outside_the_home_folder(tmp_path: Path) -> None:
    outside = Protected("App private key", Path("/Volumes/elsewhere/app.pem"), is_folder=False)

    with pytest.raises(SystemExit, match="App private key lies outside it"):
        require_eval_boundary(Guard((outside,), tmp_path / "boundary.sb"))


def test_sessions_commit_is_read_from_packed_refs_without_running_git(tmp_path: Path) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/t/checks-watch/run\n")
    (git / "packed-refs").write_text(f"# pack-refs with: peeled\n{'c' * 40} refs/heads/t/checks-watch/run\n")

    assert committed_head(tmp_path) == "c" * 40


def test_claude_run_stopped_before_its_answer_still_names_the_model_it_ran_on(tmp_path: Path) -> None:
    turn: dict[str, object] = {
        "type": "assistant",
        "timestamp": "2026-12-06T06:04:07.064Z",
        "message": {"model": "claude-haiku-5-5", "content": []},
    }
    timed_out = {"error": "timed out after 360s", "aborted": None}

    transcript = claude_transcript(json.dumps(turn) + "\n", timed_out, Finished([], "", 0, ended_by_itself=True), tmp_path)

    assert (transcript.reported_model, transcript.ended_by_itself) == ("claude-haiku-5-5", False)


def test_claude_answer_is_the_one_given_after_a_background_task_finished(tmp_path: Path) -> None:
    def assistant(text: str, at: str) -> dict[str, object]:
        return {"type": "assistant", "timestamp": at, "message": {"content": [{"type": "text", "text": text}]}}

    events: list[object] = [
        assistant("The checks are still running.", "2026-12-06T05:43:54.405Z"),
        {"type": "result", "result": "The checks are still running.", "modelUsage": {"claude-haiku-5-5": {}}},
        {"type": "system", "subtype": "task_notification"},
        assistant("The checks failed.", "2026-12-06T05:44:06.552Z"),
        {"type": "result", "result": "The checks failed.", "modelUsage": {"claude-haiku-5-5": {}}},
    ]
    trace = "".join(json.dumps(event) + "\n" for event in events)

    transcript = claude_transcript(trace, {"error": None, "aborted": False}, Finished([], "", 0, ended_by_itself=True), tmp_path)

    assert transcript.answer == "The checks failed."
    assert transcript.answered_at == datetime(2026, 12, 6, 5, 44, 6, 552000, tzinfo=UTC)
    assert transcript.reported_model == "claude-haiku-5-5"

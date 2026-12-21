import itertools
import os
import shutil
import subprocess
from pathlib import Path
from typing import IO

import pytest
from tester.reviewer import REVIEW_SCRIPT

DIFF = "diff --git a/x b/x\n"
QUESTION = "Which identity does each catalog commit as?"
STAND_IN = """#!/bin/sh
printf '%s\n' "$@" > "$SAW/prompt"
printf '%s\\0' "$@" > "$SAW/arguments"
env > "$SAW/environment"
find . -type f | sort > "$SAW/files"
cp -R . "$SAW/received"
cat change.diff > "$SAW/diff" 2>/dev/null || true
cat > "$SAW/stdin"
"""


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    (tmp_path / "bin").mkdir()
    (tmp_path / "saw").mkdir()
    for provider in ("claude", "grok"):
        stand_in = tmp_path / "bin" / provider
        stand_in.write_text(STAND_IN)
        stand_in.chmod(0o755)
    folder = tmp_path / "checkout"
    (folder / "docs").mkdir(parents=True)
    (folder / "docs" / "identity.md").write_text("Commits as the bot.\n")
    return folder


def reviewed(
    checkout: Path,
    *arguments: str,
    stdin: IO[str] | int = subprocess.DEVNULL,
    question: str = QUESTION,
    provider: str = "claude",
    model: str = "",
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{checkout.parent / 'bin'}:{os.environ['PATH']}",
        "SAW": str(checkout.parent / "saw"),
        "REVIEW_QUESTION": question,
        "REVIEW_MODEL": model,
    }
    command = [shutil.which("bash") or "bash", str(REVIEW_SCRIPT), provider, *arguments]
    return subprocess.run(command, cwd=checkout, env=env, stdin=stdin, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own review script


def piped_diff(checkout: Path) -> IO[str]:
    piped = checkout.parent / "piped.diff"
    piped.write_text(DIFF)
    return piped.open()


def saw(checkout: Path, name: str) -> str:
    return (checkout.parent / "saw" / name).read_text()


def test_an_evidence_review_with_no_diff_reaches_the_reviewer_with_the_question_and_only_the_copied_evidence(checkout: Path) -> None:
    done = reviewed(checkout, "--evidence", "docs/identity.md")

    assert done.returncode == 0, done.stderr
    assert saw(checkout, "files").split() == ["./evidence/docs/identity.md.txt"]
    assert saw(checkout, "received/evidence/docs/identity.md.txt") == "Commits as the bot.\n"
    assert QUESTION in saw(checkout, "prompt")
    assert '["evidence/docs/identity.md.txt"]' in saw(checkout, "prompt")


@pytest.mark.parametrize("provider", ["claude", "grok"])
def test_neither_an_evidence_review_nor_its_reviewer_reads_a_diff_piped_to_it(checkout: Path, provider: str) -> None:
    with piped_diff(checkout) as stdin:
        done = reviewed(checkout, "--evidence", "docs/identity.md", stdin=stdin, provider=provider)
        unread_from = os.lseek(stdin.fileno(), 0, os.SEEK_CUR)

    assert done.returncode == 0, done.stderr
    assert unread_from == 0
    assert saw(checkout, "stdin") == ""


def test_an_empty_diff_without_evidence_is_still_refused_before_any_reviewer_runs(checkout: Path) -> None:
    done = reviewed(checkout, "docs/identity.md")

    assert done.returncode == 1
    assert not (checkout.parent / "saw" / "prompt").exists()


@pytest.mark.parametrize(
    ("arguments", "question"),
    [
        (("--evidence", "docs/identity.md"), ""),
        (("--evidence",), QUESTION),
        (("--evidence", "../outside.md"), QUESTION),
        (("--evidence", "docs/linked.md"), QUESTION),
        (("--evidence", "shared/notes.md"), QUESTION),
    ],
    ids=["no-question", "no-file", "parent-path", "linked-file", "linked-folder"],
)
def test_an_evidence_review_without_a_question_or_a_file_in_the_checkout_is_refused_before_any_reviewer_runs(
    checkout: Path, arguments: tuple[str, ...], question: str
) -> None:
    (checkout.parent / "outside.md").write_text("outside\n")
    (checkout / "docs" / "linked.md").symlink_to(checkout.parent / "outside.md")
    (checkout.parent / "shared").mkdir()
    (checkout.parent / "shared" / "notes.md").write_text("outside\n")
    (checkout / "shared").symlink_to(checkout.parent / "shared")

    done = reviewed(checkout, *arguments, question=question)

    assert done.returncode == 1
    assert not (checkout.parent / "saw" / "prompt").exists()


@pytest.mark.parametrize("provider", ["claude", "grok"])
def test_a_diff_review_still_hands_over_its_diff_and_context(checkout: Path, provider: str) -> None:
    with piped_diff(checkout) as stdin:
        done = reviewed(checkout, "docs/identity.md", stdin=stdin, provider=provider)

    assert done.returncode == 0, done.stderr
    assert saw(checkout, "files").split() == ["./change.diff", "./context/docs/identity.md.txt"]
    assert saw(checkout, "received/context/docs/identity.md.txt") == "Commits as the bot.\n"
    assert saw(checkout, "diff") == DIFF


def arguments_given(checkout: Path) -> list[str]:
    return saw(checkout, "arguments").split("\0")[:-1]


def flag_values(checkout: Path, flag: str) -> list[str]:
    words = arguments_given(checkout)
    spaced = [value for word, value in itertools.pairwise(words) if word == flag]
    joined = [word.removeprefix(f"{flag}=") for word in words if word.startswith(f"{flag}=")]
    return spaced + joined


def listed(checkout: Path, flag: str) -> list[str]:
    return sorted(item for value in flag_values(checkout, flag) for item in value.split(","))


def grok_review(checkout: Path, model: str = "") -> None:
    with piped_diff(checkout) as stdin:
        done = reviewed(checkout, "docs/identity.md", stdin=stdin, provider="grok", model=model)
    assert done.returncode == 0, done.stderr


def test_a_grok_review_gets_only_tools_that_read(checkout: Path) -> None:
    grok_review(checkout)

    assert listed(checkout, "--tools") == ["grep", "list_dir", "read_file"]
    assert flag_values(checkout, "--sandbox") == ["strict"]


def test_a_grok_review_denies_the_mcp_tools_that_can_still_call_write_and_shell_tools_its_allowlist_left_out(checkout: Path) -> None:
    grok_review(checkout)

    assert "MCPTool" in flag_values(checkout, "--deny")


def test_a_grok_review_denies_shell_edit_and_web_tools_and_runs_without_subagents_memory_or_web_search(checkout: Path) -> None:
    grok_review(checkout)

    assert {"Bash", "Edit", "WebFetch", "WebSearch"} <= set(flag_values(checkout, "--deny"))
    assert {"--no-subagents", "--no-memory", "--disable-web-search"} <= set(arguments_given(checkout))


def test_a_grok_review_approves_no_tool_its_allowlist_left_out(checkout: Path) -> None:
    grok_review(checkout)

    assert flag_values(checkout, "--permission-mode") == ["dontAsk"]
    approving = {"--allow", "--allowedTools", "--allowed-tools", "--always-approve", "--yolo"}
    assert not [word for word in arguments_given(checkout) if word.split("=", 1)[0] in approving]


def test_a_grok_review_runs_headless_with_the_review_question_as_its_prompt(checkout: Path) -> None:
    grok_review(checkout)

    [prompt] = flag_values(checkout, "-p")
    assert "change.diff" in prompt
    assert QUESTION in prompt


def test_a_grok_review_runs_no_claude_or_cursor_hooks_that_could_act_on_review_material(checkout: Path) -> None:
    grok_review(checkout)

    settings = dict(line.split("=", 1) for line in saw(checkout, "environment").splitlines() if "=" in line)
    for vendor in ("CLAUDE", "CURSOR"):
        assert settings[f"GROK_{vendor}_HOOKS_ENABLED"] == "0"
        assert settings[f"GROK_{vendor}_MCPS_ENABLED"] == "0"


def test_a_grok_review_uses_the_requested_model(checkout: Path) -> None:
    grok_review(checkout, model="grok-4.7-build-fast")

    assert flag_values(checkout, "--model") == ["grok-4.7-build-fast"]

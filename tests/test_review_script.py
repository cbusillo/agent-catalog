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
find . -type f | sort > "$SAW/files"
cp -R . "$SAW/received"
cat change.diff > "$SAW/diff" 2>/dev/null || true
cat > "$SAW/stdin"
"""


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    (tmp_path / "bin").mkdir()
    (tmp_path / "saw").mkdir()
    stand_in = tmp_path / "bin" / "claude"
    stand_in.write_text(STAND_IN)
    stand_in.chmod(0o755)
    folder = tmp_path / "checkout"
    (folder / "docs").mkdir(parents=True)
    (folder / "docs" / "identity.md").write_text("Commits as the bot.\n")
    return folder


def reviewed(
    checkout: Path, *arguments: str, stdin: IO[str] | int = subprocess.DEVNULL, question: str = QUESTION
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{checkout.parent / 'bin'}:{os.environ['PATH']}",
        "SAW": str(checkout.parent / "saw"),
        "REVIEW_QUESTION": question,
    }
    command = [shutil.which("bash") or "bash", str(REVIEW_SCRIPT), "claude", *arguments]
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


def test_neither_an_evidence_review_nor_its_reviewer_reads_a_diff_piped_to_it(checkout: Path) -> None:
    with piped_diff(checkout) as stdin:
        done = reviewed(checkout, "--evidence", "docs/identity.md", stdin=stdin)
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


def test_a_diff_review_still_hands_over_its_diff_and_context(checkout: Path) -> None:
    with piped_diff(checkout) as stdin:
        done = reviewed(checkout, "docs/identity.md", stdin=stdin)

    assert done.returncode == 0, done.stderr
    assert saw(checkout, "files").split() == ["./change.diff", "./context/docs/identity.md.txt"]
    assert saw(checkout, "received/context/docs/identity.md.txt") == "Commits as the bot.\n"
    assert saw(checkout, "diff") == DIFF

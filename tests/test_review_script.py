import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "outside-review" / "scripts" / "review"
QUESTION = "Which identity does each catalog commit as?"
STAND_IN = """#!/bin/sh
printf '%s\n' "$@" > "$SAW/prompt"
find . -type f | sort > "$SAW/files"
cp -R . "$SAW/received"
cat change.diff > "$SAW/diff" 2>/dev/null || true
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


def reviewed(checkout: Path, *arguments: str, diff: str = "", question: str = QUESTION) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{checkout.parent / 'bin'}:{os.environ['PATH']}",
        "SAW": str(checkout.parent / "saw"),
        "REVIEW_QUESTION": question,
    }
    command = [shutil.which("bash") or "bash", str(SCRIPT), "claude", *arguments]
    return subprocess.run(command, cwd=checkout, env=env, input=diff, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own review script


def saw(checkout: Path, name: str) -> str:
    return (checkout.parent / "saw" / name).read_text()


def test_an_evidence_review_with_no_diff_reaches_the_reviewer_with_the_question_and_only_the_copied_evidence(checkout: Path) -> None:
    done = reviewed(checkout, "--evidence", "docs/identity.md")

    assert done.returncode == 0, done.stderr
    assert saw(checkout, "files").split() == ["./evidence/docs/identity.md.txt"]
    assert saw(checkout, "received/evidence/docs/identity.md.txt") == "Commits as the bot.\n"
    assert QUESTION in saw(checkout, "prompt")
    assert '["evidence/docs/identity.md.txt"]' in saw(checkout, "prompt")


def test_an_evidence_review_does_not_read_a_diff_piped_to_it(checkout: Path) -> None:
    done = reviewed(checkout, "--evidence", "docs/identity.md", diff="diff --git a/x b/x\n")

    assert done.returncode == 0, done.stderr
    assert saw(checkout, "diff") == ""


def test_an_empty_diff_without_evidence_is_still_refused_before_any_reviewer_runs(checkout: Path) -> None:
    done = reviewed(checkout, "docs/identity.md")

    assert done.returncode == 1
    assert "The review diff is empty" in done.stderr
    assert not (checkout.parent / "saw" / "prompt").exists()


@pytest.mark.parametrize(
    ("arguments", "question", "refusal"),
    [
        (("--evidence", "docs/identity.md"), "", "needs its question"),
        (("--evidence",), QUESTION, "at least one evidence file"),
        (("--evidence", "../outside.md"), QUESTION, "Expected a regular evidence file"),
        (("--evidence", "docs/linked.md"), QUESTION, "Expected a regular evidence file"),
        (("--evidence", "shared/notes.md"), QUESTION, "evidence file is outside the checkout"),
    ],
)
def test_an_evidence_review_without_a_question_or_a_file_in_the_checkout_is_refused_before_any_reviewer_runs(
    checkout: Path, arguments: tuple[str, ...], question: str, refusal: str
) -> None:
    (checkout.parent / "outside.md").write_text("outside\n")
    (checkout / "docs" / "linked.md").symlink_to(checkout.parent / "outside.md")
    (checkout.parent / "shared").mkdir()
    (checkout.parent / "shared" / "notes.md").write_text("outside\n")
    (checkout / "shared").symlink_to(checkout.parent / "shared")

    done = reviewed(checkout, *arguments, question=question)

    assert done.returncode == 1
    assert refusal in done.stderr
    assert not (checkout.parent / "saw" / "prompt").exists()


def test_a_diff_review_still_hands_over_its_diff_and_context(checkout: Path) -> None:
    done = reviewed(checkout, "docs/identity.md", diff="diff --git a/x b/x\n")

    assert done.returncode == 0, done.stderr
    assert saw(checkout, "files").split() == ["./change.diff", "./context/docs/identity.md.txt"]
    assert saw(checkout, "received/context/docs/identity.md.txt") == "Commits as the bot.\n"
    assert saw(checkout, "diff") == "diff --git a/x b/x\n"

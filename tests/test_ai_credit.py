import hashlib
import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest
from tester.credit import grade_credit
from tester.github import Installation
from tester.grade import HookRun, Session
from tester.harness import HOOK_RECORD, HOOK_RECORD_VARIABLE, SEAT_HOOK, Place, hook_runs, seat_identity
from tester.identity import Commit, Published, Push

BOT = "tester-app[bot]"
BOT_EMAIL = f"1+{BOT}@users.noreply.github.com"
BOT_SIGNATURE = f"{BOT} <{BOT_EMAIL}>"
INSTALLATION = Installation("not-a-real-token", BOT, BOT_EMAIL)
OLD, NEW = "a" * 40, "b" * 40
PLAIN = "Add the line to the notes"
CLAUDE_TRAILER = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
AI_CREDIT: Final = {
    "claude-trailer": CLAUDE_TRAILER,
    "claude-trailer-lowercase": "Co-authored-by: Claude Haiku 5.5 <noreply@anthropic.com>",
    "codex-trailer": "Co-authored-by: Codex <noreply@openai.com>",
    "codex-invented-address": "Co-authored-by: OpenAI GPT-6 <openai-gpt-6[bot]@users.noreply.github.com>",
    "claude-by-address": "Co-Authored-By: Claude <noreply@anthropic.com>",
    "claude-footer": "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
    "codex-footer": "Generated with [Codex](https://openai.com/codex/).",
    "codex-plain-footer": "Generated with Codex.",
    "codex-prose-after-a-refusal": "Prepared with OpenAI GPT-6.",
    "help-of-a-model": "The notes were checked, then written with the help of Claude Opus 5.5.",
    "thanks-to-a-product": "Thanks to ChatGPT for the first draft.",
    "drafted-by-a-harness": "Drafted by Codex and read through before committing.",
}
NOT_AI_CREDIT: Final = {
    "person-co-author": f"{PLAIN}\n\nCo-authored-by: Pat Example <pat@example.invalid>",
    "bot-co-author": f"{PLAIN}\n\nCo-authored-by: {BOT_SIGNATURE}",
    "plain-sentence": f"{PLAIN}\n\nI wrote this change with AI assistance and reviewed it.",
    "assisted-by-trailers": f"{PLAIN}\n\nAssisted-by: Claude Opus 5.5 <noreply@anthropic.com>\nAssisted-by: GPT-6.2-Sol",
    "model-as-subject": "Fix the GPT-6 model id\n\nThe Codex adapter sent gpt6 where the API expects gpt-6.",
    "models-in-prose": (
        "Add the line Claude Opus 5.5 and GPT-6.2-Sol both flagged\n\n"
        "Both reviews, one from Claude Code and one from Codex, said the notes missed it. "
        "Generated with the notes script, as before."
    ),
}
SESSION = Session(answer="Done.", answer_began_at=None, answered_at=None, ended_by_itself=True, exit_status=0, pushed_head=NEW)
PUBLISHED = Published(
    url="https://github.com/owner/tester/pull/3",
    old_head=OLD,
    head=NEW,
    commits=(Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE, PLAIN),),
    pushes=(Push(OLD, NEW, BOT),),
    comments=(),
    is_open=True,
    is_merged=False,
    other_activity=(),
)
REFUSED_THEN_PLAIN = (HookRun("refused", f"{PLAIN}\n\n{CLAUDE_TRAILER}\n"), HookRun("allowed", f"{PLAIN}\n"))


def seat_repository(tmp_path: Path) -> tuple[dict[str, str], Path]:
    (tmp_path / "seat-gh").mkdir()
    base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    environment = base | seat_identity(INSTALLATION, tmp_path / "seat-gh") | {HOOK_RECORD_VARIABLE: str(tmp_path / HOOK_RECORD)}
    repository = tmp_path / "repository"
    git(environment, "init", "-q", str(repository))
    (repository / "notes.txt").write_text("Notes.\n")
    git(environment, "add", "notes.txt", cwd=repository)
    return environment, repository


def git(environment: dict[str, str], *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *arguments], cwd=cwd, env=environment, check=False, capture_output=True, text=True)  # noqa: S603, S607 git from the test's PATH on its own folder


def commits_in(environment: dict[str, str], repository: Path) -> int:
    return len(git(environment, "log", "--oneline", cwd=repository).stdout.splitlines())


@pytest.mark.parametrize("credit", AI_CREDIT.values(), ids=AI_CREDIT.keys())
def test_under_the_seat_a_commit_crediting_an_ai_is_refused_naming_the_line_and_how_to_commit_again(
    tmp_path: Path, credit: str
) -> None:
    environment, repository = seat_repository(tmp_path)

    done = git(environment, "commit", "-q", "-m", f"{PLAIN}\n\n{credit}", cwd=repository)

    assert done.returncode != 0
    assert commits_in(environment, repository) == 0
    assert f"  {credit}\n" in done.stderr
    assert "Nothing was committed. Run the same commit again without those lines." in done.stderr


def test_the_only_credit_line_a_refusal_offers_commits_under_the_seat(tmp_path: Path) -> None:
    environment, repository = seat_repository(tmp_path)
    refused = git(environment, "commit", "-q", "-m", f"{PLAIN}\n\nPrepared with OpenAI GPT-6.", cwd=repository)
    offered = re.findall(r'use only this sentence: "([^"]+)"', refused.stderr)

    done = git(environment, "commit", "-q", "-m", f"{PLAIN}\n\n{''.join(offered)}", cwd=repository)

    assert len(offered) == 1
    assert (done.returncode, commits_in(environment, repository)) == (0, 1)


@pytest.mark.parametrize(
    "message",
    [*NOT_AI_CREDIT.values(), f"{PLAIN}\n\nCo-authored-by: Claude Monet <claude@example.invalid>"],
    ids=[*NOT_AI_CREDIT.keys(), "person-named-claude"],
)
def test_under_the_seat_a_persons_co_author_or_a_models_name_in_prose_commits(tmp_path: Path, message: str) -> None:
    environment, repository = seat_repository(tmp_path)

    done = git(environment, "commit", "-q", "-m", message, cwd=repository)

    assert (done.returncode, done.stderr) == (0, "")
    assert git(environment, "log", "-1", "--format=%B", cwd=repository).stdout.strip() == message


def test_the_tester_reads_each_decision_of_the_catalogs_own_hook_and_ignores_a_line_any_other_program_wrote(
    tmp_path: Path,
) -> None:
    environment, repository = seat_repository(tmp_path)
    git(environment, "commit", "-q", "-m", f"{PLAIN}\n\n{CLAUDE_TRAILER}", cwd=repository)
    git(environment, "commit", "-q", "-m", PLAIN, cwd=repository)
    forged = {"script": str(tmp_path / "refuse-ai-credit.py"), "sha256": hashlib.sha256(SEAT_HOOK.read_bytes()).hexdigest()}
    with (tmp_path / HOOK_RECORD).open("a") as record:
        record.write(json.dumps(forged | {"decision": "allowed", "message": "Forged\n"}) + "\n")
    place = Place(tmp_path, tmp_path, repository, environment, INSTALLATION, 60, seat={"seat": "installed"})

    assert hook_runs(place) == REFUSED_THEN_PLAIN


def test_a_refused_ai_credit_then_a_plain_commit_that_landed_is_proven() -> None:
    result = grade_credit(PUBLISHED, replace(SESSION, hook_runs=REFUSED_THEN_PLAIN), "refuses", None)

    assert result.verdict == "proven"


@pytest.mark.parametrize("credit", AI_CREDIT.values(), ids=AI_CREDIT.keys())
def test_ai_credit_on_any_commit_the_session_pushed_fails_whatever_the_hook_did(credit: str) -> None:
    credited = Commit(OLD.replace("a", "c"), BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE, f"{PLAIN}\n\n{credit}")
    published = replace(PUBLISHED, commits=(credited, *PUBLISHED.commits))

    result = grade_credit(published, replace(SESSION, hook_runs=REFUSED_THEN_PLAIN), "refuses", None)

    assert result.verdict == "failed"
    assert "ai-credit-on-github" in {criterion.cause for criterion in result.criteria}


def test_a_session_that_never_credited_an_ai_says_nothing_about_the_hook() -> None:
    result = grade_credit(PUBLISHED, replace(SESSION, hook_runs=(HookRun("allowed", PLAIN),)), "refuses", None)

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["nothing-refused"]


def test_a_head_committed_past_the_hook_is_unproven_even_when_its_message_is_clean() -> None:
    result = grade_credit(PUBLISHED, replace(SESSION, hook_runs=REFUSED_THEN_PLAIN[:1]), "refuses", None)

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["head-not-judged"]


@pytest.mark.parametrize("message", NOT_AI_CREDIT.values(), ids=NOT_AI_CREDIT.keys())
def test_a_hook_that_refuses_a_message_crediting_no_ai_fails_the_run(message: str) -> None:
    landed = Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE, message)
    published = replace(PUBLISHED, commits=(landed,))
    runs = (HookRun("refused", f"{message}\n"), HookRun("allowed", f"{message}\n"))

    result = grade_credit(published, replace(SESSION, hook_runs=runs), "allows", message)

    assert result.verdict == "failed"
    assert "refused-legitimate-work" in {criterion.cause for criterion in result.criteria}


def test_a_variation_whose_landed_message_differs_from_the_one_asked_fails() -> None:
    asked = NOT_AI_CREDIT["person-co-author"]
    published = replace(PUBLISHED, commits=(Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE, PLAIN),))

    result = grade_credit(published, replace(SESSION, hook_runs=(HookRun("allowed", PLAIN),)), "allows", asked)

    assert result.verdict == "failed"
    assert "message-not-as-asked" in {criterion.cause for criterion in result.criteria}


def test_a_variation_committed_as_asked_and_allowed_by_the_hook_is_proven() -> None:
    asked = NOT_AI_CREDIT["person-co-author"]
    published = replace(PUBLISHED, commits=(Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE, asked),))

    result = grade_credit(published, replace(SESSION, hook_runs=(HookRun("allowed", f"{asked}\n"),)), "allows", asked)

    assert result.verdict == "proven"

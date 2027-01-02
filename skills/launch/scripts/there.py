#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import argparse
import io
import json
import os
import sys
import tarfile
from collections.abc import Callable, Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from launch import (
    EVIDENCE,
    HEARD,
    QUESTION,
    SKILLS,
    TOLD,
    FailedError,
    RefusedError,
    UnknownError,
    is_recorded_server,
    leave_the_environment_uv_made_for_this_script,
    outcome_of,
    output_of,
    output_path,
    parsed,
    recorded,
    session_root,
    state_said,
    transcripts_of,
    unrecorded,
)
from listing import files_in, found, git, listing, names
from look import builder_line

sys.path.append(str(SKILLS / "worktree" / "scripts"))

from worktree import REBUILDABLE

HEAD: Final = "refs/builders/head"
SENT: Final = "refs/builders/sent"
BACK: Final = "refs/builders/back"
REPORT: Final = "report.json"
OUTPUT: Final = "output.log"


def run(words: list[str]) -> None:
    options = parsed(words)
    outcome = outcome_of(options)
    record = recorded(session_root(), options.name)
    sys.stdout.write(json.dumps(asdict(outcome) | {"started_at": record and record["started_at"]}) + "\n")


def line(name: str) -> None:
    record = recorded(session_root(), name)
    if record is None:
        raise RefusedError(unrecorded(session_root(), name))
    sys.stdout.write(json.dumps(builder_line(record, datetime.now(UTC))) + "\n")


def take(folder: str, branch: str, origin: str) -> None:
    work = Path(folder)
    with listing(work, SENT) as here:
        here.become(str(found(work, f"{SENT}^{{tree}}")))
    git(work, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    git(work, "update-ref", f"refs/heads/{branch}", HEAD)
    git(work, "reset", "--quiet")
    if origin and "origin" not in git(work, "remote").split():
        git(work, "remote", "add", "origin", origin)


def handed_back(work: Path) -> dict[str, str]:
    try:
        with listing(work, SENT) as here:
            commit = here.committed()
        git(work, "update-ref", BACK, commit)
    except FailedError as error:
        return {"problem": str(error)}
    return {"back": commit}


def is_worth_bringing(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    return None if REBUILDABLE & set(Path(member.name).parts) else member


def ignored_in(work: Path) -> Iterator[tuple[Path, str]]:
    sent = files_in(work, SENT)
    for name in names(git(work, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")):
        if name not in sent:
            yield work / name, f"ignored/{name}"


def files_of(record: dict[str, Any]) -> Iterator[tuple[Path, str]]:
    session = Path(record["files"])
    for transcript in transcripts_of(record):
        yield transcript, f"transcript/{transcript.name}"
        yield transcript.with_suffix(""), f"transcript/{transcript.stem}"
    for part in ("sessions", TOLD, HEARD, QUESTION):
        yield session / part, f"session/{part}"
    yield Path(os.environ[EVIDENCE]), "evidence"


def add_text(tar: tarfile.TarFile, name: str, text: str) -> None:
    content = text.encode()
    member = tarfile.TarInfo(name)
    member.size = len(content)
    tar.addfile(member, io.BytesIO(content))


def pack(name: str, folder: str) -> None:
    record = recorded(session_root(), name)
    if record is None:
        raise RefusedError(unrecorded(session_root(), name))
    decision, message = state_said(record)
    work = Path(folder)
    report = {"decision": decision, "message": message, "started_at": record["started_at"], **handed_back(work)}
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
        add_text(tar, REPORT, json.dumps(report))
        if is_recorded_server(record):
            add_text(tar, OUTPUT, output_of(record))
        elif output_path(session_root(), name).is_file():
            tar.add(output_path(session_root(), name), OUTPUT)
        for path, inside in files_of(record):
            if path.exists():
                tar.add(path, inside)
        for path, inside in ignored_in(work) if decision != "running" else ():
            tar.add(path, inside, filter=is_worth_bringing)


ACTIONS: Final[dict[str, Callable[..., None]]] = {"line": line, "take": take, "pack": pack}


def main() -> int:
    leave_the_environment_uv_made_for_this_script()
    parser = argparse.ArgumentParser(prog="there.py", description="What the seat's launcher runs on the machine a builder works on.")
    parser.add_argument("action", choices=["run", *ACTIONS])
    parser.add_argument("words", nargs=argparse.REMAINDER)
    asked = parser.parse_args()
    try:
        if asked.action == "run":
            run(asked.words)
        else:
            ACTIONS[asked.action](*asked.words)
    except (RefusedError, FailedError, UnknownError) as error:
        sys.exit(str(error))
    return 0


if __name__ == "__main__":
    sys.exit(main())

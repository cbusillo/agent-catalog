# ruff: noqa: INP001 (launch.py and look.py load this module from their own folder, which is not a package)
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from launch import (
    APART,
    EVIDENCE,
    LIMITED_BY,
    ROOT,
    SEAT_ROOT,
    SKILLS,
    FailedError,
    Outcome,
    RefusedError,
    UnavailableError,
    UnknownError,
    bot_of_a_builder,
    brief_named,
    chosen,
    directions,
    held,
    issue_named,
    last_lines,
    moment_left,
    output_path,
    receipt_problem,
    record_path,
    require_name,
    require_unrecorded,
    said_by,
    seat_that_starts,
    session_root,
    where_it_runs,
    written,
)

sys.path.append(str(SKILLS / "worktree" / "scripts"))

from worktree import ALSO_NAMES_OF_WORK, REBUILDABLE

MACHINES: Final = "AGENT_MACHINES"
USUAL_MACHINES: Final = ".config/agent-catalog/machines.json"
SSH: Final = (
    *("ssh", "-a", "-x", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=2"),
    *("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"),
)
SSH_FAILED: Final = 255
LONGEST_SECONDS: Final = 900
COPY_EVERY_SECONDS: Final = 300
REFUSED: Final = 1
STILL_AT_WORK: Final = ("running", "unknown")
LEFT_BEHIND: Final = tuple(f"--exclude={name}/" for name in sorted(REBUILDABLE - ALSO_NAMES_OF_WORK))
CLAIM: Final = """mkdir -p builders && mkdir -m 700 "$1" || exit 2
[ "$(ls builders | wc -l)" -le "$2" ] || { rmdir "$1"; ls builders; exit 1; }"""
REMOVE: Final = 'rm -rf -- "$1"'
LIMITED: Final = ("systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", "OOMPolicy=continue")
LAUNCHER: Final = f"""cd "$1" && export {LIMITED_BY}="$2" {APART}=1 && shift 2 && \
export {ROOT}="$PWD/sessions" {EVIDENCE}="$PWD/evidence" {SEAT_ROOT}="$PWD/seat" && \
exec uv run --script --quiet catalog/skills/launch/scripts/launch.py "$@\""""


@dataclass(frozen=True)
class Desk:
    place: str
    ssh: str
    limits: list[str]
    profile: str
    top: str
    files: str

    @property
    def folder(self) -> str:
        return f"builders/{Path(self.files).name}"

    @property
    def copy(self) -> Path:
        return Path(self.files) / "there"

    @property
    def work(self) -> Path:
        return self.copy / "work"

    @property
    def agreed(self) -> str:
        return f"refs/{self.folder}"


def desk_of(record: dict[str, Any]) -> Desk:
    return Desk(**record["on"])


def machine_named(place: str) -> dict[str, Any]:
    path = Path(os.environ.get(MACHINES) or Path.home() / USUAL_MACHINES)
    try:
        machine = json.loads(path.read_text())[place]
        return {key: machine[key] for key in ("ssh", "most", "limits", "profiles")}
    except (OSError, ValueError, KeyError, TypeError) as error:
        message = f"{path} does not describe {place} ({error!r}); write it as docs/launch.md shows"
        raise RefusedError(message) from error


def ran(asked: str, command: list[str]) -> str:
    try:
        return said_by(asked, command, LONGEST_SECONDS)
    except UnavailableError as error:
        raise FailedError(str(error)) from error


def git(folder: Path, *words: str) -> str:
    return ran(f"git {words[0]} in {folder}", ["git", "-C", str(folder), *words])


def git_over(top: Path, folder: Path, *words: str, index: str = "") -> str:
    own = git(top, "rev-parse", "--absolute-git-dir").strip()
    variables = [f"GIT_INDEX_FILE={index}"] if index else []
    command = ["/usr/bin/env", *variables, "git", f"--git-dir={own}", f"--work-tree={folder}", "-C", str(folder), *words]
    return ran(f"git {words[0]} over {folder}", command)


def tree_of(top: Path, folder: Path) -> str:
    with tempfile.TemporaryDirectory() as made:
        index = Path(made) / "index"
        shutil.copy2(git(top, "rev-parse", "--path-format=absolute", "--git-path", "index").strip(), index)
        git_over(top, folder, "add", "--all", ".", index=str(index))
        return git_over(top, folder, "write-tree", index=str(index)).strip()


def make_alike(top: Path, source: Path, target: Path) -> None:
    before, after = tree_of(top, target), tree_of(top, source)
    if before == after:
        return
    with tempfile.NamedTemporaryFile() as patch:
        exactly = ("--binary", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")
        git(top, "diff", *exactly, f"--output={patch.name}", before, after)
        git_over(top, target, "apply", "--whitespace=nowarn", patch.name)


def over_ssh(desk: Desk, script: str, *words: str, given: str = "") -> subprocess.CompletedProcess[str]:
    command = [*SSH, desk.ssh, shlex.join(["sh", "-lc", script, "sh", *words])]
    try:
        done = subprocess.run(command, input=given, capture_output=True, text=True, timeout=LONGEST_SECONDS, check=False)  # noqa: S603 ssh to the machine Chris's own file names
    except (subprocess.TimeoutExpired, OSError) as error:
        message = f"{desk.place} could not be asked ({error.__class__.__name__})"
        raise UnknownError(message) from error
    if done.returncode == SSH_FAILED:
        message = f"{desk.place} could not be reached ({' '.join(done.stderr.split())[-300:]})"
        raise UnknownError(message)
    return done


def launcher_there(desk: Desk, *words: str, given: str = "") -> subprocess.CompletedProcess[str]:
    limited = shlex.join((*LIMITED, *(word for limit in desk.limits for word in ("-p", limit))))
    done = over_ssh(desk, LAUNCHER, desk.folder, limited, *words, given=given)
    if not done.stdout.strip():
        message = f"the launcher on {desk.place} gave no answer ({' '.join(done.stderr.split())[-300:]})"
        raise UnknownError(message)
    return done


def rsync(source: str, target: str, *filters: str) -> None:
    command = ["rsync", "-a", "--delete-after", "--modify-window=-1", *LEFT_BEHIND, *filters, "-e", shlex.join(SSH), source, target]
    ran(f"rsync from {source}", command)


def send(desk: Desk, part: str) -> None:
    top = Path(desk.top)
    shutil.rmtree(desk.work / ".git", ignore_errors=True)
    git(top, "init", "--quiet", "-b", git(top, "branch", "--show-current").strip() or "work", str(desk.work))
    branches = ("+HEAD:refs/seat/head", "+refs/remotes/origin/*:refs/remotes/origin/*")
    git(desk.work, "fetch", "--quiet", "--no-tags", desk.top, *branches)
    git(desk.work, "reset", "--quiet", "--hard", "refs/seat/head")
    make_alike(top, top, desk.work)
    rsync(f"{desk.copy}/{part}", f"{desk.ssh}:{desk.folder}/{part}")
    git(top, "update-ref", desk.agreed, tree_of(top, desk.work))


def put_in_the_worktree(desk: Desk) -> None:
    top = Path(desk.top)
    agreed, back = git(top, "rev-parse", desk.agreed).strip(), tree_of(top, desk.work)
    if back == agreed:
        return
    if tree_of(top, top) not in {agreed, back}:
        message = (
            f"the files in {top} changed since they were sent, so its changes were not put in. They are safe in {desk.work}. "
            f"In {top}, git diff {agreed} {back} shows them: take what you want, run git update-ref {desk.agreed} {back}, "
            "then run this again"
        )
        raise FailedError(message)
    make_alike(top, desk.work, top)
    git(top, "update-ref", desk.agreed, back)


def bring(record: dict[str, Any], *, ended: bool) -> None:
    desk, files = desk_of(record), Path(record["files"])
    with held(files, "carrying"):
        rsync(f"{desk.ssh}:{desk.folder}/", f"{desk.copy}/")
        there = json.loads((desk.copy / "sessions" / f"{record['name']}.json").read_text())
        if there["harness"] == "claude":
            only_its_own = ("/projects/", "/projects/*/", f"/projects/*/{there['conversation']}**")
            filters = (*(f"--include={path}" for path in only_its_own), "--exclude=*", "--prune-empty-dirs")
            rsync(f"{desk.ssh}:{desk.profile}/", f"{files}/transcript/", *filters)
        (files / "brought").touch()
        if ended:
            put_in_the_worktree(desk)


def what_is_here(desk: Desk) -> str:
    when = moment_left(Path(desk.files) / "brought")
    if not when:
        return "Nothing of it has come back yet"
    return f"Its copy of {datetime.fromtimestamp(when).astimezone():%B %-d, %-I:%M %p} is in {desk.files}"


def remove_there(desk: Desk) -> None:
    done = over_ssh(desk, REMOVE, desk.folder)
    if done.returncode != 0:
        message = f"{desk.folder} on {desk.place} was not removed ({' '.join(done.stderr.split())[-300:]})"
        raise FailedError(message)


def claim(desk: Desk, most: int) -> None:
    done = over_ssh(desk, CLAIM, desk.folder, str(most))
    if done.returncode == REFUSED:
        message = f"{desk.place} takes {most} builders, and these are not closed: {' '.join(done.stdout.split())}"
        raise RefusedError(message)
    if done.returncode != 0:
        message = f"{desk.place} could not make {desk.folder} ({' '.join(done.stderr.split())[-300:]})"
        raise FailedError(message)


def fill(desk: Desk, brief: Path, cwd: Path) -> None:
    for folder in ("catalog", "evidence", "seat/bot"):
        (desk.copy / folder).mkdir(parents=True)
    make_alike(SKILLS.parent, SKILLS.parent, desk.copy / "catalog")
    shutil.copy(brief, desk.copy / "brief.md")
    (desk.copy / "directions.json").write_text(json.dumps([asdict(direction) for direction in directions(cwd)]))
    names = {name: text for name, text in bot_of_a_builder().items() if name.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
    (desk.copy / "seat" / "bot" / "claude.json").write_text(json.dumps({"env": names | {"GIT_TERMINAL_PROMPT": "0"}}))


def undo(root: Path, name: str, desk: Desk) -> str:
    record_path(root, name).unlink(missing_ok=True)
    shutil.rmtree(desk.files)
    try:
        remove_there(desk)
    except (FailedError, UnknownError) as error:
        return f". Remove what was sent by hand: {error}"
    return ""


def start_there(options: argparse.Namespace) -> Outcome:
    root, name = session_root(), options.name
    require_name(name)
    issue, brief, machine = issue_named(options.issue), brief_named(options.brief), machine_named(options.on)
    if options.only_reads:
        message = "--only-reads starts only here, not on a machine"
        raise RefusedError(message)
    cwd = Path(options.cwd or Path.cwd()).resolve()
    top = Path(git(cwd, "rev-parse", "--show-toplevel").strip())
    choice = chosen(options)
    profile = machine["profiles"].get(str(choice.account.profile))
    if profile is None:
        message = (
            f"{options.on} is not signed in to {where_it_runs(choice.account)}, {choice.account.profile}, so nothing was started. "
            "Start without --on, or name a profile its entry in the machine file has with --harness and --profile"
        )
        raise RefusedError(message)
    with held(root, name):
        require_unrecorded(root, name)
        files = tempfile.mkdtemp(prefix=f"{name}-", dir=root)
        desk = Desk(options.on, machine["ssh"], machine["limits"], profile, str(top), files)
        began = datetime.now(UTC)
        record = {
            "name": name,
            "harness": choice.harness,
            "why": choice.why,
            "model": options.model,
            "brief": str(brief),
            "cwd": str(cwd),
            "issue": issue,
            "seat": seat_that_starts(),
            "files": files,
            "socket": "",
            "on": asdict(desk),
            "started_at": began.isoformat(),
        }
        try:
            claim(desk, machine["most"])
            fill(desk, brief, cwd)
            send(desk, "")
            written(root, name, record)
        except (RefusedError, FailedError, UnknownError) as error:
            message = f"nothing was started on {desk.place}: {error}{undo(root, name, desk)}"
            raise (RefusedError if isinstance(error, RefusedError) else FailedError)(message) from error
        words = [
            *("start", name, "--brief", "brief.md", "--cwd", f"work/{cwd.relative_to(top)}", "--directions", "directions.json"),
            *("--harness", choice.harness, "--because", choice.why, "--profile", profile),
            *(["--model", options.model] if options.model else []),
            *(["--issue", issue] if issue else []),
        ]
        try:
            done = launcher_there(desk, *words)
        except UnknownError as error:
            message = f"{error}. The session may be running there: check it with launch.py status {name}"
            raise UnknownError(message) from error
        if done.returncode == REFUSED:
            message = f"{desk.place} {done.stdout.strip()}{undo(root, name, desk)}"
            raise RefusedError(message)
    said = f"{done.stdout.strip()}\nIt runs on {desk.place}, on {where_it_runs(choice.account)}. Watch it through ssh -t {desk.ssh}"
    unsent = receipt_problem(choice.account, began) if choice.account.account_id and done.returncode == 0 else None
    if unsent:
        said += f"\nIts launch receipt was not sent: {unsent}. The session runs, so do not start it again"
    decision = "unknown" if done.returncode else "started"
    return Outcome("start", decision, name, said + choice.capacity, exit_code=2 if unsent else 0)


def state_there(record: dict[str, Any]) -> tuple[str, str]:
    desk = desk_of(record)
    said = launcher_there(desk, "status", record["name"]).stdout.strip()
    state = re.match(rf"{record['name']}: (\w+)", said)
    if state is None:
        message = f"{desk.place} answered: {said}"
        raise UnknownError(message)
    return state[1], said


def heard_from(record: dict[str, Any]) -> tuple[str, str]:
    desk = desk_of(record)
    try:
        state, said = state_there(record)
    except UnknownError as error:
        message = f"{error}. A builder there goes on without this connection. {what_is_here(desk)}"
        raise UnknownError(message) from error
    said += f"\nIt runs on {desk.place}: watch it through ssh -t {desk.ssh}"
    try:
        if state != "running" or time.time() - moment_left(Path(desk.files) / "brought") > COPY_EVERY_SECONDS:
            bring(record, ended=state not in STILL_AT_WORK)
    except FailedError as error:
        return state, f"{said}. Its work did not all come back: {error}"
    return state, f"{said}. {what_is_here(desk)}"


def tell_there(root: Path, record: dict[str, Any], text: str, options: argparse.Namespace) -> Outcome:
    desk, name = desk_of(record), record["name"]
    with held(root, name):
        if state_there(record)[0] not in STILL_AT_WORK:
            bring(record, ended=True)
            send(desk, "work/")
        account = {"same": ["--same-account"], "next": ["--use-next"]}.get(options.choice, [])
        done = launcher_there(desk, "tell", name, "/dev/stdin", "--within", str(options.within), *account, given=text)
    return Outcome("tell", "told", name, done.stdout.strip(), exit_code=done.returncode)


def close_there(root: Path, record: dict[str, Any]) -> Outcome:
    desk, name = desk_of(record), record["name"]
    if not record.get("closed_at"):
        done = launcher_there(desk, "close", name)
        if done.returncode != 0:
            return Outcome("close", "open", name, f"{done.stdout.strip()}\n{what_is_here(desk)}", exit_code=done.returncode)
        try:
            bring(record, ended=True)
        except FailedError as error:
            message = f"{name} was not closed, because its work is not all back: {error}"
            raise FailedError(message) from error
        written(root, name, record | {"closed_at": datetime.now(UTC).isoformat()})
        git(Path(desk.top), "update-ref", "-d", desk.agreed)
    remove_there(desk)
    log = desk.copy / "sessions" / f"{name}.log"
    output = log.read_text() if log.is_file() else ""
    output_path(root, name).write_text(output)
    message = (
        f"closed {name}: it had ended on {desk.place}, and its folder there is gone. Its changes are in {desk.top}, uncommitted, "
        f"and all else of it in {desk.files}.\nIts last lines:\n{last_lines(output)}"
    )
    return Outcome("close", "closed", name, message, confirmed_gone=True)

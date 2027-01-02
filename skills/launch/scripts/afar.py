# ruff: noqa: INP001 (launch.py, look.py and there.py load this module from their own folder, which is not a package)
import argparse
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Generator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from string import Template
from typing import IO, Any, Final

from launch import (
    EVIDENCE,
    HARNESSES,
    PROVIDERS,
    REACHED_BY,
    ROOT,
    SEAT_ROOT,
    SKILLS,
    STARTED_BY,
    USING_SKILLS,
    Account,
    AwayError,
    Choice,
    FailedError,
    Outcome,
    RefusedError,
    UnavailableError,
    UnknownError,
    account_snapshot,
    bot_of_a_builder,
    brief_named,
    capacity_note,
    described,
    directions,
    entries_for,
    held,
    is_json_list,
    is_json_object,
    is_seat_entry,
    issue_named,
    last_lines,
    moment_left,
    objects_in,
    output_path,
    private_text,
    receipt_problem,
    record_path,
    repository_at,
    require_name,
    require_unrecorded,
    seat_that_starts,
    session_root,
    startable_by_room,
    use_next_row,
    where_it_runs,
    written,
)
from listing import files_in, found, git, listing, names

MACHINES: Final = "AGENT_MACHINES"
USUAL_MACHINES: Final = ".config/agent-catalog/machines.json"
THE_MACHINE_FILE: Final = "the machine file"
CATALOG: Final = SKILLS.parent
LOGIN_FILES: Final = {"claude": ".credentials.json", "codex": "auth.json"}
SIGN_IN: Final = {"claude": "claude auth login", "codex": "codex login"}
NAMED_BY_PROFILE: Final = "the login --profile names there"
HOME_VARIABLES: Final = ("PATH", "HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK", "TMPDIR")
SSH: Final = (
    *("ssh", "-a", "-x", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"),
    *("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"),
)
SSH_COULD_NOT_CONNECT: Final = 255
ASK_SECONDS: Final = 30
LOOK_SECONDS: Final = 12
START_SECONDS: Final = 300
CARRY_SECONDS: Final = 900
BRING_BACK_EVERY: Final = timedelta(minutes=5)
BUILDER: Final = "builder"
WITH_THE_USERS_PROGRAMS: Final = """exec 3>&1 1>&2
if [ -r "$HOME/.profile" ]; then . "$HOME/.profile"; fi
export PATH="$HOME/.local/bin:$PATH"
exec 1>&3 3>&-
"""
CLAIM: Final = """for tool in git uv tmux "$3"; do command -v "$tool" > /dev/null || { echo "without $tool"; exit; }; done
if ! [ -s "$HOME/$4" ]; then echo signed-out; exit; fi
if ! mkdir -m 700 "$HOME/builder" 2> /dev/null; then
  owner=$(cat "$HOME/builder/for" 2> /dev/null)
  if [ "$owner" != "$1" ] || [ -e "$HOME/builder/sessions/$2.json" ]; then echo "busy $owner"; exit; fi
fi
printf '%s' "$1" > "$HOME/builder/for"
git init --quiet "$HOME/builder/work" && mkdir -p -m 700 "$HOME/builder/evidence" && echo "free $HOME"
"""
ONLY_WITH_THIS_BUILDER: Final = """[ "$(cat "$HOME/builder/for" 2> /dev/null)" = "$1" ] || exit 66
shift
"""
NO_SUCH_BUILDER: Final = 66
RELEASE: Final = """[ "$(cat "$HOME/builder/for" 2> /dev/null)" = "$1" ] || exit 0
rm -rf -- "$HOME/builder"
"""


@dataclass(frozen=True)
class Machine:
    place: str
    users: list[str]
    logins: list[dict[str, str]]


@dataclass(frozen=True)
class Desk:
    place: str
    to: str
    home: str
    top: str
    refs: str
    owner: str

    @property
    def folder(self) -> str:
        return f"{self.home}/{BUILDER}"

    @property
    def work(self) -> str:
        return f"{self.folder}/work"

    @property
    def placed(self) -> str:
        return f"{self.refs}/placed"

    @property
    def back(self) -> str:
        return f"{self.refs}/back"


def desk_of(record: dict[str, Any]) -> Desk:
    return Desk(**record["on"])


def is_login_there(value: object) -> bool:
    if not is_json_object(value) or not isinstance(value.get("profile"), str) or value["profile"].startswith("/"):
        return False
    return is_seat_entry(value | {"profile": f"/{value['profile']}"})


def is_a_user_to_reach(value: object) -> bool:
    return isinstance(value, str) and bool(value) and not value.startswith("-") and not set(value) & set(" :/")


def machine_named(place: str) -> Machine:
    path = Path(os.environ.get(MACHINES) or Path.home() / USUAL_MACHINES)
    try:
        found_there = json.loads(private_text(path, THE_MACHINE_FILE))
    except ValueError as error:
        message = f"{THE_MACHINE_FILE} {path} is not JSON; write it as docs/launch.md shows"
        raise RefusedError(message) from error
    machine = found_there.get(place) if is_json_object(found_there) else None
    if not is_json_object(machine):
        message = f"{THE_MACHINE_FILE} {path} names no machine {place}; write it as docs/launch.md shows"
        raise RefusedError(message)
    users, logins = machine.get("users"), machine.get("logins")
    if not (is_json_list(users) and users and all(map(is_a_user_to_reach, users))):
        message = f"{place} in {path} must list its users, each as ssh reaches it"
        raise RefusedError(message)
    if not (is_json_list(logins) and logins and all(map(is_login_there, logins))):
        message = f"{place} in {path} must list its logins, each with a profile folder named from the user's home there"
        raise RefusedError(message)
    return Machine(place, users, logins)


def login_picked(snapshot: dict[str, Any], machine: Machine, harness: str) -> tuple[Account | None, str]:
    row, why = use_next_row(snapshot, PROVIDERS[harness])
    shared = [member for member in objects_in(snapshot.get("accounts")) if member.get("configurationID") == row["configurationID"]]
    fitting = [entry for entry in entries_for(machine.logins, row) if len(shared) == 1 or entry.get("label")]
    if len(fitting) != 1:
        return None, described(row)
    return Account(Path(fitting[0]["profile"]), row["provider"], row["id"], row["label"], why), described(row)


def chosen_there(options: argparse.Namespace, machine: Machine) -> Choice:
    if options.profile is not None:
        if not options.harness or Path(options.profile).is_absolute():
            message = "on a machine, --profile names a folder from the user's home there, and --harness the agent it belongs to"
            raise RefusedError(message)
        return Choice(options.harness, Account(Path(options.profile)), options.because or "--harness names it")
    if ((options.model or options.because) and not options.harness) or (options.harness and not options.because):
        message = "--harness needs --because with the reason, and --model and --because need --harness"
        raise RefusedError(message)
    snapshot = account_snapshot()
    startable = startable_by_room(snapshot)
    picks: list[str] = []
    for harness in [options.harness] if options.harness else [harness for harness, _ in startable]:
        account, picked = login_picked(snapshot, machine, harness)
        if account is not None:
            why = options.because or "Context Panel ranks its provider first for quota room among the logins there"
            return Choice(harness, account, why, capacity_note(startable))
        picks.append(picked)
    has = ", ".join(
        f"{login['provider']} configurationID {login['configurationID']} in {login['profile']}" for login in machine.logins
    )
    message = (
        f"Use next picks {' and '.join(picks)}, and {machine.place} is signed in to none of them, so nothing was started. It has: "
        f"{has}. "
        "Start here without --on, or name a login there all the same with --harness, --because and --profile FOLDER"
    )
    raise RefusedError(message)


def plain_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in HOME_VARIABLES if name in os.environ}


def over_ssh(desk: Desk, words: list[str], seconds: int, given: IO[bytes] | None = None, into: IO[bytes] | None = None) -> str:
    command = [*SSH, desk.to, shlex.join(words)]
    try:
        done = subprocess.run(  # noqa: S603 ssh to the machine the seat's own file names
            command,
            stdin=given or subprocess.DEVNULL,
            stdout=into or subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=seconds,
            check=False,
            env=plain_environment(),
        )
    except subprocess.TimeoutExpired as error:
        message = f"{desk.place} did not answer within {seconds} seconds"
        raise AwayError(message) from error
    except OSError as error:
        message = f"ssh could not be run ({error.strerror})"
        raise AwayError(message) from error
    said = " ".join(done.stderr.decode(errors="replace").split())[-600:] or "nothing"
    if done.returncode == SSH_COULD_NOT_CONNECT:
        message = f"{desk.place} could not be reached ({said})"
        raise AwayError(message)
    if done.returncode == NO_SUCH_BUILDER:
        message = (
            f"{desk.place} no longer has this builder, perhaps because it was rebuilt. Take what came back, then move the session's "
            "record aside by hand"
        )
        raise UnknownError(message)
    if done.returncode != 0:
        message = f"{desk.place} answered with an error ({said})"
        raise FailedError(message)
    return "" if into else done.stdout.decode()


def script_there(desk: Desk, script: str, *words: str) -> str:
    return over_ssh(desk, ["sh", "-c", WITH_THE_USERS_PROGRAMS + script, "sh", *words], ASK_SECONDS)


def program_there(desk: Desk, *words: str) -> list[str]:
    variables = {
        ROOT: f"{desk.folder}/sessions",
        EVIDENCE: f"{desk.folder}/evidence",
        SEAT_ROOT: f"{desk.folder}/seat",
        REACHED_BY: desk.to,
        STARTED_BY: desk.work,
    }
    program = f"{desk.folder}/catalog/skills/launch/scripts/there.py"
    return [
        *("sh", "-c", f'{ONLY_WITH_THIS_BUILDER}{WITH_THE_USERS_PROGRAMS}exec env "$@"', "sh", desk.owner),
        *(f"{name}={value}" for name, value in variables.items()),
        *("uv", "run", "--script", "--quiet", program, *words),
    ]


def answered(desk: Desk, *words: str, seconds: int = ASK_SECONDS, given: IO[bytes] | None = None) -> dict[str, Any]:
    said = over_ssh(desk, program_there(desk, "run", *words), seconds, given)
    try:
        return json.loads(said.splitlines()[-1])
    except (ValueError, IndexError) as error:
        message = f"{desk.place} gave no clear answer to {words[0]}"
        raise UnknownError(message) from error


def carry(desk: Desk, action: str, *refs: str) -> None:
    secretly = {"GIT_SSH_COMMAND": shlex.join(SSH), "GIT_SSH_VARIANT": "ssh", "GIT_TERMINAL_PROMPT": "0"}
    options = ["--force", "--no-verify"] if action == "push" else ["--no-tags", "--no-write-fetch-head"]
    command = ["git", "-C", desk.top, action, "--quiet", *options, f"{desk.to}:{desk.work}", *refs]
    try:
        done = subprocess.run(  # noqa: S603 git between the worktree and the machine the seat's own file names
            command, env=plain_environment() | secretly, capture_output=True, text=True, timeout=CARRY_SECONDS, check=False
        )
    except subprocess.TimeoutExpired as error:
        message = f"git {action} with {desk.place} did not end within {CARRY_SECONDS} seconds"
        raise AwayError(message) from error
    if done.returncode != 0:
        message = f"git {action} with {desk.place} failed ({' '.join(done.stderr.split())[-600:]})"
        raise FailedError(message)


def is_an_environment_file(name: str) -> bool:
    return Path(name).name == ".env" or Path(name).name.startswith(".env.")


def require_no_loose_environment_file(top: Path, tree: str) -> None:
    loose = sorted(filter(is_an_environment_file, files_in(top, tree) - files_in(top, "HEAD")))
    if loose:
        message = f"{', '.join(loose)} in {top} would travel, because Git does not ignore it. Ignore it, commit it or move it away"
        raise RefusedError(message)


def main_branch_known_here(top: Path) -> list[str]:
    branches = git(
        top, "for-each-ref", "--format=%(symref) %(refname)", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"
    ).split()
    return [f"{branches[0]}:{branches[0]}"] if branches else []


def send(desk: Desk, origin: str = "") -> None:
    top = Path(desk.top)
    with listing(top, found(top, desk.placed)) as here:
        require_no_loose_environment_file(top, here.tree)
        commit = here.committed()
    branch = git(top, "branch", "--show-current").strip() or "work"
    carry(desk, "push", "HEAD:refs/builders/head", f"{commit}:refs/builders/sent", *main_branch_known_here(top))
    over_ssh(desk, program_there(desk, "take", desk.work, branch, origin), CARRY_SECONDS)
    git(top, "update-ref", desk.placed, commit)


def bot_there(desk: Desk) -> str:
    bot = bot_of_a_builder()
    seat = f"{desk.folder}/catalog/seat"
    values = {
        "bot_login": bot.get("GIT_AUTHOR_NAME", ""),
        "bot_email": bot.get("GIT_AUTHOR_EMAIL", ""),
        "gh_config_dir": f"{desk.folder}/seat/no-login",
        "gh_folder": f"{desk.folder}/seat/no-gh",
        "person_gh_config_dir": "",
        "app_env": "",
        "shell_folder": f"{seat}/shell",
        "seat_folder": seat,
    }
    template = json.loads((CATALOG / "seat" / "bot-identity.json").read_text())
    return json.dumps({"env": {name: Template(text).safe_substitute(values) for name, text in template.items()}})


def send_the_catalog(desk: Desk, texts: dict[str, str]) -> None:
    listed = names(git(CATALOG, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    with tempfile.TemporaryFile() as made:
        with tarfile.open(fileobj=made, mode="w|") as tar:
            for name in listed:
                if os.path.lexists(CATALOG / name):
                    tar.add(CATALOG / name, f"catalog/{name}", recursive=False)
            for name, text in texts.items():
                member = tarfile.TarInfo(name)
                member.size = len(text.encode())
                member.mode = 0o600
                tar.addfile(member, io.BytesIO(text.encode()))
        made.seek(0)
        over_ssh(desk, ["tar", "-xf", "-", "--no-same-owner", "-C", desk.folder], CARRY_SECONDS, given=made)


def claimed(machine: Machine, choice: Choice, name: str, wanted: Desk) -> Desk:
    problems: list[str] = []
    login = f"{choice.account.profile}/{LOGIN_FILES[choice.harness]}"
    for user in machine.users:
        desk = replace(wanted, to=user)
        try:
            said, _, rest = script_there(desk, CLAIM, desk.owner, name, HARNESSES[choice.harness][0], login).strip().partition(" ")
        except (UnknownError, FailedError) as error:
            problems.append(f"{user}: {error}")
            continue
        if said == "free":
            return replace(desk, home=rest)
        problems.append(
            {
                "busy": f"{user} has a builder that is not closed, {rest or 'unnamed'}",
                "signed-out": f"{user} is not signed in: run ssh -t {user} {shlex.quote(SIGN_IN[choice.harness])} once",
                "without": f"{user} has no {rest}: install it there",
            }.get(said, f"{user} gave no clear answer")
        )
    message = f"no builder can start on {machine.place}, and nothing was started. {'. '.join(problems)}"
    raise RefusedError(message)


def release(desk: Desk) -> None:
    over_ssh(desk, ["sh", "-c", RELEASE, "sh", desk.owner], CARRY_SECONDS)


def owner_of(root: Path, name: str) -> str:
    return f"{root.resolve()}/{name}"


def forget(desk: Desk, *refs: str) -> None:
    for ref in refs:
        if found(Path(desk.top), ref):
            git(Path(desk.top), "update-ref", "-d", ref)


@contextlib.contextmanager
def undone_when_it_fails(root: Path, name: str, desk: Desk, files: Path) -> Generator[None]:
    try:
        yield
    except (RefusedError, FailedError, UnknownError) as error:
        forget(desk, desk.placed)
        shutil.rmtree(files)
        left = ""
        try:
            release(desk)
        except (FailedError, UnknownError) as problem:
            left = f". Its folder there stays until the same start runs again: {problem}"
        record_path(root, name).unlink(missing_ok=True)
        message = f"nothing was started on {desk.place}, because {error}{left}"
        raise (RefusedError if isinstance(error, RefusedError) else FailedError)(message) from error


def top_of(cwd: Path) -> Path:
    try:
        return Path(git(cwd, "rev-parse", "--show-toplevel").strip())
    except FailedError as error:
        message = f"{cwd} is not in a Git checkout, and only files Git lists travel to a machine"
        raise RefusedError(message) from error


def origin_known(cwd: Path) -> str:
    try:
        return f"https://github.com/{repository_at(cwd)}.git"
    except UnavailableError:
        return ""


def start_there(options: argparse.Namespace) -> Outcome:
    root = session_root()
    require_name(options.name)
    require_unrecorded(root, options.name)
    issue = issue_named(options.issue)
    brief = brief_named(options.brief)
    if options.only_reads:
        message = "--only-reads starts only here, not on a machine"
        raise RefusedError(message)
    if not USING_SKILLS.is_file():
        message = (
            "this launcher is a copy that runs alone, and a machine needs the whole catalog. Start from a checkout of the catalog"
        )
        raise RefusedError(message)
    cwd = Path(options.cwd or Path.cwd()).resolve()
    top = top_of(cwd)
    machine = machine_named(options.on)
    choice = chosen_there(options, machine)
    bot_of_a_builder()
    given = directions(cwd)
    with held(root, options.name):
        require_unrecorded(root, options.name)
        files = Path(tempfile.mkdtemp(prefix=f"{options.name}-", dir=root))
        wanted = Desk(machine.place, "", "", str(top), f"refs/builders/{files.name}", owner_of(root, options.name))
        try:
            desk = claimed(machine, choice, options.name, wanted)
        except RefusedError:
            files.rmdir()
            raise
        record: dict[str, Any] = {
            "name": options.name,
            "harness": choice.harness,
            "why": choice.why,
            "model": options.model,
            "brief": str(brief),
            "cwd": str(cwd),
            "issue": issue,
            "seat": seat_that_starts(),
            "files": str(files),
            "socket": "",
            "on": asdict(desk),
            "started_at": datetime.now(UTC).isoformat(),
        }
        written(root, options.name, record)
        with undone_when_it_fails(root, options.name, desk, files):
            send_the_catalog(
                desk,
                {
                    "brief.md": brief.read_text(),
                    "directions.json": json.dumps([asdict(direction) for direction in given]),
                    "seat/bot/claude.json": bot_there(desk),
                },
            )
            send(desk, origin_known(cwd))
        answer = started_there(desk, options, choice, cwd.relative_to(top), issue)
        if answer["decision"] in {"refused", "failed"}:
            with undone_when_it_fails(root, options.name, desk, files):
                raise (RefusedError if answer["decision"] == "refused" else FailedError)(answer["message"].partition(": ")[2])
    return told_of_the_start(options.name, record, choice, answer)


def started_there(desk: Desk, options: argparse.Namespace, choice: Choice, inside: Path, issue: str | None) -> dict[str, Any]:
    words = [
        *("start", options.name, "--brief", f"{desk.folder}/brief.md", "--cwd", str(Path(desk.work) / inside)),
        *("--directions", f"{desk.folder}/directions.json", "--harness", choice.harness, "--because", choice.why),
        *("--profile", f"{desk.home}/{choice.account.profile}"),
        *(["--model", options.model] if options.model else []),
        *(["--issue", issue] if issue else []),
    ]
    try:
        return answered(desk, *words, seconds=START_SECONDS)
    except (UnknownError, FailedError) as error:
        message = f"{error}. The session may be running there: check it with launch.py status {options.name}"
        raise UnknownError(message) from error


def told_of_the_start(name: str, record: dict[str, Any], choice: Choice, answer: dict[str, Any]) -> Outcome:
    desk, account = desk_of(record), choice.account
    if answer["decision"] != "started":
        return Outcome("start", "unknown", name, f"on {desk.place}: {answer['message']}")
    login = where_it_runs(account) if account.account_id else NAMED_BY_PROFILE
    message = (
        f"started {name} on {desk.place}, as {desk.to}: {choice.harness} works on {record['brief']} in a copy of {desk.top}, "
        f"on {login}, signed in there in {account.profile}.\n{answer['message'].partition('\n')[2]}{choice.capacity}"
    )
    unsent = receipt_problem(account, datetime.fromisoformat(record["started_at"])) if account.account_id else None
    if unsent:
        message += f"\nIts launch receipt was not sent: {unsent}. The session runs, so do not start it again"
    return Outcome("start", "started", name, message, exit_code=2 if unsent else 0)


def brought(record: dict[str, Any]) -> Path:
    return Path(record["files"]) / "back"


def last_report(record: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads((brought(record) / "report.json").read_text())
    except FileNotFoundError:
        return {}


def what_is_here(record: dict[str, Any]) -> str:
    when = moment_left(brought(record) / "report.json")
    if not when:
        return "Nothing of it has come back yet"
    return f"Its files as of {datetime.fromtimestamp(when).astimezone():%B %-d, %-I:%M %p} are here, the rest in {brought(record)}"


def heard_from(record: dict[str, Any]) -> tuple[str, str]:
    desk, name = desk_of(record), record["name"]
    if record.get("closed_at"):
        return "closed", f"{name}: closed at {record['closed_at']}, on {desk.place}"
    try:
        answer = answered(desk, "status", name)
    except AwayError as error:
        message = f"{error}. A builder there goes on without this connection. {what_is_here(record)}"
        raise AwayError(message) from error
    except (UnknownError, FailedError) as error:
        message = f"{error}. {what_is_here(record)}"
        raise UnknownError(message) from error
    decision = answer["decision"]
    if decision == "refused":
        return (
            "unknown",
            f"{name}: unknown: its start on {desk.place} never ended. {what_is_here(record)}",
        )
    said = f"{answer['message']}\nIt runs on {desk.place}, as {desk.to}"
    if decision == "unknown":
        return decision, said
    try:
        if is_due(record, answer):
            bring(record)
        put_in_the_worktree(record)
    except (FailedError, UnknownError) as error:
        return decision, f"{said}\nIts work did not all come back: {error}"
    return decision, f"{said}. {what_is_here(record)}"


def is_due(record: dict[str, Any], answer: dict[str, Any]) -> bool:
    last = last_report(record)
    if answer["decision"] == "running":
        return time.time() - moment_left(brought(record) / "report.json") > BRING_BACK_EVERY.total_seconds()
    return "problem" in last or (last.get("decision"), last.get("started_at")) != (answer["decision"], answer["started_at"])


def without_links_that_lead_out(member: tarfile.TarInfo, folder: str) -> tarfile.TarInfo | None:
    try:
        return tarfile.data_filter(member, folder)
    except tarfile.AbsoluteLinkError, tarfile.LinkOutsideDestinationError, tarfile.SpecialFileError:
        return None


def bring(record: dict[str, Any]) -> dict[str, Any]:
    desk, back, files = desk_of(record), brought(record), Path(record["files"])
    with held(files.parent, f"{record['name']}.back"), tempfile.TemporaryDirectory(dir=files, prefix=".back-") as made:
        new, before = Path(made) / "new", Path(made) / "before"
        with tempfile.TemporaryFile() as sent:
            over_ssh(desk, program_there(desk, "pack", record["name"], desk.work), CARRY_SECONDS, into=sent)
            sent.seek(0)
            with tarfile.open(fileobj=sent, mode="r|") as tar:
                tar.extractall(new, filter=without_links_that_lead_out)  # noqa: S202 the filter keeps every file inside the folder
        report: dict[str, Any] = json.loads((new / "report.json").read_text())
        if "back" in report:
            carry(desk, "fetch", f"+refs/builders/back:{desk.back}")
        (new / "report.json").touch()
        if back.exists():
            back.rename(before)
        new.rename(back)
    if "problem" in report:
        raise FailedError(report["problem"])
    return report


def put_in_the_worktree(record: dict[str, Any]) -> None:
    desk = desk_of(record)
    top = Path(desk.top)
    back = found(top, f"{desk.back}^{{tree}}") or ""
    placed = found(top, f"{desk.placed}^{{tree}}")
    if not back or back == placed:
        return
    with listing(top, desk.placed) as here:
        if here.tree not in {back, placed}:
            message = (
                f"both it and someone here changed the files in {top}. Its files are safe here as {desk.back}. Put together "
                f"what you want in {top}, then run git update-ref {desk.placed} {desk.back} there, and this again"
            )
            raise FailedError(message)
        if here.tree == placed:
            here.become(back)
    git(top, "update-ref", desk.placed, desk.back)


def has_changed_since(desk: Desk) -> bool:
    top = Path(desk.top)
    with listing(top, desk.placed) as here:
        return here.tree != found(top, f"{desk.placed}^{{tree}}")


def tell_there(root: Path, record: dict[str, Any], text: str, options: argparse.Namespace) -> Outcome:
    desk, name = desk_of(record), record["name"]
    if record.get("closed_at"):
        message = f"{name} was closed at {record['closed_at']}, and a closed builder is not reopened; start a new one for the work"
        raise RefusedError(message)
    if options.choice == "next":
        message = (
            f"{name} stays on the login it has on {desk.place}; tell it without --use-next, or start a new builder for the work"
        )
        raise RefusedError(message)
    with held(root, name):
        report = bring(record)
        if report["decision"] == "limited" and options.choice != "same":
            message = f"{name} ran out of its login's room on {desk.place}; tell it with --same-account after the limit resets"
            raise RefusedError(message)
        if report["decision"] not in {"running", "unknown"}:
            put_in_the_worktree(record)
            if has_changed_since(desk):
                send(desk)
        words = ["tell", name, "/dev/stdin", "--within", str(options.within), *(["--same-account"] if options.choice else [])]
        with tempfile.TemporaryFile() as given:
            given.write(text.encode())
            given.seek(0)
            try:
                answer = answered(desk, *words, seconds=options.within + ASK_SECONDS, given=given)
            except AwayError as error:
                message = f"{error}, so whether {name} has the message is unknown; run the same tell again"
                raise UnknownError(message) from error
    return Outcome("tell", answer["decision"], name, answer["message"], exit_code=answer["exit_code"])


def commits_only_it_made(desk: Desk) -> int:
    return int(git(Path(desk.top), "rev-list", "--count", f"{desk.back}^", "--not", "HEAD", "--branches", "--remotes"))


def brought_back_for_good(record: dict[str, Any]) -> None:
    name = record["name"]
    try:
        report = bring(record)
        decision = report["decision"]
        if decision not in {"running", "unknown"}:
            put_in_the_worktree(record)
    except UnknownError as error:
        message = f"{name} was not closed, because nothing shows that all its work is back: {error}. {what_is_here(record)}"
        raise UnknownError(message) from error
    except FailedError as error:
        message = f"{name} was not closed, because its work is not all back: {error}. {what_is_here(record)}"
        raise FailedError(message) from error
    if decision == "running":
        message = f"{name} is still running, so it was not closed. Let it finish its brief, and close it once status says it ended"
        raise RefusedError(message)
    if decision == "unknown":
        message = f"{name} was not closed, because nothing shows that it ended: {report['message']}"
        raise UnknownError(message)


def close_there(root: Path, record: dict[str, Any]) -> Outcome:
    desk, name = desk_of(record), record["name"]
    if record.get("closed_at"):
        release(desk)
        return Outcome("close", "closed", name, f"{name} was already closed at {record['closed_at']}")
    brought_back_for_good(record)
    answer = answered(desk, "close", name)
    if answer["decision"] != "closed":
        return Outcome("close", answer["decision"], name, f"on {desk.place}: {answer['message']}")
    shown = brought(record) / "output.log"
    output = shown.read_text() if shown.is_file() else ""
    output_path(root, name).write_text(output)
    commits = commits_only_it_made(desk)
    kept = f"\nIt also made commits no branch here has: {commits}, kept as {desk.back}^." if commits else ""
    written(root, name, record | {"closed_at": datetime.now(UTC).isoformat()})
    forget(desk, desk.placed, *([] if commits else [desk.back]))
    message = (
        f"closed {name}: it had ended on {desk.place}. Its changes are in {desk.top}, its output in {output_path(root, name)}, and "
        f"its transcript, evidence and ignored files in {brought(record)}.{kept}\nIts last lines:\n{last_lines(output)}"
    )
    closed = Outcome("close", "closed", name, message, confirmed_gone=True)
    try:
        release(desk)
    except (UnknownError, FailedError) as error:
        left = (
            f"{message}\nIts folder on {desk.place} was not removed, so no other builder can start there: {error}. Run close again"
        )
        return replace(closed, message=left, exit_code=2)
    return closed


def line_there(record: dict[str, Any]) -> tuple[int, str]:
    desk = desk_of(record)
    need, line = json.loads(over_ssh(desk, program_there(desk, "line", record["name"]), LOOK_SECONDS))
    return need, f"{line}  on {desk.place}"

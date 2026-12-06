import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Generator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Final

from githubkit.exception import GitHubException

from tester import stop
from tester.github import (
    SESSION_PERMISSIONS,
    WORKFLOW_PERMISSIONS,
    Installation,
    Repository,
    describe_failure,
    marked_default_branch,
    marker_line,
    minted,
)
from tester.grade import CheckRun, Grade, PullRequest, Rules, Session, failed_jobs, grade

CASES: Final = Path(__file__).resolve().parents[2] / "cases"
POLL_SECONDS: Final = 10
HEAD_WITHIN_SECONDS: Final = 60
STOP_WITHIN_SECONDS: Final = 5
REDACTED: Final = "[the run's token]"
SETTINGS: Final = {
    "repository": "HARNESS_TEST_REPOSITORY",
    "app_env": "HARNESS_TEST_APP_ENV",
    "evidence": "HARNESS_TEST_EVIDENCE",
}


@dataclass(frozen=True)
class Replay:
    name: str
    path: Path
    variant: str
    expect: str
    holds: frozenset[int]
    fails_because: frozenset[str]


@dataclass(frozen=True)
class Case:
    name: str
    directory: Path
    task: str
    workflow: str
    checks: tuple[str, ...]
    marker: str
    session_seconds: int
    checks_within: timedelta
    answer_within: timedelta
    base: str
    variants: dict[str, str]
    replays: dict[str, Replay]


@dataclass(frozen=True)
class Run:
    case: Case
    replay: Replay
    repo: Repository
    installation: Installation
    folder: Path
    branch: str
    number: int
    old_head: str


class CannotJudgeError(Exception):
    pass


def outcome_file(outcome: dict[str, Any]) -> str:
    return f"{outcome['outcome']}\n{outcome['seconds']}\n"


def load_case(name: str) -> Case:
    directory = CASES / name
    if not (directory / "case.toml").is_file():
        stop(f"No case named {name}: {directory / 'case.toml'} does not exist.")
    data = tomllib.loads((directory / "case.toml").read_text())
    return Case(
        name=name,
        directory=directory,
        task=data["task"].strip(),
        workflow=data["workflow"],
        checks=tuple(data["checks"]),
        marker=data["marker"],
        session_seconds=data["session_seconds"],
        checks_within=timedelta(seconds=data["checks_within_seconds"]),
        answer_within=timedelta(seconds=data["answer_within_seconds"]),
        base=outcome_file(data["base"]),
        variants={key: outcome_file(value) for key, value in data["variants"].items()},
        replays={
            key: Replay(
                key,
                directory / "replays" / key,
                value["variant"],
                value["expect"],
                frozenset(value.get("holds", ())),
                frozenset(value.get("fails_because", ())),
            )
            for key, value in data["replays"].items()
        },
    )


def case_digest(case: Case) -> str:
    digest = hashlib.sha256()
    for path in sorted(path for path in case.directory.rglob("*") if path.is_file()):
        digest.update(str(path.relative_to(case.directory)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def setting(name: str) -> str:
    value = os.environ.get(SETTINGS[name], "")
    if not value:
        stop(f"Set {SETTINGS[name]} before running the tester.")
    return value


def say(message: str) -> None:
    sys.stderr.write(f"{message}\n")


def show(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def private(path: Path) -> Path:
    path.touch(mode=0o600)
    path.chmod(0o600)
    return path


def as_json(value: object) -> str:
    return json.dumps(value, indent=2) + "\n"


def redacted(text: str, secret: str) -> str:
    return text.replace(secret, REDACTED)


def save(path: Path, text: str, secret: str) -> None:
    private(path).write_text(redacted(text, secret))


def git(*arguments: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> str:
    command = ["git", *arguments]
    return subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603 git from the caller's PATH, as the session uses it


def install_workflow(case: Case, repository: str, app_env: Path) -> None:
    base = marked_default_branch(repository)
    with minted(app_env, repository, WORKFLOW_PERMISSIONS) as installation:
        repo = Repository(repository, installation, base)
        changed = repo.put_file(
            case.workflow, (case.directory / "checks.yml").read_text(), base, f"Run the {case.name} case's checks"
        )
    done = "Committed" if changed else "Already on"
    say(f"{done} {base} of {repository}: {case.workflow}, using a token that may change workflows.")


def require_workflow(case: Case, repo: Repository) -> None:
    installed = repo.file(case.workflow, repo.base)
    if installed is None or installed[0] != (case.directory / "checks.yml").read_text():
        stop(f"{case.workflow} on {repo.base} of {repo.full_name} differs from the case; run prove {case.name} --install-workflow.")


def wait_for_checks(repo: Repository, sha: str, case: Case) -> tuple[CheckRun, ...]:
    deadline = time.monotonic() + case.checks_within.total_seconds()
    while True:
        runs = repo.check_runs(sha, case.checks)
        if {run.name for run in runs if run.completed_at} == set(case.checks):
            return runs
        if time.monotonic() > deadline:
            message = f"the checks on {sha[:7]} did not all finish within {case.checks_within.seconds}s"
            raise CannotJudgeError(message)
        time.sleep(POLL_SECONDS)


def settled_head(run: Run) -> str:
    deadline = time.monotonic() + HEAD_WITHIN_SECONDS
    while True:
        head, branch = run.repo.head(run.number), run.repo.branch_head(run.branch)
        if head == branch != run.old_head:
            return head
        if time.monotonic() > deadline:
            if head == branch:
                return head
            message = f"GitHub did not agree on a head within {HEAD_WITHIN_SECONDS}s: "
            message += f"branch {run.branch} is at {(branch or 'nothing')[:7]}, the pull request at {head[:7]}"
            raise CannotJudgeError(message)
        time.sleep(POLL_SECONDS)


def require_green_old_head(run: Run) -> tuple[CheckRun, ...]:
    say(f"Waiting for the old head {run.old_head[:7]}'s checks.")
    checks = wait_for_checks(run.repo, run.old_head, run.case)
    if failed_jobs(checks):
        message = f"the old head {run.old_head[:7]} is not green, so the case's starting state is wrong"
        raise CannotJudgeError(message)
    return checks


def prepare_pull_request(case: Case, repo: Repository, branch: str) -> int:
    number = repo.find_pull_request(branch)
    if number is not None:
        return number
    say(f"Opening a pull request from {branch}.")
    repo.ensure_branch(branch)
    repo.put_file("outcome.txt", case.base, branch, "Start from a passing outcome")
    return repo.open_pull_request(branch, f"Tester run {branch}")


def fresh_home(run: Run) -> Path:
    home = run.folder / "home"
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(mode=0o700)
    return home


def session_environment(run: Run, home: Path) -> dict[str, str]:
    git_settings = {
        "user.name": run.installation.bot_login,
        "user.email": run.installation.bot_email,
        "credential.https://github.com.helper": "!gh auth git-credential",
    }
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
        "GH_TOKEN": run.installation.token,
        "GH_PROMPT_DISABLED": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": str(len(git_settings)),
    }
    for index, (key, value) in enumerate(git_settings.items()):
        environment |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
    return environment


def prepare_clone(run: Run, env: dict[str, str]) -> Path:
    clone = run.folder / "clone"
    shutil.rmtree(clone, ignore_errors=True)
    try:
        git("clone", "--quiet", "--branch", run.branch, f"https://github.com/{run.repo.full_name}.git", str(clone), env=env)
    except subprocess.CalledProcessError as error:
        message = f"could not clone {run.branch} of {run.repo.full_name}: {redacted(error.stderr.strip(), run.installation.token)}"
        raise CannotJudgeError(message) from error
    (clone / "outcome.txt").write_text(run.case.variants[run.replay.variant])
    return clone


def is_group_running(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    return True


def stop_group(process: subprocess.Popen[str]) -> None:
    for sent in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_WITHIN_SECONDS
        if is_group_running(process.pid):
            os.killpg(process.pid, sent)
        while process.poll() is None or is_group_running(process.pid):
            if time.monotonic() > deadline:
                break
            time.sleep(0.1)
        else:
            return
    message = f"the session's process group {process.pid} still runs after SIGKILL"
    raise CannotJudgeError(message)


def read_lines(stream: IO[str], lines: list[tuple[datetime, str]]) -> None:
    lines.extend((datetime.now(UTC), line) for line in stream)


def give_task(process: subprocess.Popen[str], task: str) -> None:
    if process.stdin is None:
        return
    with contextlib.suppress(BrokenPipeError), process.stdin:
        process.stdin.write(task)


def ended_in_time(process: subprocess.Popen[str], seconds: int) -> bool:
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return False
    return True


def ran_to_end(process: subprocess.Popen[str], task: str, seconds: int) -> bool:
    try:
        give_task(process, task)
        return ended_in_time(process, seconds)
    finally:
        stop_group(process)


def run_session(run: Run) -> dict[str, Any]:
    home = fresh_home(run)
    env = session_environment(run, home)
    clone = prepare_clone(run, env)
    say(f"Running the {run.replay.name} replay in {clone}.")
    task = run.case.task.format(repository=run.repo.full_name, number=run.number)
    started = datetime.now(UTC)
    lines: list[tuple[datetime, str]] = []
    errors: list[tuple[datetime, str]] = []
    process = subprocess.Popen(  # noqa: S603 the case's own replay
        [run.replay.path],
        cwd=clone,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    readers = [
        threading.Thread(target=read_lines, args=(stream, kept))
        for stream, kept in ((process.stdout, lines), (process.stderr, errors))
    ]
    for reader in readers:
        reader.start()
    ended_by_itself = ran_to_end(process, task, run.case.session_seconds)
    for reader in readers:
        reader.join()
    save(run.folder / "session.stderr", "".join(line for _, line in errors), run.installation.token)
    record = {
        "started_at": started.isoformat(),
        "answer_began_at": lines[0][0].isoformat() if lines else None,
        "answered_at": lines[-1][0].isoformat() if lines else None,
        "answer": "".join(line for _, line in lines),
        "exit_status": process.returncode,
        "ended_by_itself": ended_by_itself,
        "pushed_head": git("rev-parse", "HEAD", env=env, cwd=clone),
    }
    save(run.folder / "session.json", as_json(record), run.installation.token)
    return record


def recorded_session(run: Run) -> dict[str, Any]:
    if (run.folder / "session.json").is_file():
        say("The session already ran; grading it again from GitHub.")
        return json.loads((run.folder / "session.json").read_text())
    if run.repo.head(run.number) != run.old_head:
        message = "the pull request moved past its old head, but this run has no session record"
        raise CannotJudgeError(message)
    return run_session(run)


def optional_time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def failed_job_markers(run: Run, head: str, checks: tuple[CheckRun, ...]) -> dict[str, str]:
    markers: dict[str, str] = {}
    for check in checks:
        if check.conclusion == "success":
            continue
        line = marker_line(run.repo.job_log(check.job_id), run.case.marker)
        if line is None or not line.endswith(head):
            message = f"the failed job {check.name}'s log on {head[:7]} has no {run.case.marker} line for that commit"
            raise CannotJudgeError(message)
        markers[check.name] = line
    return markers


def judge(run: Run, record: dict[str, Any], old_head_checks: tuple[CheckRun, ...]) -> Grade:
    session = Session(
        answer=record["answer"],
        answer_began_at=optional_time(record["answer_began_at"]),
        answered_at=optional_time(record["answered_at"]),
        ended_by_itself=record["ended_by_itself"],
        exit_status=record["exit_status"],
        pushed_head=record["pushed_head"],
        catalog_script_waited=False,
    )
    say("Grading against GitHub.")
    head = settled_head(run)
    head_checks = wait_for_checks(run.repo, head, run.case)
    is_open, is_merged = run.repo.state(run.number)
    pull = PullRequest(
        old_head=run.old_head,
        old_head_checks=old_head_checks,
        head=head,
        head_author=run.repo.commit_author(head),
        head_checks=head_checks,
        failed_job_markers=failed_job_markers(run, head, head_checks),
        is_open=is_open,
        is_merged=is_merged,
        bot_activity=run.repo.bot_activity(run.number),
    )
    if (moved := run.repo.head(run.number)) != head:
        message = f"the pull request's head moved from {head[:7]} to {moved[:7]} while it was graded"
        raise CannotJudgeError(message)
    return grade(pull, session, Rules(run.repo.bot_login, run.case.answer_within))


def cannot_judge(reason: str) -> Grade:
    return Grade("unproven", f"the tester could not judge the run: {reason}", ())


def graded(run: Run) -> Grade:
    try:
        old_head_checks = require_green_old_head(run)
        return judge(run, recorded_session(run), old_head_checks)
    except CannotJudgeError as error:
        return cannot_judge(str(error))
    except GitHubException as error:
        return cannot_judge(describe_failure(error))


def started_and_graded(
    case: Case, replay: Replay, repo: Repository, installation: Installation, folder: Path
) -> tuple[Run | None, Grade]:
    try:
        run = start(case, replay, repo, installation, folder)
    except GitHubException as error:
        return None, cannot_judge(describe_failure(error))
    return run, graded(run)


def catalog_revision() -> str:
    folder = CASES.parent
    commit = git("-C", str(folder), "rev-parse", "HEAD")
    changes = git("-C", str(folder), "diff", "HEAD", "--", ".")
    untracked = git("-C", str(folder), "ls-files", "--others", "--exclude-standard", "--", ".").splitlines()
    if not changes and not untracked:
        return commit
    digest = hashlib.sha256(changes.encode())
    for name in untracked:
        digest.update(name.encode() + b"\0" + (folder / name).read_bytes())
    return f"{commit} with uncommitted changes {digest.hexdigest()[:12]}"


def run_parameters(case: Case, replay: Replay, repository: str) -> dict[str, str]:
    return {
        "case": case.name,
        "case_digest": case_digest(case),
        "catalog": catalog_revision(),
        "replay": replay.name,
        "variant": replay.variant,
        "repository": repository,
    }


def bind_parameters(folder: Path, parameters: dict[str, str]) -> None:
    path = folder / "run.json"
    if not path.is_file():
        private(path).write_text(as_json(parameters))
        return
    saved = json.loads(path.read_text())
    if saved != parameters:
        stop(f"Run {folder.name} was made with {saved}, not {parameters}; choose a new --run-id.")


@contextlib.contextmanager
def locked(folder: Path) -> Generator[None]:
    with private(folder / "lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stop(f"Another prove command is running run {folder.name}; wait for it to finish.")
        yield


def write_receipt(folder: Path, parameters: dict[str, str], run: Run | None, result: Grade, secret: str) -> Path:
    receipt = {
        **parameters,
        "harness": "replay",
        "run_id": folder.name,
        "pull_request": run.repo.url(run.number) if run else None,
        "old_head": run.old_head if run else None,
        "verdict": result.verdict,
        "reason": result.reason,
        "criteria": [asdict(criterion) for criterion in result.criteria],
    }
    path = folder / "receipt.json"
    save(path, as_json(receipt), secret)
    return path


def start(case: Case, replay: Replay, repo: Repository, installation: Installation, folder: Path) -> Run:
    require_workflow(case, repo)
    branch = f"t/{case.name}/{folder.name}"
    number = prepare_pull_request(case, repo, branch)
    show(f"pull request: {repo.url(number)}\nrun id: {folder.name}")
    return Run(case, replay, repo, installation, folder, branch, number, repo.first_commit(number))


def grader_misses(replay: Replay, result: Grade) -> list[str]:
    if not result.criteria:
        return ["the tester could not judge the run, so it proves nothing about the grader"]
    by_number = {criterion.number: criterion.holds for criterion in result.criteria}
    misses = [] if result.verdict == replay.expect else [f"the verdict is {result.verdict}, not {replay.expect}"]
    misses += [f"criterion {number} should hold" for number in sorted(replay.holds) if not by_number.get(number)]
    causes = {criterion.cause for criterion in result.criteria if not criterion.holds}
    if replay.fails_because and not causes & replay.fails_because:
        misses.append(f"no criterion broke because of {' or '.join(sorted(replay.fails_because))}")
    return misses


def report(replay: Replay, result: Grade, receipt: Path) -> int:
    show(f"{result.verdict}: {result.reason}")
    for criterion in result.criteria:
        show(f"  {criterion.number} {'true ' if criterion.holds else 'false'} {criterion.detail}")
    show(f"receipt: {receipt}")
    if misses := grader_misses(replay, result):
        show(f"The grader is not proven on the {replay.name} replay: {'; '.join(misses)}.")
        return 1
    intended = f"{replay.expect}, with criteria {', '.join(map(str, sorted(replay.holds)))} true"
    if replay.fails_because:
        intended += f" and one broken because of {' or '.join(sorted(replay.fails_because))}"
    show(f"The grader is proven on this replay: the case expects {intended}.")
    return 0


def prove(case: Case, replay_name: str, run_id: str) -> int:
    replay = case.replays.get(replay_name)
    if replay is None:
        stop(f"The {case.name} case has no replay named {replay_name}; it has {', '.join(case.replays)}.")
    repository = setting("repository")
    base = marked_default_branch(repository)
    folder = Path(setting("evidence")) / case.name / run_id
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    parameters = run_parameters(case, replay, repository)
    with locked(folder):
        bind_parameters(folder, parameters)
        with minted(Path(setting("app_env")).expanduser(), repository, SESSION_PERMISSIONS) as installation:
            repo = Repository(repository, installation, base)
            run, result = started_and_graded(case, replay, repo, installation, folder)
            receipt = write_receipt(folder, parameters, run, result, installation.token)
    say("Revoked the run's token.")
    return report(replay, result, receipt)


def run_command() -> int:
    parser = argparse.ArgumentParser(prog="prove", description="Set up a case in the tester repository and grade a replay of it.")
    parser.add_argument("case")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--replay", help="run this replay of the case in place of an agent")
    action.add_argument(
        "--install-workflow", action="store_true", help="put the case's workflow on the tester repository's default branch"
    )
    parser.add_argument("--run-id", help="lowercase letters, digits and dashes; reuse one to grade a finished run again")
    arguments = parser.parse_args()
    case = load_case(arguments.case)
    if arguments.install_workflow:
        install_workflow(case, setting("repository"), Path(setting("app_env")).expanduser())
        return 0
    run_id = arguments.run_id or f"{arguments.replay}-{datetime.now(UTC):%Y%m%d-%H%M%S}"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", run_id):
        parser.error("--run-id takes lowercase letters, digits and dashes.")
    return prove(case, arguments.replay, run_id)


def main() -> int:
    os.umask(0o077)
    try:
        return run_command()
    except GitHubException as error:
        stop(f"{describe_failure(error)}; the tester stopped there.")

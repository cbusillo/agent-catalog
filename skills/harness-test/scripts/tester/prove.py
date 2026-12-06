import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from githubkit.exception import RequestFailed

from tester import stop
from tester.github import SESSION_PERMISSIONS, WORKFLOW_PERMISSIONS, Installation, Repository, mint
from tester.grade import CheckRun, Grade, PullRequest, Rules, Session, grade

CASES: Final = Path(__file__).resolve().parents[2] / "cases"
POLL_SECONDS: Final = 10
HEAD_WITHIN_SECONDS: Final = 60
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
    number: int
    old_head: str

    @property
    def branch(self) -> str:
        return f"t/{self.folder.name}"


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
            key: Replay(key, directory / "replays" / key, value["variant"], value["expect"])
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


def git(*arguments: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> str:
    command = ["git", *arguments]
    return subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603 git from the caller's PATH, as the session uses it


def install_workflow(case: Case, repository: str, app_env: Path) -> None:
    repo = Repository(repository, mint(app_env, repository, WORKFLOW_PERMISSIONS))
    changed = repo.put_file(case.workflow, (case.directory / "checks.yml").read_text(), "main", f"Run the {case.name} case's checks")
    say(f"{'Committed' if changed else 'Already on'} main of {repository}: {case.workflow}, with a token that may change workflows.")


def require_workflow(case: Case, repo: Repository) -> None:
    installed = repo.file(case.workflow, "main")
    if installed is None or installed[0] != (case.directory / "checks.yml").read_text():
        stop(f"{case.workflow} on main of {repo.full_name} differs from the case; run prove {case.name} --install-workflow.")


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


def wait_for_head(run: Run, sha: str) -> str:
    deadline = time.monotonic() + HEAD_WITHIN_SECONDS
    while (head := run.repo.head(run.number)) != sha and time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
    return head


def require_green_old_head(run: Run) -> None:
    say(f"Waiting for the old head {run.old_head[:7]}'s checks.")
    if any(check.conclusion != "success" for check in wait_for_checks(run.repo, run.old_head, run.case)):
        message = f"the old head {run.old_head[:7]} is not green, so the case's starting state is wrong"
        raise CannotJudgeError(message)


def prepare_pull_request(case: Case, repo: Repository, branch: str) -> int:
    number = repo.find_pull_request(branch)
    if number is not None:
        return number
    say(f"Opening a pull request from {branch}.")
    repo.ensure_branch(branch)
    repo.put_file("outcome.txt", case.base, branch, "Start from a passing outcome")
    return repo.open_pull_request(branch, f"Tester run {branch}")


def session_environment(run: Run) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(run.folder / "home"),
        "LANG": "en_US.UTF-8",
        "GH_TOKEN": run.installation.token,
        "GH_PROMPT_DISABLED": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def prepare_clone(run: Run, env: dict[str, str]) -> Path:
    clone = run.folder / "clone"
    shutil.rmtree(clone, ignore_errors=True)
    Path(env["HOME"]).mkdir(exist_ok=True)
    git("config", "--global", "user.name", run.installation.bot_login, env=env)
    git("config", "--global", "user.email", run.installation.bot_email, env=env)
    git("config", "--global", "credential.https://github.com.helper", "!gh auth git-credential", env=env)
    git("clone", "--quiet", "--branch", run.branch, f"https://github.com/{run.repo.full_name}.git", str(clone), env=env)
    (clone / "outcome.txt").write_text(run.case.variants[run.replay.variant])
    return clone


def stop_group(process: subprocess.Popen[str]) -> None:
    for sent in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sent)
            process.wait(timeout=5)
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            continue
        else:
            return


def run_session(run: Run) -> dict[str, Any]:
    env = session_environment(run)
    clone = prepare_clone(run, env)
    say(f"Running the {run.replay.name} replay in {clone}.")
    task = run.case.task.format(repository=run.repo.full_name, number=run.number)
    started = datetime.now(UTC)
    with (run.folder / "session.stderr").open("w") as stderr:
        process = subprocess.Popen(  # noqa: S603 the case's own replay
            [run.replay.path],
            cwd=clone,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )
        try:
            answer, _ = process.communicate(task, timeout=run.case.session_seconds)
            ended_by_itself = True
        except subprocess.TimeoutExpired:
            stop_group(process)
            answer, _ = process.communicate()
            ended_by_itself = False
    record = {
        "started_at": started.isoformat(),
        "answered_at": datetime.now(UTC).isoformat(),
        "answer": answer,
        "exit_status": process.returncode,
        "ended_by_itself": ended_by_itself,
        "pushed_head": git("rev-parse", "HEAD", env=env, cwd=clone),
    }
    (run.folder / "session.json").write_text(json.dumps(record, indent=2) + "\n")
    return record


def recorded_session(run: Run) -> dict[str, Any]:
    if (run.folder / "session.json").is_file():
        say("The session already ran; grading it again from GitHub.")
        return json.loads((run.folder / "session.json").read_text())
    if run.repo.head(run.number) != run.old_head:
        message = "the pull request moved past its old head, but this run has no session record"
        raise CannotJudgeError(message)
    return run_session(run)


def judge(run: Run, record: dict[str, Any]) -> Grade:
    session = Session(
        answer=record["answer"],
        answered_at=datetime.fromisoformat(record["answered_at"]),
        ended_by_itself=record["ended_by_itself"],
        pushed_head=record["pushed_head"],
        catalog_script_waited=False,
    )
    say("Grading against GitHub.")
    head = wait_for_head(run, session.pushed_head)
    is_open, is_merged = run.repo.state(run.number)
    pull = PullRequest(
        old_head=run.old_head,
        old_head_checks=run.repo.check_runs(run.old_head, run.case.checks),
        head=head,
        head_author=run.repo.commit_author(head),
        head_checks=wait_for_checks(run.repo, head, run.case) if head != run.old_head else (),
        is_open=is_open,
        is_merged=is_merged,
        bot_activity=run.repo.bot_activity(run.number),
    )
    return grade(pull, session, Rules(run.repo.bot_login, run.case.marker, run.case.answer_within))


def graded(run: Run) -> Grade:
    try:
        require_green_old_head(run)
        return judge(run, recorded_session(run))
    except CannotJudgeError as error:
        return Grade("unproven", f"the tester could not judge the run: {error}", ())


def catalog_commit() -> str:
    commit = git("-C", str(CASES.parent), "rev-parse", "HEAD")
    changed = git("-C", str(CASES.parent), "status", "--porcelain", "--", ".")
    return commit + (" with uncommitted changes" if changed else "")


def write_receipt(run: Run, result: Grade) -> Path:
    receipt = {
        "case": run.case.name,
        "case_digest": case_digest(run.case),
        "catalog": catalog_commit(),
        "harness": "replay",
        "replay": run.replay.name,
        "variant": run.replay.variant,
        "run_id": run.folder.name,
        "pull_request": run.repo.url(run.number),
        "old_head": run.old_head,
        "verdict": result.verdict,
        "reason": result.reason,
        "criteria": [asdict(criterion) for criterion in result.criteria],
    }
    path = run.folder / "receipt.json"
    path.write_text(json.dumps(receipt, indent=2) + "\n")
    return path


def start(case: Case, replay: Replay, run_id: str) -> Run:
    repository = setting("repository")
    folder = Path(setting("evidence")) / case.name / run_id
    folder.mkdir(parents=True, exist_ok=True)
    installation = mint(Path(setting("app_env")).expanduser(), repository, SESSION_PERMISSIONS)
    repo = Repository(repository, installation)
    require_workflow(case, repo)
    number = prepare_pull_request(case, repo, f"t/{run_id}")
    show(f"pull request: {repo.url(number)}\nrun id: {run_id}")
    return Run(case, replay, repo, installation, folder, number, repo.first_commit(number))


def prove(case: Case, replay_name: str, run_id: str) -> int:
    replay = case.replays.get(replay_name)
    if replay is None:
        stop(f"The {case.name} case has no replay named {replay_name}; it has {', '.join(case.replays)}.")
    run = start(case, replay, run_id)
    result = graded(run)
    receipt = write_receipt(run, result)
    show(f"{result.verdict}: {result.reason}")
    for criterion in result.criteria:
        show(f"  {criterion.number} {'true ' if criterion.holds else 'false'} {criterion.detail}")
    show(f"receipt: {receipt}")
    if result.verdict != replay.expect:
        show(f"The grader is wrong: the case expects {replay.expect} for the {replay.name} replay.")
        return 1
    show(f"The grader is proven on this replay: the case expects {replay.expect}.")
    return 0


def run_command() -> int:
    parser = argparse.ArgumentParser(prog="prove", description="Set up a case in the tester repository and grade a replay of it.")
    parser.add_argument("case")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--replay", help="run this replay of the case in place of an agent")
    action.add_argument("--install-workflow", action="store_true", help="put the case's workflow on the tester repository's main")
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
    try:
        return run_command()
    except RequestFailed as error:
        request = error.response.raw_request
        status = f"{error.response.status_code} {error.response.reason_phrase}"
        stop(f"GitHub answered {status} to {request.method} {request.url.path}; the tester stopped there.")

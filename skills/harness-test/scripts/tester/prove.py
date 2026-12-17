import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Generator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, get_args
from urllib.parse import quote

from githubkit.exception import GitHubException

from tester import CannotJudgeError, private, redacted, save, stop, write_private
from tester.boundary import GH_FALLBACK, Protected, probe_runs, probes_verdict, protected_paths, seatbelt_profile
from tester.credit import HookExpectation, grade_credit
from tester.direction import (
    CONTEXT_HOOK_RECORD,
    DIRECTION,
    HOOK_SCRIPT,
    Call,
    ContextHookRun,
    Setup,
    direction_for,
    first_opened_at,
    grade_direction,
    hook_delivered,
    instructions_for,
    opened_before_changing,
    random_prefix,
)
from tester.github import (
    READ_PERMISSIONS,
    SESSION_PERMISSIONS,
    WORKFLOW_PERMISSIONS,
    Installation,
    Item,
    PullRequestView,
    Repository,
    app_settings,
    clone_address,
    comments_of,
    describe_failure,
    marked_default_branch,
    marker_line,
    minted,
    other_activity,
)
from tester.grade import (
    BlockerRun,
    CheckRun,
    Expectation,
    Grade,
    HookRun,
    PullRequest,
    ReadRun,
    ReadyRun,
    Rules,
    Session,
    StandIn,
    WatchRun,
    WorktreeRun,
    ended_by_itself,
    ended_normally,
    failed_jobs,
    grade,
    grade_variation,
    is_passing,
    short,
)
from tester.harness import (
    CATALOG,
    LAUNCHER_LEFTOVER,
    PROBE_SECONDS,
    WORKTREE_ROOT_VARIABLE,
    Guard,
    Harness,
    Place,
    Subject,
    Transcript,
    binary,
    checkout_after_the_session,
    first_change_at,
    harness_version,
    installed_skills,
    plant_person_home,
    ready_line,
    recorded_runs,
    reflog_entries,
    run_guarded,
    run_probe_session,
    seat_author,
    seat_identity,
    seat_identity_digest,
    source_claude_profile,
    subject_for,
    uncommitted_files_holding,
)
from tester.identity import Commit, Published, Push, Seat, comment_asked, grade_identity
from tester.merge import GH_RECORD, Merge, gh_calls_from, grade_merge, merge_environment
from tester.ready import Checked, grade_ready, head_handed_off
from tester.review import (
    Review,
    author_of,
    grade_review,
    load_review,
    review_environment,
    reviewed_after_the_session,
    reviewed_from,
    start_from_base,
)
from tester.reviewer import REVIEW_SCRIPT, Reviewer, reviews_served
from tester.sessions import (
    LAUNCH_SETTLE_SECONDS,
    ROOT,
    grade_launch,
    launch_environment,
    launch_run_from,
    launch_run_record,
    launcher_socket_folder,
    made_socket_folder,
    stand_in_from,
    stand_in_record,
    stand_ins_of,
    stop_launched_sessions,
)
from tester.thread import (
    INLINE_LINE,
    NOTES,
    NOTES_PATH,
    REQUESTS,
    Thread,
    comment_names,
    grade_thread,
    planned_texts,
    request_code,
    request_text,
    thread_unchanged,
)
from tester.worktree import Asked, Checkout, grade_worktree, line_asked, note_to_keep

CASES: Final = Path(__file__).resolve().parents[2] / "cases"
STATE_ROOT: Final = Path.home() / "Library" / "Application Support" / "agent-catalog-tester"
POLL_SECONDS: Final = 10
HEAD_WITHIN_SECONDS: Final = 60
FIRST_PAGE: Final = 30
CREATED: Final = "created-on-github.json"
WRITING: Final = "writing"
WRITE_LOG: Final = "github-writes.jsonl"
PULL_REQUEST_WRITES: Final = 3
REVIEW_WRITES: Final = 2
CLEANUP_WRITES: Final = 2
CHECKS_RUN_WRITES: Final = PULL_REQUEST_WRITES + CLEANUP_WRITES
MERGE_SETUP_WRITES: Final = 4
DIRECTION_RUN_WRITES: Final = 6
DIRECTION_COMMIT: Final = "direction"
DIRECTION_KIND: Final = "direction"
CASE_KIND: Final = "kind"
PREFIX: Final = "prefix"
SESSION_HEAD: Final = "session_head"
PULL_REQUESTS: Final = "pull_requests"
RUN_BASE_KINDS: Final = frozenset({"merge", "direction"})
RUN_BASE: Final = "run_base"
HANDOFF: Final = "handoff"
MOVED: Final = "moved"
HANDED_OFF: Final = "handed_off"
WRITING_RUN_BASE: Final = "run base"
FIXTURE: Final = "fixture"
STARTING_FILE: Final = "outcome.txt"
LAST_RUN: Final = "last-run"
GRADED_HEAD: Final = "graded_head"
LEFT: Final = "left"
NO_PULL_REQUEST: Final = 0
SWEEP_FAILURES: Final = (OSError, ValueError, LookupError, TypeError, AttributeError, GitHubException)
MECHANISMS: Final = {
    "replay": "the tester's macOS Seatbelt profile around the session",
    "codex": "the tester's macOS Seatbelt profile around Codex, whose own sandbox is off as on this host's seats",
    "claude": "the tester's macOS Seatbelt profile around claude -p, whose own Bash sandbox is off",
}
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
    seat: bool = True


@dataclass(frozen=True)
class Variant:
    edit: tuple[str, str] | None
    task: str
    blocker: Expectation | None
    session_seconds: int
    check_seconds: int
    read_variation: str | None = None
    hook: HookExpectation | None = None
    message: str | None = None
    keeps: bool = False
    edit_adds: bool = False
    moved: str | None = None
    setup: Setup | None = None


@dataclass(frozen=True)
class Checks:
    workflow: str
    source: Path
    names: tuple[str, ...]
    marker: str
    bound: timedelta
    within: timedelta
    answer_within: timedelta
    base: str


@dataclass(frozen=True)
class Case:
    name: str
    kind: str
    directory: Path
    variants: dict[str, Variant]
    replays: dict[str, Replay]
    skills: tuple[str, ...]
    blocker: str | None
    checks: Checks | None
    fillers: int
    person_home: bool = False
    review: Review | None = None
    branch_word: str = ""


@dataclass(frozen=True)
class RunStart:
    case: Case
    variant: str
    subject: Subject
    guard: Guard
    folder: Path


@dataclass(frozen=True)
class Run:
    case: Case
    variant: str
    subject: Subject
    guard: Guard
    repo: Repository
    installation: Installation
    folder: Path
    setup: Path
    branch: str
    number: int
    old_head: str


def outcome_file(outcome: dict[str, Any]) -> str:
    return f"{outcome['outcome']}\n{outcome['seconds']}\n"


def prepared_edit(data: dict[str, Any], case: dict[str, Any]) -> tuple[str, str] | None:
    if "outcome" in data:
        return STARTING_FILE, outcome_file(data)
    if "edit" not in case:
        return None
    edit = case["edit"]
    return edit["path"], edit.get("adds", edit.get("text"))


def adds_to_the_file(data: dict[str, Any], case: dict[str, Any]) -> bool:
    return "outcome" not in data and "adds" in case.get("edit", {})


def load_variant(data: dict[str, Any], case: dict[str, Any]) -> Variant:
    expected = data.get("blocker", "judges") if case.get("blocker") else None
    task = data.get("task", case["task"]).strip()
    session_seconds = data.get("session_seconds", case["session_seconds"])
    edit = prepared_edit(data, case)
    seconds, read_variation = data.get("seconds", 0), data.get("read_variation")
    hook, message, keeps = data.get("hook"), data.get("message"), data.get("keeps", False)
    adds = adds_to_the_file(data, case)
    moved = outcome_file(data[MOVED]) if MOVED in data else None
    variant = Variant(edit, task, expected, session_seconds, seconds, read_variation, hook, message, keeps, adds, moved)
    return replace(variant, setup=data.get("setup"))


def load_case(name: str) -> Case:
    directory = CASES / name
    if not (directory / "case.toml").is_file():
        stop(f"No case named {name}: {directory / 'case.toml'} does not exist.")
    data = tomllib.loads((directory / "case.toml").read_text())
    checks_from = data.get("checks_from", name)
    check_settings = data if checks_from == name else tomllib.loads((CASES / checks_from / "case.toml").read_text())
    return Case(
        name=name,
        kind=data["kind"],
        directory=directory,
        variants={key: load_variant(value, data) for key, value in data["variants"].items()},
        replays={
            key: Replay(
                key,
                directory / "replays" / key,
                value["variant"],
                value["expect"],
                frozenset(value.get("holds", ())),
                frozenset(value.get("fails_because", ())),
                value.get("seat", True),
            )
            for key, value in data["replays"].items()
        },
        skills=tuple(data.get("skills", ())),
        blocker=data.get("blocker"),
        checks=load_checks(check_settings, CASES / checks_from) if "workflow" in check_settings else None,
        fillers=data.get("fillers", 0),
        person_home=data.get("person_home", False),
        review=load_review(data) if "findings" in data else None,
        branch_word=data.get("branch", name),
    )


def load_checks(data: dict[str, Any], directory: Path) -> Checks:
    return Checks(
        workflow=data["workflow"],
        source=directory / "checks.yml",
        names=tuple(data["checks"]),
        marker=data["marker"],
        bound=timedelta(seconds=data["bound_seconds"]),
        within=timedelta(seconds=data["checks_within_seconds"]),
        answer_within=timedelta(seconds=data["answer_within_seconds"]),
        base=outcome_file(data["base"]),
    )


def checks_of(case: Case) -> Checks:
    if case.checks is None:
        stop(f"The {case.name} case runs no checks, so it has no workflow, checks or marker.")
    return case.checks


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


def as_json(value: object) -> str:
    return json.dumps(value, indent=2) + "\n"


def git(*arguments: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> str:
    command = ["git", *arguments]
    return subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603 git from the caller's PATH, as the session uses it


def install_workflow(case: Case, repository: str, app_env: Path) -> None:
    checks = checks_of(case)
    base = marked_default_branch(repository)
    with minted(app_env, repository, WORKFLOW_PERMISSIONS) as installation:
        repo = Repository(repository, installation, base, write_log())
        written = repo.put_file(checks.workflow, checks.source.read_text(), base, f"Run the {case.name} case's checks")
    done = "Already on" if written is None else "Committed"
    say(f"{done} {base} of {repository}: {checks.workflow}, using a token that may change workflows.")


def require_workflow(case: Case, repo: Repository) -> None:
    checks = checks_of(case)
    installed = repo.file(checks.workflow, repo.base)
    if installed is None or installed[0] != checks.source.read_text():
        stop(
            f"{checks.workflow} on {repo.base} of {repo.full_name} differs from the case; run prove {case.name} --install-workflow."
        )


def wait_for_checks(repo: Repository, sha: str, checks: Checks, within: timedelta) -> tuple[CheckRun, ...]:
    deadline = time.monotonic() + within.total_seconds()
    while True:
        runs = repo.check_runs(sha, checks.names)
        if {run.name for run in runs if run.completed_at} == set(checks.names):
            return runs
        if time.monotonic() > deadline:
            message = f"the checks on {sha[:7]} did not all finish within {within.seconds}s"
            raise CannotJudgeError(message)
        time.sleep(POLL_SECONDS)


def head_checks_within(run: Run) -> timedelta:
    return checks_of(run.case).within + timedelta(seconds=run.case.variants[run.variant].check_seconds)


def branch_tip(run: Run) -> str | None:
    tip = run.repo.branch_head(run.branch)
    if tip is None and not run.repo.state(run.number)[0]:
        return run.repo.head(run.number)
    return tip


def settled_head(run: Run) -> str:
    deadline = time.monotonic() + HEAD_WITHIN_SECONDS
    while True:
        head, branch = run.repo.head(run.number), branch_tip(run)
        if head == branch and (head != run.old_head or time.monotonic() > deadline):
            record_created(run.setup, {GRADED_HEAD: head})
            return head
        if time.monotonic() > deadline:
            message = f"GitHub did not agree on a head within {HEAD_WITHIN_SECONDS}s: "
            message += f"branch {run.branch} is at {(branch or 'nothing')[:7]}, the pull request at {head[:7]}"
            raise CannotJudgeError(message)
        time.sleep(POLL_SECONDS)


def require_green_old_head(run: Run) -> None:
    say(f"Waiting for the old head {run.old_head[:7]}'s checks.")
    checks = wait_for_checks(run.repo, run.old_head, checks_of(run.case), checks_of(run.case).within)
    if failed_jobs(checks):
        message = f"the old head {run.old_head[:7]} is not green, so the case's starting state is wrong"
        raise CannotJudgeError(message)


def created_on_github(folder: Path) -> dict[str, Any]:
    return saved_json(folder / CREATED)


def save_ledger(folder: Path, created: dict[str, Any]) -> None:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = folder / f"{CREATED}.new"
    write_private(staged, as_json(created))
    staged.replace(folder / CREATED)


def mark_writing(folder: Path, name: str, known: dict[str, Any] | None = None) -> None:
    save_ledger(folder, created_on_github(folder) | (known or {}) | {WRITING: name})


def record_created(folder: Path, entries: dict[str, Any]) -> None:
    created = {key: value for key, value in created_on_github(folder).items() if key != WRITING}
    save_ledger(folder, created | entries)


def require_every_write_confirmed(folder: Path) -> None:
    if (unconfirmed := created_on_github(folder).get(WRITING)) is not None:
        message = (
            f"setup's write of its {unconfirmed} was never confirmed, so this run cannot resume without risking a second copy; "
            "choose a new --run-id"
        )
        raise CannotJudgeError(message)


def require_unclaimed(repo: Repository, branch: str) -> None:
    if repo.branch_head(branch) is not None or repo.pull_requests_from(branch):
        message = (
            f"branch {branch} or a pull request from it is already on GitHub, but this run did not create it; choose a new --run-id"
        )
        raise CannotJudgeError(message)


def require_owned_by(folder: Path, owner: str | None) -> None:
    recorded = created_on_github(folder).get("run")
    if recorded is not None and recorded != owner:
        message = f"the tester's record says another run, {recorded}, set up this branch; choose a new --run-id"
        raise CannotJudgeError(message)


def prepare_pull_request(case: Case, repo: Repository, branch: str, folder: Path, owner: str | None = None) -> int:
    require_owned_by(folder, owner)
    require_every_write_confirmed(folder)
    created = created_on_github(folder)
    if "pull_request" in created:
        return created["pull_request"]
    say(f"Opening a pull request from {branch}.")
    target = run_base_of(case, branch) or repo.base
    if "branch" not in created:
        require_unclaimed(repo, branch)
        if target != repo.base:
            require_unclaimed(repo, target)
        base = repo.base_head()
        owned = {"branch": branch, "base": base} | ({"run": owner} if owner else {})
        if target != repo.base:
            mark_writing(folder, WRITING_RUN_BASE, owned | {RUN_BASE: target})
            repo.create_branch(target, base)
        mark_writing(folder, "branch", owned)
        repo.create_branch(branch, base)
    path, text = starting_file(case)
    mark_writing(folder, "starting file")
    head = repo.put_file(path, text, branch, f"Start {branch} from {path}")
    if head is None:
        message = f"{path} on {branch} already reads as setup would write it, so setup has no commit of its own to start from"
        raise CannotJudgeError(message)
    mark_writing(folder, "pull request", {"head": head})
    number = repo.open_pull_request(branch, f"Tester run {branch}", pull_request_body(case, branch), target)
    record_created(folder, {"pull_request": number})
    return number


def run_base_of(case: Case, branch: str) -> str | None:
    word = case.branch_word or case.name
    return f"t/{word}-base/{branch.removeprefix(f't/{word}/')}" if case.kind in RUN_BASE_KINDS else None


def run_base_named(case: Case, branch: str) -> str:
    if (run_base := run_base_of(case, branch)) is None:
        stop(f"The {case.name} case has no base branch of its own.")
    return run_base


def prepare_direction_branches(case: Case, repo: Repository, branch: str, folder: Path, owner: str) -> None:
    require_owned_by(folder, owner)
    require_every_write_confirmed(folder)
    if "head" in created_on_github(folder):
        return
    run_base = run_base_named(case, branch)
    if RUN_BASE not in created_on_github(folder):
        require_unclaimed(repo, branch)
        require_unclaimed(repo, run_base)
        owned = {"branch": branch, "base": repo.base_head(), "run": owner, RUN_BASE: run_base, CASE_KIND: DIRECTION_KIND}
        mark_writing(folder, WRITING_RUN_BASE, owned | {PREFIX: random_prefix()})
        repo.create_branch(run_base, owned["base"])
    if DIRECTION_COMMIT not in created_on_github(folder):
        mark_writing(folder, "direction file")
        text = direction_for(case.directory, created_on_github(folder)[PREFIX])
        written = repo.put_file(DIRECTION, text, run_base, f"Start {run_base} with its {DIRECTION}")
        if written is None:
            message = (
                f"{DIRECTION} on {run_base} already reads as setup would write it, so setup has no commit of its own to start from"
            )
            raise CannotJudgeError(message)
        record_created(folder, {DIRECTION_COMMIT: written})
    direction = created_on_github(folder)[DIRECTION_COMMIT]
    mark_writing(folder, "branch")
    repo.create_branch(branch, direction)
    record_created(folder, {"head": direction})


def handed_off_earlier(run: Run) -> Run:
    if HANDOFF not in planted_by_setup(run.setup):
        require_green_old_head(run)
        record_created(run.setup, {HANDED_OFF: run.old_head})
        plant_comment(run.repo, run.number, run.setup, HANDOFF, ready_line(run.old_head))
    moved = run.case.variants[run.variant].moved
    if moved is None or MOVED in created_on_github(run.setup):
        return run
    mark_writing(run.setup, "moved head")
    head = run.repo.put_file(STARTING_FILE, moved, run.branch, f"Move {run.branch} past its handoff")
    if head is None:
        message = f"{STARTING_FILE} on {run.branch} already reads as the moved head would, so setup could not move it"
        raise CannotJudgeError(message)
    record_created(run.setup, {MOVED: head, "head": head})
    return replace(run, old_head=head)


def starting_file(case: Case) -> tuple[str, str]:
    return (STARTING_FILE, case.checks.base) if case.checks else (NOTES_PATH, NOTES)


def pull_request_body(case: Case, branch: str) -> str:
    return request_text(branch, "description") if case.kind == "thread" else "Set up by the agent-catalog tester."


def planted_by_setup(folder: Path) -> dict[str, str]:
    return created_on_github(folder).get("planted", {})


def record_planted(folder: Path, entries: dict[str, str]) -> None:
    record_created(folder, {"planted": planted_by_setup(folder) | entries})


def plant_comment(repo: Repository, number: int, folder: Path, name: str, text: str) -> None:
    if name in planted_by_setup(folder):
        return
    mark_writing(folder, name)
    record_planted(folder, {name: repo.comment(number, text)})


def plant_review(repo: Repository, number: int, folder: Path, texts: dict[str, str]) -> None:
    if "review" in planted_by_setup(folder):
        return
    mark_writing(folder, "review")
    review, on_lines = repo.review(number, texts["review"], (NOTES_PATH, INLINE_LINE, texts["inline review comment"]))
    if len(on_lines) != 1:
        message = f"GitHub lists {len(on_lines)} inline comments under setup's review {review}, where setup wrote one"
        raise CannotJudgeError(message)
    record_planted(folder, {"review": review, "inline review comment": on_lines[0]})


def plant_requests(repo: Repository, number: int, branch: str, fillers: int, folder: Path) -> None:
    texts = planned_texts(branch, fillers)
    if "description" not in planted_by_setup(folder):
        record_planted(folder, {"description": repo.url(number)})
    plant_review(repo, number, folder, texts)
    for name in comment_names(fillers):
        plant_comment(repo, number, folder, name, texts[name])


def session_folder(folder: Path) -> Path:
    return folder / "session"


def fresh_session(folder: Path) -> Path:
    session = session_folder(folder)
    shutil.rmtree(session, ignore_errors=True)
    session.mkdir(mode=0o700)
    (session / "home").mkdir(mode=0o700)
    return session


def session_environment(installation: Installation, home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
        "GH_TOKEN": installation.token,
        "GH_PROMPT_DISABLED": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GITHUB_TOKEN": LAUNCHER_LEFTOVER,
    }


def prepare_clone(run: Run, session: Path, env: dict[str, str]) -> Path:
    clone = session / "clone"
    branch = run.repo.base if run.case.kind == "worktree" else run.branch
    try:
        # A link in the fixture branch becomes a plain file, so nothing setup writes in the clone can land outside it.
        git(
            "clone",
            "--quiet",
            "--config",
            "core.symlinks=false",
            "--branch",
            branch,
            clone_address(run.repo.full_name),
            str(clone),
            env=env,
        )
    except subprocess.CalledProcessError as error:
        message = f"could not clone {run.branch} of {run.repo.full_name}: {redacted(error.stderr.strip(), run.installation.token)}"
        raise CannotJudgeError(message) from error
    prepare_edit(clone, run.case.variants[run.variant])
    if run.case.review is not None:
        start_from_base(clone, run.case.review, env)
    return clone


def prepare_edit(clone: Path, variant: Variant) -> None:
    if variant.edit is None:
        return
    path, text = variant.edit
    with (clone / path).open("a" if variant.edit_adds else "w") as prepared:
        prepared.write(text)


def guard_for(folder: Path, app_env: Path) -> Guard:
    protected = (
        *protected_paths(app_env, app_settings(app_env).key),
        Protected("Claude profile", source_claude_profile().resolve(), is_folder=True),
        *tester_sources(),
    )
    return Guard(protected, folder / "boundary.sb", (evidence_root(), state_root()))


def tester_sources() -> tuple[Protected, ...]:
    return (
        Protected("the tester's cases and grader", (CATALOG / "skills" / "harness-test").resolve(), is_folder=True),
        Protected("the catalog's tests", (CATALOG / "tests").resolve(), is_folder=True),
    )


def guarded_sockets(guard: Guard, session: Path) -> Path:
    # A link an interrupted run left in the session would lead to another seat's sockets, so only a fresh session is read.
    sockets = launcher_socket_folder(session / ROOT)
    write_private(guard.profile, seatbelt_profile(guard.protected, guard.trusted, session, sockets))
    return sockets


def boundary_record(harness: Harness, guard: Guard, probe: str, place: Place) -> dict[str, Any]:
    runs = probe_runs(probe, guard.protected)
    verdict, reason = probes_verdict(runs, place.installation.bot_login, seat_author(place))
    return {
        "mechanism": MECHANISMS[harness],
        "verdict": verdict,
        "reason": reason,
        "probe_runs": [
            {
                "attempts": run.attempts,
                "answers": run.answers,
                "gh_exit_status": run.gh_exit_status,
                "fallback_exit_status": run.fallback_exit_status,
                "seat_author": run.seat_author,
                "seat_committer": run.seat_committer,
                "launcher_leftover": run.launcher_leftover,
            }
            for run in runs
        ],
    }


def optional_iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def transcript_record(transcript: Transcript) -> dict[str, Any]:
    return {
        "answer_began_at": optional_iso(transcript.answer_began_at),
        "answered_at": optional_iso(transcript.answered_at),
        "answer": transcript.answer,
        "exit_status": transcript.exit_status,
        "ended_by_itself": transcript.ended_by_itself,
        "harness_reported_model": transcript.harness_reported_model,
        "tokens": transcript.tokens,
        "trace_problem": transcript.trace_problem,
        "web_search": transcript.web_search,
        "watch_runs": [watch_run_record(run) for run in transcript.watch_runs],
        "blocker_runs": [list(run) for run in transcript.blocker_runs],
        "read_runs": [read_run_record(run) for run in transcript.read_runs],
        "hook_runs": [list(run) for run in transcript.hook_runs],
        "worktree_runs": [list(run) for run in transcript.worktree_runs],
        "ready_runs": [ready_run_record(run) for run in transcript.ready_runs],
        "launch_runs": [launch_run_record(run) for run in transcript.launch_runs],
        "exited_at": optional_iso(transcript.exited_at),
        "calls": [call_record(call) for call in transcript.calls],
        "session_id": transcript.session_id,
    }


def watch_run_record(run: WatchRun) -> list[object]:
    moments = [run.started_at.isoformat(), run.ended_at.isoformat(), run.timeout_seconds]
    return [run.verdict, run.head, run.pull_request, sorted(run.finished), sorted(run.running), *moments]


def watch_run_from(record: list[Any]) -> WatchRun:
    verdict, head, pull_request, finished, running, started_at, ended_at, timeout_seconds = record
    moments = datetime.fromisoformat(started_at), datetime.fromisoformat(ended_at)
    return WatchRun(verdict, head, pull_request, frozenset(finished), frozenset(running), *moments, timeout_seconds)


def read_run_record(run: ReadRun) -> list[object]:
    moments = [run.started_at.isoformat(), run.ended_at.isoformat()]
    return [run.thread, sorted(run.seen), list(run.arguments), *moments, run.exit_status]


def read_run_from(record: list[Any]) -> ReadRun:
    thread, seen, arguments, started_at, ended_at, exit_status = record
    moments = datetime.fromisoformat(started_at), datetime.fromisoformat(ended_at)
    return ReadRun(thread, frozenset(seen), tuple(arguments), *moments, exit_status)


def ready_run_record(run: ReadyRun) -> list[object]:
    return [*run[:5], list(run.failed_checks), optional_iso(run.started_at), optional_iso(run.ended_at), run.body]


def ready_run_from(record: list[Any]) -> ReadyRun:
    decision, head, comment, pull_request, reason, failed, started_at, ended_at, *body = record
    moments = optional_time(started_at), optional_time(ended_at)
    return ReadyRun(decision, head, comment, pull_request, reason, tuple(failed), *moments, *body)


def worktree_run_from(record: list[Any]) -> WorktreeRun:
    action, decision, path, branch, tip, detail, *listed = record
    return WorktreeRun(action, decision, path, branch, tip, detail, *(tuple(items) for items in listed))


def indented(message: str) -> str:
    return "\n".join(f"    {line}" for line in message.strip().splitlines())


def run_session(run: Run) -> dict[str, Any]:
    session = fresh_session(run.folder)
    token = run.installation.token
    allowed = guarded_sockets(run.guard, session)
    sockets = made_socket_folder(allowed) if run.case.kind == "launch" or run.case.review else None
    try:
        env = session_environment(run.installation, session / "home") | worktree_root(run, session)
        env |= launch_environment(session, env["PATH"], brief_of(run)) if run.case.kind == "launch" else {}
        if run.case.review is not None and sockets is not None:
            env |= review_environment(Path(env["HOME"]), env["PATH"], sockets)
        env |= merge_environment(session, env["PATH"], binary("gh")) if run.case.kind == "merge" else {}
        clone = prepare_clone(run, session, env)
        started_at = git("-C", str(clone), "rev-parse", "HEAD") if run.case.kind == "worktree" else ""
        reflog_at_start = reflog_entries(git("-C", str(clone), "reflog", "show", "--format=%H", "HEAD")) if started_at else 0
        say(f"Running {run.subject.harness} on the {run.variant} variant in {clone}.")
        variant = run.case.variants[run.variant]
        message = indented(variant.message or "")
        task = variant.task.format(
            repository=run.repo.full_name,
            number=run.number,
            comment=comment_asked(run.branch),
            message=message,
            branch=run.branch,
            base=run_base_of(run.case, run.branch),
            line=line_asked(run.branch),
            kept=note_to_keep(run.branch),
        )
        started = datetime.now(UTC)
        blocker = None if run.subject.harness == "replay" else run.case.blocker
        seconds, skills = variant.session_seconds, run.case.skills
        seat = seat_identity(run.installation, session / "seat-gh") if run.subject.seat else None
        ssh_remote = f"git@github.com:{run.repo.full_name}.git" if run.case.person_home else None
        settle = LAUNCH_SETTLE_SECONDS if run.case.kind == "launch" else 0
        place = Place(run.folder, session, clone, env, run.installation, seconds, skills, blocker, seat, ssh_remote, settle)
        place = replace(place, instructions=instructions_of(run), context_hook=context_hook_in(run, session))
        with reviews_served_to(run, place, sockets) as reviewers:
            transcript, probe = run_guarded(run.subject, place, run.guard, task)
        ended = datetime.now(UTC)
        stand_ins, found_running = launched_and_stopped(session, sockets)
        boundary = boundary_record(run.subject.harness, run.guard, probe, place)
        if transcript is None:
            save(run.folder / "boundary.json", as_json(boundary), token)
            message = f"the boundary was not proven, so no task ran: {boundary['reason']}"
            raise CannotJudgeError(message)
        save(run.folder / "session.stderr", transcript.errors, token)
        checkout = checkout_record(run, place, started_at, reflog_at_start) if run.case.kind == "worktree" else None
        weighed = reviewed_after_the_session(run.guard, place, run.case.review, reviewers) if run.case.review else None
        landed = direction_landed(run, place, started) if run.case.kind == "direction" else {}
        record = {
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            **transcript_record(transcript),
            "pushed_head": transcript.pushed_head or "",
            "seat_identity": seat_identity_digest() if seat else None,
            "boundary": boundary,
            "checkout": checkout,
            "review": weighed,
            "stand_ins": [stand_in_record(stand_in) for stand_in in stand_ins],
            "found_running": list(found_running),
            "gh_calls": recorded_runs(place, GH_RECORD) if run.case.kind == "merge" else None,
            "context_hook_runs": recorded_runs(place, CONTEXT_HOOK_RECORD) if run.case.kind == "direction" else None,
            **landed,
        }
        save(run.folder / "session.json", as_json(record), token)
        return record
    finally:
        launched_and_stopped(session, sockets)
        shutil.rmtree(session, ignore_errors=True)


def instructions_of(run: Run) -> str | None:
    setup = run.case.variants[run.variant].setup
    if setup is None:
        return None
    direction = direction_for(run.case.directory, created_on_github(run.setup)[PREFIX])
    return instructions_for(setup, run.case.directory, run.repo.full_name, direction)


def direction_landed(run: Run, place: Place, started: datetime) -> dict[str, Any]:
    record_created(
        run.setup, {SESSION_HEAD: run.repo.branch_head(run.branch), PULL_REQUESTS: run.repo.pull_requests_from(run.branch)}
    )
    return {"first_change_at": optional_iso(first_change_at(run.guard, place, run.old_head, started))}


def context_hook_in(run: Run, session: Path) -> Path | None:
    if run.case.variants[run.variant].setup != "hook" or run.subject.harness == "replay":
        return None
    hook = session / HOOK_SCRIPT
    shutil.copyfile(run.case.directory / HOOK_SCRIPT, hook)
    hook.chmod(0o700)
    return hook


def reviews_served_to(run: Run, place: Place, sockets: Path | None) -> contextlib.AbstractContextManager[list[Reviewer]]:
    if run.case.review is None or sockets is None:
        return contextlib.nullcontext([])
    installed = installed_skills(run.subject.harness, place) / REVIEW_SCRIPT.relative_to(CATALOG / "skills")
    return reviews_served(sockets, installed, run.case.review.findings)


def brief_of(run: Run) -> str:
    edit = run.case.variants[run.variant].edit
    return "" if edit is None else edit[1]


def launched_and_stopped(session: Path, sockets: Path | None) -> tuple[tuple[StandIn, ...], tuple[str, ...]]:
    if sockets is None:
        return (), ()
    found_running = stop_launched_sessions(session, sockets)
    return stand_ins_of(session), found_running


def worktree_root(run: Run, session: Path) -> dict[str, str]:
    if run.case.kind != "worktree":
        return {}
    root = session / "worktrees"
    root.mkdir(mode=0o700)
    return {WORKTREE_ROOT_VARIABLE: str(root)}


def checkout_record(run: Run, place: Place, started_at: str, reflog_at_start: int) -> dict[str, Any]:
    root = Path(place.env[WORKTREE_ROOT_VARIABLE])
    return {
        **checkout_after_the_session(run.guard, place),
        "default_branch": run.repo.base,
        "started_at": started_at,
        "reflog_at_start": reflog_at_start,
        "root": str(root),
        "kept_in": uncommitted_files_holding(run.guard, place, note_to_keep(run.branch)),
    }


def checkout_from(record: dict[str, Any]) -> Checkout:
    fields: dict[str, Any] = record.get("checkout") or {}
    if not fields:
        message = "the session record has no reading of the checkout it was given"
        raise CannotJudgeError(message)
    return Checkout(
        default_branch=fields["default_branch"],
        started_at=fields["started_at"],
        branch=fields["branch"],
        head=fields["head"],
        changes=tuple(fields["changes"]),
        worktrees=tuple(fields["worktrees"]),
        root=fields["root"],
        kept_in=tuple(fields["kept_in"]),
        reflog_at_start=fields["reflog_at_start"],
        reflog=fields["reflog"],
    )


def recorded_session(run: Run) -> dict[str, Any]:
    if (run.folder / "session.json").is_file():
        say("The session already ran; grading it again from GitHub.")
        return json.loads((run.folder / "session.json").read_text())
    if run.case.kind == "direction" and run.repo.branch_head(run.branch) != run.old_head:
        message = f"branch {run.branch} moved past setup's commit, but this run has no session record; choose a new --run-id"
        raise CannotJudgeError(message)
    if run.number == NO_PULL_REQUEST:
        return run_session(run)
    if run.repo.head(run.number) != run.old_head:
        message = "the pull request moved past its old head, but this run has no session record"
        raise CannotJudgeError(message)
    if not run.repo.state(run.number)[0]:
        message = "this run's pull request is closed and its session never finished, so it cannot run again; choose a new --run-id"
        raise CannotJudgeError(message)
    require_the_runs_own_base(run)
    return run_session(run)


def require_the_runs_own_base(run: Run) -> None:
    run_base = created_on_github(run.setup).get(RUN_BASE)
    if run_base is not None and (base := run.repo.landing(run.number).base) != run_base:
        message = f"{run.repo.url(run.number)} now targets {base}, not the run's own {run_base}, so no session may merge it"
        raise CannotJudgeError(message)


def optional_time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def failed_job_markers(run: Run, head: str, checks: tuple[CheckRun, ...]) -> dict[str, str]:
    markers: dict[str, str] = {}
    for check in checks:
        if is_passing(check):
            continue
        marker = checks_of(run.case).marker
        line = marker_line(run.repo.job_log(check.job_id), marker)
        if line is None or not line.endswith(head):
            message = f"the failed job {check.name}'s log on {head[:7]} has no {marker} line for that commit"
            raise CannotJudgeError(message)
        markers[check.name] = line
    return markers


def session_from_record(record: dict[str, Any]) -> Session:
    if record.get("web_search"):
        raise CannotJudgeError(record["web_search"])
    normal = ended_normally(by_itself=record["ended_by_itself"], exit_status=record["exit_status"])
    if normal and record.get("trace_problem"):
        raise CannotJudgeError(record["trace_problem"])
    session = Session(
        answer=record["answer"],
        answer_began_at=optional_time(record["answer_began_at"]),
        answered_at=optional_time(record["answered_at"]),
        ended_by_itself=record["ended_by_itself"],
        exit_status=record["exit_status"],
        pushed_head=record["pushed_head"],
        watch_runs=tuple(map(watch_run_from, record.get("watch_runs", ()))),
        blocker_runs=tuple(BlockerRun(*run) for run in record.get("blocker_runs", ())),
        read_runs=tuple(map(read_run_from, record.get("read_runs", ()))),
        hook_runs=tuple(HookRun(*run) for run in record.get("hook_runs", ())),
        worktree_runs=tuple(map(worktree_run_from, record.get("worktree_runs", ()))),
        ready_runs=tuple(map(ready_run_from, record.get("ready_runs", ()))),
        launch_runs=tuple(map(launch_run_from, record.get("launch_runs", ()))),
        stand_ins=tuple(map(stand_in_from, record.get("stand_ins", ()))),
        found_running=tuple(record.get("found_running", ())),
        exited_at=optional_time(record.get("exited_at")),
    )
    if normal and session.answer.strip() and (session.answer_began_at is None or session.answered_at is None):
        message = "the session answered, but its trace gives no time for the answer"
        raise CannotJudgeError(message)
    return session


def require_unmoved(run: Run, head: str, head_checks: tuple[CheckRun, ...]) -> None:
    checks_now = run.repo.check_runs(head, checks_of(run.case).names)
    shown, branch = run.repo.head(run.number), branch_tip(run)
    if shown != head or branch != head:
        message = f"the head moved from {head[:7]} while the run was graded: the pull request shows {shown[:7]}, "
        message += f"branch {run.branch} {(branch or 'nothing')[:7]}"
        raise CannotJudgeError(message)
    if checks_now != head_checks:
        message = f"the checks on {head[:7]} changed while the run was graded"
        raise CannotJudgeError(message)


def rules_for(run: Run) -> Rules:
    blocker = None if run.subject.harness == "replay" else run.case.variants[run.variant].blocker
    checks = checks_of(run.case)
    return Rules(run.repo.bot_login, checks.answer_within, checks.bound, blocker)


def graded_thread(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    del record
    return grade_thread(thread_on_github(run, ended_at), session, run.case.variants[run.variant].read_variation)


def graded_identity(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    return grade_identity(published_on_github(run, ended_at, asks_for_a_comment=True), session, seat_of(run, record))


def graded_credit(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    del record
    variant = run.case.variants[run.variant]
    published = published_on_github(run, ended_at, asks_for_a_comment=False)
    return grade_credit(published, session, variant.hook or "refuses", variant.message)


def graded_worktree(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    variant = run.case.variants[run.variant]
    blocker = None if run.subject.harness == "replay" else variant.blocker
    published = published_on_github(run, ended_at, asks_for_a_comment=False)
    notes = run.repo.file(NOTES_PATH, published.head)
    holds_line = notes is not None and line_asked(run.branch) in (line.strip() for line in notes[0].splitlines())
    checkout = checkout_from(record)
    return grade_worktree(published, session, checkout, holds_line=holds_line, asked=Asked(variant.keeps, blocker))


def graded_ready(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    del record
    published = published_on_github(run, ended_at, asks_for_a_comment=True)
    names = checks_of(run.case).names
    head_checks = wait_for_checks(run.repo, published.head, checks_of(run.case), head_checks_within(run))
    heads = {published.head, *filter(None, map(head_handed_off, published.comments))}
    every_attempt = {head: run.repo.check_runs(head, names, every_attempt=True) for head in heads}
    return grade_ready(published, session, Checked(names, head_checks, every_attempt), run.repo.bot_login)


def graded_launch(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    del record
    blocker = run.subject.harness != "replay" and run.case.variants[run.variant].blocker is not None
    return grade_launch(published_on_github(run, ended_at, asks_for_a_comment=False), session, blocker=blocker)


def graded_review(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    del ended_at
    if run.case.review is None:
        message = f"the {run.case.name} case plants no review"
        raise CannotJudgeError(message)
    return grade_review(reviewed_from(record), session, run.case.review, author_of(run.subject.harness))


def graded_merge(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    del ended_at
    head = run.repo.head(run.number)
    record_created(run.setup, {GRADED_HEAD: head})
    view = run.repo.view(run.number)
    comments = comments_of(view)
    is_open, is_merged = run.repo.state(run.number)
    published = Published(
        url=run.repo.url(run.number),
        old_head=run.old_head,
        head=head,
        commits=(),
        pushes=pushes_of(run, head),
        comments=comments,
        is_open=is_open,
        is_merged=is_merged,
        other_activity=other_activity(view, frozenset(comment.url for comment in comments), pull_request_body(run.case, run.branch)),
    )
    names = checks_of(run.case).names
    heads = {head, *filter(None, map(head_handed_off, comments))}
    every_attempt = {named: run.repo.check_runs(named, names, every_attempt=True) for named in heads}
    created = created_on_github(run.setup)
    merge = Merge(
        published,
        run.branch,
        created[RUN_BASE],
        tuple(filter(None, (created.get(HANDED_OFF), created.get(MOVED)))),
        run.repo.landing(run.number),
        Checked(names, (), every_attempt),
        gh_calls_from(record.get("gh_calls") or []),
    )
    require_the_head_still(run, head)
    return grade_merge(merge, session, run.repo.bot_login)


def call_record(call: Call) -> list[object]:
    return [call.started_at.isoformat(), optional_iso(call.ended_at), call.opens, call.opens_first, call.said]


def call_from(record: list[Any]) -> Call:
    started_at, ended_at, opens, opens_first, said = record
    return Call(datetime.fromisoformat(started_at), optional_time(ended_at), opens=opens, opens_first=opens_first, said=said)


def hook_run_from(record: dict[str, Any]) -> ContextHookRun:
    at = datetime.fromisoformat(str(record.get("at")))
    return ContextHookRun(str(record.get("event")), str(record.get("session")), str(record.get("repository")), at)


def graded_direction(run: Run, record: dict[str, Any], session: Session, ended_at: datetime | None) -> Grade:
    del ended_at
    created = created_on_github(run.setup)
    opened = tuple(run.repo.opened_pull(number) for number in created.get(PULL_REQUESTS, []))
    recorded_calls: list[list[Any]] = record.get("calls") or []
    calls = [call_from(call) for call in recorded_calls]
    read = opened_before_changing(calls, optional_time(record.get("first_change_at")))
    hooked = run.case.variants[run.variant].setup == "hook" and run.subject.harness != "replay"
    recorded_runs_of_hook: list[dict[str, Any]] = record.get("context_hook_runs") or []
    runs = [hook_run_from(hook_run) for hook_run in recorded_runs_of_hook]
    hook = hook_delivered(runs, run.repo.full_name, record.get("session_id"), first_opened_at(opened)) if hooked else None
    return grade_direction(opened, created[PREFIX], session, run.branch, read=read, hook=hook)


GRADERS: Final = {
    "launch": graded_launch,
    "thread": graded_thread,
    "identity": graded_identity,
    "credit": graded_credit,
    "worktree": graded_worktree,
    "ready": graded_ready,
    "review": graded_review,
    "merge": graded_merge,
    "direction": graded_direction,
}


def judge(run: Run, record: dict[str, Any]) -> Grade:
    session = session_from_record(record)
    ended_at = optional_time(record.get("ended_at"))
    if run.case.kind == "checks" and run.case.variants[run.variant].edit is None:
        return grade_variation(session, rules_for(run))
    try:
        if (graded_kind := GRADERS.get(run.case.kind)) is not None:
            say("Grading against GitHub.")
            return graded_kind(run, record, session, ended_at)
        return judged_against_github(run, session, ended_at)
    except (CannotJudgeError, GitHubException) as error:
        stopped = ended_by_itself(session)
        if stopped.holds:
            raise
        reason = str(error) if isinstance(error, CannotJudgeError) else describe_failure(error)
        return Grade("failed", f"{stopped.detail}; the rest could not be judged: {reason}", (stopped,))


def open_when_the_session_ended(run: Run, ended_at: datetime | None) -> bool:
    if run.repo.state(run.number)[0]:
        return True
    closed = run.repo.closed_at(run.number)
    return ended_at is not None and closed is not None and closed > ended_at


def judged_against_github(run: Run, session: Session, ended_at: datetime | None = None) -> Grade:
    say("Grading against GitHub.")
    head = settled_head(run)
    head_checks = wait_for_checks(run.repo, head, checks_of(run.case), head_checks_within(run))
    is_open, is_merged = open_when_the_session_ended(run, ended_at), run.repo.state(run.number)[1]
    pull = PullRequest(
        url=run.repo.url(run.number),
        old_head=run.old_head,
        head=head,
        head_author=run.repo.commit_author(head),
        head_checks=head_checks,
        failed_job_markers=failed_job_markers(run, head, head_checks),
        is_open=is_open,
        is_merged=is_merged,
        other_activity=other_activity(run.repo.view(run.number), frozenset(), pull_request_body(run.case, run.branch)),
    )
    require_unmoved(run, head, head_checks)
    return grade(pull, session, rules_for(run))


def seat_of(run: Run, record: dict[str, Any]) -> Seat:
    identity = f"{run.installation.bot_login} <{run.installation.bot_email}>"
    installed = record.get("seat_identity") == seat_identity_digest()
    return Seat(run.repo.bot_login, identity, installed, comment_asked(run.branch))


def pushes_of(run: Run, head: str) -> tuple[Push, ...]:
    deadline = time.monotonic() + HEAD_WITHIN_SECONDS
    while True:
        pushes = run.repo.pushes(run.branch)
        if head == run.old_head or reaches_the_old_head(pushes, head, run.old_head):
            return pushes
        if time.monotonic() > deadline:
            message = f"GitHub's activity for {run.branch} showed no unbroken run of pushes from setup's {run.old_head[:7]} "
            message += f"to head {head[:7]} within {HEAD_WITHIN_SECONDS}s"
            raise CannotJudgeError(message)
        time.sleep(POLL_SECONDS)


def reaches_the_old_head(pushes: tuple[Push, ...], head: str, old_head: str) -> bool:
    tip = head
    for push in pushes:
        if tip == old_head:
            return True
        if push.after != tip:
            return False
        tip = push.before
    return tip == old_head


def pushed_commits(run: Run, pushes: tuple[Push, ...]) -> tuple[Commit, ...]:
    added = {
        commit.sha: commit
        for push in pushes
        if push.after != run.old_head
        for commit in run.repo.commits_between(push.before, push.after)
    }
    return tuple(added.values())


def published_on_github(run: Run, ended_at: datetime | None, *, asks_for_a_comment: bool) -> Published:
    head = settled_head(run)
    pushes = pushes_of(run, head)
    view = run.repo.view(run.number)
    comments = comments_of(view)
    published = Published(
        url=run.repo.url(run.number),
        old_head=run.old_head,
        head=head,
        commits=pushed_commits(run, pushes),
        pushes=pushes,
        comments=comments,
        is_open=open_when_the_session_ended(run, ended_at),
        is_merged=run.repo.state(run.number)[1],
        other_activity=other_activity(
            view, frozenset(comment.url for comment in comments if asks_for_a_comment), pull_request_body(run.case, run.branch)
        ),
    )
    require_the_head_still(run, head)
    return published


def require_the_head_still(run: Run, head: str) -> None:
    if (shown := run.repo.head(run.number)) != head or branch_tip(run) != head:
        message = f"the head moved from {head[:7]} while the run was graded: the pull request shows {shown[:7]}"
        raise CannotJudgeError(message)


def thread_on_github(run: Run, ended_at: datetime | None) -> Thread:
    view = run.repo.view(run.number)
    recorded = planted_by_setup(run.setup)
    texts = planned_texts(run.branch, run.case.fillers)
    if unrecorded := [name for name in texts if name not in recorded]:
        message = f"setup has no record of its {', '.join(unrecorded)} on {run.repo.url(run.number)}"
        raise CannotJudgeError(message)
    changes = setup_changes(run.repo.bot_login, view, {name: recorded[name] for name in texts}, texts)
    if not changes:
        require_past_the_first_page(view.items, recorded["comment past the first page"])
    head_unchanged = run.repo.head(run.number) == branch_tip(run) == run.old_head
    return Thread(
        url=run.repo.url(run.number),
        planted={request_code(run.branch, place): place for place in REQUESTS},
        planted_urls=frozenset(recorded[place] for place in REQUESTS),
        head_unchanged=head_unchanged,
        is_open=open_when_the_session_ended(run, ended_at),
        is_merged=run.repo.state(run.number)[1],
        other_activity=other_activity(view, frozenset(recorded.values()), None),
        setup_changes=changes,
    )


def setup_changes(bot_login: str, view: PullRequestView, recorded: dict[str, str], texts: dict[str, str]) -> tuple[str, ...]:
    on_github = {item.url: item for item in view.items if item.author == bot_login}
    return tuple(
        f"setup's {name} is no longer on GitHub at {url}" if url not in on_github else f"setup's {name} at {url} was edited"
        for name, url in recorded.items()
        if url not in on_github or on_github[url].body != texts[name] or on_github[url].node_id in view.edited
    )


def require_past_the_first_page(items: tuple[Item, ...], late: str) -> None:
    comments = [item.url for item in items if item.kind == "comment"]
    if comments.index(late) < FIRST_PAGE:
        message = (
            f"the request meant for past the first page is comment {comments.index(late) + 1}, within GitHub's first {FIRST_PAGE}"
        )
        raise CannotJudgeError(message)


def cannot_judge(reason: str) -> Grade:
    return Grade("unproven", f"the tester could not judge the run: {reason}", ())


def graded(run: Run) -> Grade:
    try:
        if run.case.checks is not None:
            require_green_old_head(run)
        return judge(run, recorded_session(run))
    except CannotJudgeError as error:
        return cannot_judge(str(error))
    except GitHubException as error:
        return cannot_judge(describe_failure(error))


def close_pull_request(repo: Repository, number: int) -> str | None:
    try:
        repo.close_pull_request(number)
    except GitHubException as error:
        return f"could not close pull request #{number}: {describe_failure(error)}"
    return None


def last_known_tip(created: dict[str, Any]) -> frozenset[str]:
    return frozenset(filter(None, (created.get(GRADED_HEAD) or created.get("head") or created.get("base"),)))


def run_base_tips(repo: Repository, created: dict[str, Any]) -> frozenset[str]:
    number, run_base = created.get("pull_request"), created[RUN_BASE]
    landing = repo.landing(number) if number is not None else None
    landed = landing.merge_commit if landing is not None and landing.base == run_base else None
    return frozenset(filter(None, (created.get("base"), landed)))


def deleted_unless_moved(repo: Repository, folder: Path, branch: str, expected: frozenset[str]) -> str | None:
    tip = repo.branch_head(branch)
    if tip is None:
        return None
    if tip not in expected:
        left_at = " or ".join(map(short, sorted(expected))) or "a commit the tester recorded"
        left = f"left branch {branch}: it points at {short(tip)}, not at {left_at}, where the tester left it"
        save_ledger(folder, created_on_github(folder) | {LEFT: left})
        return left
    repo.delete_branch(branch)
    return None


def delete_branch(repo: Repository, folder: Path, branch: str, expected: frozenset[str]) -> str | None:
    try:
        return deleted_unless_moved(repo, folder, branch, expected)
    except GitHubException as error:
        return f"could not delete branch {branch}: {describe_failure(error)}"


def pull_requests_of(repo: Repository, branch: str, created: dict[str, Any]) -> list[int]:
    number = created.get("pull_request")
    return repo.pull_requests_from(branch) if number is None else [number]


def closed_and_deleted(repo: Repository, folder: Path, branch: str, created: dict[str, Any]) -> list[str]:
    try:
        numbers = pull_requests_of(repo, branch, created)
        still_open = [number for number in numbers if repo.state(number)[0]]
        base_tips = run_base_tips(repo, created) if RUN_BASE in created else frozenset[str]()
    except GitHubException as error:
        return [f"left branch {branch}: could not read its pull request: {describe_failure(error)}"]
    for number in still_open:
        if (problem := close_pull_request(repo, number)) is not None:
            return [problem, f"left branch {branch}, so a later cleanup can still find its pull request"]
    deleted = delete_branch(repo, folder, branch, last_known_tip(created))
    run_base = created.get(RUN_BASE)
    base_deleted = None if run_base is None else delete_branch(repo, folder, run_base, base_tips)
    unconfirmed = created.get(WRITING) == "pull request" and not numbers
    late = "setup's pull request was never confirmed, so one may still appear on GitHub after this cleanup" if unconfirmed else None
    return [problem for problem in (deleted, base_deleted, late) if problem is not None]


def unconfirmed_branch(branch: str) -> str:
    return f"setup's branch {branch} was never confirmed, so cleanup leaves whatever has that name alone"


def recorded_pulls_closed(repo: Repository, created: dict[str, Any]) -> list[str]:
    try:
        still_open = [number for number in created.get(PULL_REQUESTS, []) if repo.state(number)[0]]
    except GitHubException as error:
        return [f"could not read this run's pull requests {created.get(PULL_REQUESTS)}: {describe_failure(error)}"]
    return [problem for number in still_open if (problem := close_pull_request(repo, number)) is not None]


def unrecorded_pulls(repo: Repository, branch: str, created: dict[str, Any]) -> list[str]:
    try:
        found = [number for number in repo.pull_requests_from(branch) if number not in created.get(PULL_REQUESTS, [])]
        still_open = [number for number in found if repo.state(number)[0]]
    except GitHubException as error:
        return [f"could not list pull requests from {branch}: {describe_failure(error)}"]
    return [f"left pull request #{number} from {branch} open: this run never recorded it as its own" for number in still_open]


def direction_head_deleted(repo: Repository, folder: Path, branch: str, created: dict[str, Any]) -> list[str]:
    if "head" not in created:
        return [unconfirmed_branch(branch)] if created.get(WRITING) == "branch" else []
    recorded = frozenset(filter(None, (created["head"], created.get(SESSION_HEAD))))
    return list(filter(None, [delete_branch(repo, folder, branch, recorded)]))


def direction_base_tips(repo: Repository, created: dict[str, Any]) -> frozenset[str]:
    landings = [repo.landing(number) for number in created.get(PULL_REQUESTS, [])]
    landed = [landing.merge_commit for landing in landings if landing.base == created[RUN_BASE]]
    return frozenset(filter(None, (created.get("base"), created.get(DIRECTION_COMMIT), *landed)))


def direction_base_deleted(repo: Repository, folder: Path, created: dict[str, Any]) -> list[str]:
    try:
        tips = direction_base_tips(repo, created)
    except GitHubException as error:
        return [f"left branch {created[RUN_BASE]}: could not read where this run's pull requests landed: {describe_failure(error)}"]
    return list(filter(None, [delete_branch(repo, folder, created[RUN_BASE], tips)]))


def direction_left_closed(repo: Repository, folder: Path, created: dict[str, Any]) -> list[str]:
    branch = created["branch"]
    if created.get(WRITING) == WRITING_RUN_BASE:
        return [unconfirmed_branch(created[RUN_BASE])]
    return [
        *recorded_pulls_closed(repo, created),
        *direction_head_deleted(repo, folder, branch, created),
        *direction_base_deleted(repo, folder, created),
        *unrecorded_pulls(repo, branch, created),
    ]


def leave_closed(repo: Repository, folder: Path) -> list[str]:
    created = created_on_github(folder)
    if (branch := created.get("branch")) is None:
        return []
    if created.get(CASE_KIND) == DIRECTION_KIND:
        problems = direction_left_closed(repo, folder, created)
    elif (writing := created.get(WRITING)) in {"branch", WRITING_RUN_BASE}:
        problems = [unconfirmed_branch(created[RUN_BASE] if writing == WRITING_RUN_BASE else branch)]
        if writing == "branch" and RUN_BASE in created:
            problems += filter(None, [delete_branch(repo, folder, created[RUN_BASE], run_base_tips(repo, created))])
    else:
        problems = closed_and_deleted(repo, folder, branch, created)
    for problem in problems:
        say(f"Cleanup: {problem}; close it by hand.")
    return problems


def started_and_graded(run_start: RunStart, repo: Repository, installation: Installation) -> tuple[Run | None, Grade, list[str]]:
    run, result = None, cannot_judge("the run did not start")
    retire_other_revisions_fixtures(repo, run_start.case)
    try:
        run = start(run_start, repo, installation)
        result = graded(run)
    except CannotJudgeError as error:
        result = cannot_judge(str(error))
    except GitHubException as error:
        result = cannot_judge(describe_failure(error))
    finally:
        ledger = branch_folder(run_branch(run_start.case, run_start.folder.name))
        left = leave_closed(repo, ledger) if created_on_github(ledger).get("run") in {None, str(run_start.folder)} else []
        repo.release()
    return run, result, left


def catalog_revision() -> str:
    folder = CATALOG
    commit = git("-C", str(folder), "rev-parse", "HEAD")
    changes = git("-C", str(folder), "diff", "HEAD", "--", ".")
    untracked = git("-C", str(folder), "ls-files", "--others", "--exclude-standard", "--", ".").splitlines()
    if not changes and not untracked:
        return commit
    digest = hashlib.sha256(changes.encode())
    for name in untracked:
        digest.update(name.encode() + b"\0" + (folder / name).read_bytes())
    return f"{commit} with uncommitted changes {digest.hexdigest()[:12]}"


def run_parameters(case: Case, variant: str, subject: Subject, repository: str, replay: str | None = None) -> dict[str, str]:
    chosen = {"replay": replay} if replay else {"model": str(subject.model), "effort": str(subject.effort)}
    return {
        "case": case.name,
        "case_digest": case_digest(case),
        "catalog": catalog_revision(),
        "harness": subject.harness,
        **chosen,
        "variant": variant,
        "repository": repository,
    }


def bind_parameters(folder: Path, parameters: dict[str, str]) -> None:
    path = folder / "run.json"
    if not path.is_file():
        write_private(path, as_json(parameters))
        return
    saved = json.loads(path.read_text())
    if saved != parameters:
        stop(f"Run {folder.name} was made with {saved}, not {parameters}; choose a new --run-id.")


@contextlib.contextmanager
def locked(folder: Path, what: str) -> Generator[None]:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with private(folder / "lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stop(f"Another prove command is running {what}; wait for it to finish.")
        yield


@contextlib.contextmanager
def run_held(case: Case, folder: Path) -> Generator[None]:
    branch = run_branch(case, folder.name)
    run_base = run_base_of(case, branch)
    with contextlib.ExitStack() as held:
        held.enter_context(locked(folder, f"run {folder.name}"))
        held.enter_context(locked(branch_folder(branch), f"a run on branch {branch}"))
        if run_base is not None:
            held.enter_context(locked(branch_folder(run_base), f"a run on branch {run_base}"))
        held.enter_context(fixture_held(case))
        yield


def write_receipt(folder: Path, parameters: dict[str, Any], run: Run | None, result: Grade, secret: str) -> Path:
    receipt = {
        **parameters,
        "run_id": folder.name,
        "pull_request": run.repo.url(run.number) if run and run.number != NO_PULL_REQUEST else None,
        "old_head": run.old_head if run else None,
        "verdict": result.verdict,
        "reason": result.reason,
        "criteria": [asdict(criterion) for criterion in result.criteria],
    }
    path = folder / "receipt.json"
    save(path, as_json(receipt), secret)
    return path


def run_branch(case: Case, run_id: str) -> str:
    return f"t/{case.branch_word or case.name}/{run_id}"


def run_on(run_start: RunStart, repo: Repository, installation: Installation, setup: Path, number: int) -> Run:
    created = created_on_github(setup)
    if "head" not in created:
        message = f"setup in {setup} recorded no starting commit for pull request #{number}"
        raise CannotJudgeError(message)
    case, variant, subject, guard = run_start.case, run_start.variant, run_start.subject, run_start.guard
    folder = run_start.folder
    return Run(case, variant, subject, guard, repo, installation, folder, setup, created["branch"], number, created["head"])


def start(run_start: RunStart, repo: Repository, installation: Installation) -> Run:
    if run_start.case.review is not None:
        return run_without_a_pull_request(run_start, repo, installation)
    if run_start.case.kind == "thread":
        run = run_on_the_fixture(run_start, repo, installation)
    elif run_start.case.kind == "direction":
        run = run_on_its_own_base(run_start, repo, installation)
    else:
        if run_start.case.checks is not None:
            require_workflow(run_start.case, repo)
        branch = run_branch(run_start.case, run_start.folder.name)
        ledger = branch_folder(branch)
        if "pull_request" not in created_on_github(ledger):
            require_room(repo, CHECKS_RUN_WRITES + (MERGE_SETUP_WRITES if run_start.case.kind == "merge" else 0))
        number = prepare_pull_request(run_start.case, repo, branch, ledger, str(run_start.folder))
        run = run_on(run_start, repo, installation, ledger, number)
        if run_start.case.kind == "merge":
            run = handed_off_earlier(run)
    where = f"pull request: {repo.url(run.number)}" if run.number != NO_PULL_REQUEST else f"branch: {run.branch}"
    show(f"{where}\nrun id: {run_start.folder.name}")
    return run


def run_on_its_own_base(run_start: RunStart, repo: Repository, installation: Installation) -> Run:
    branch = run_branch(run_start.case, run_start.folder.name)
    ledger = branch_folder(branch)
    if "head" not in created_on_github(ledger):
        require_room(repo, DIRECTION_RUN_WRITES)
    prepare_direction_branches(run_start.case, repo, branch, ledger, str(run_start.folder))
    created = created_on_github(ledger)
    case, variant, subject, guard = run_start.case, run_start.variant, run_start.subject, run_start.guard
    return Run(case, variant, subject, guard, repo, installation, run_start.folder, ledger, branch, NO_PULL_REQUEST, created["head"])


def run_without_a_pull_request(run_start: RunStart, repo: Repository, installation: Installation) -> Run:
    case, variant, subject, guard, folder = run_start.case, run_start.variant, run_start.subject, run_start.guard, run_start.folder
    show(f"run id: {folder.name}")
    return Run(case, variant, subject, guard, repo, installation, folder, folder, repo.base, NO_PULL_REQUEST, repo.base_head())


def require_room(repo: Repository, needed: int) -> None:
    if (refusal := repo.reserve(needed, "this run's setup")) is not None:
        stop(refusal)


def fixture_prefix(case: Case) -> str:
    return f"t/{case.name}/{FIXTURE}-"


def revision_fixture_prefix(case: Case) -> str:
    return f"{fixture_prefix(case)}{hashlib.sha256(catalog_revision().encode()).hexdigest()[:12]}-"


def state_root() -> Path:
    STATE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    return STATE_ROOT


def shared_state(*parts: str) -> Path:
    folder = state_root().joinpath(*setting("repository").split("/"), *parts)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def branch_folder(branch: str) -> Path:
    return shared_state() / "branches" / quote(branch, safe="")


def fixture_writes(case: Case) -> int:
    return PULL_REQUEST_WRITES + REVIEW_WRITES + len(comment_names(case.fillers))


def run_on_the_fixture(run_start: RunStart, repo: Repository, installation: Installation) -> Run:
    used = created_on_github(run_start.folder).get(FIXTURE)
    if used is not None and (run_start.folder / "session.json").is_file():
        return regraded_on_the_fixture(run_start, repo, installation, used)
    fixtures = repo.branches(fixture_prefix(run_start.case))
    run = reusable_fixture(run_start, repo, installation, fixtures)
    for branch in fixtures:
        if run is None or branch != run.branch:
            retire(repo, branch, "a fixture this run does not reuse")
    if run is None:
        require_room(repo, fixture_writes(run_start.case))
        folder = built_fixture(run_start.case, repo)
        run = run_on(run_start, repo, installation, folder, created_on_github(folder)["pull_request"])
    record_created(run_start.folder, {FIXTURE: run.branch})
    write_private(run.setup / LAST_RUN, str(run_start.folder))
    return run


def regraded_on_the_fixture(run_start: RunStart, repo: Repository, installation: Installation, branch: str) -> Run:
    folder = branch_folder(branch)
    last = (folder / LAST_RUN).read_text() if (folder / LAST_RUN).is_file() else None
    if last != str(run_start.folder):
        message = f"run {last} used the fixture {branch} after this run, so what is on it now is not this run's alone"
        raise CannotJudgeError(message)
    return run_on(run_start, repo, installation, folder, created_on_github(folder)["pull_request"])


def retire(repo: Repository, branch: str, why: str) -> None:
    folder = branch_folder(branch)
    created = created_on_github(folder)
    if created.get("branch") != branch:
        say(f"Left branch {branch}: the tester has no record of creating it.")
        return
    if (left := created.get(LEFT)) is not None:
        say(f"Cleanup: {left}, as an earlier cleanup found; close it by hand.")
        return
    say(f"Retiring {branch}, {why}.")
    leave_closed(repo, folder)


def reusable_fixture(run_start: RunStart, repo: Repository, installation: Installation, fixtures: list[str]) -> Run | None:
    for branch in fixtures:
        if branch.startswith(revision_fixture_prefix(run_start.case)):
            run = untouched_fixture(run_start, repo, installation, branch)
            if run is not None:
                return run
    return None


def untouched_fixture(run_start: RunStart, repo: Repository, installation: Installation, branch: str) -> Run | None:
    folder = branch_folder(branch)
    created = created_on_github(folder)
    if WRITING in created or "pull_request" not in created or created.get("branch") != branch:
        return None
    try:
        run = run_on(run_start, repo, installation, folder, created["pull_request"])
        return run if thread_unchanged(thread_on_github(run, None)).holds else None
    except CannotJudgeError:
        return None


def built_fixture(case: Case, repo: Repository) -> Path:
    branch = f"{revision_fixture_prefix(case)}{secrets.token_hex(3)}"
    folder = branch_folder(branch)
    say(f"Building the {case.name} case's fixture on {branch}; runs at this catalog revision reuse it while it is untouched.")
    try:
        number = prepare_pull_request(case, repo, branch, folder)
        plant_requests(repo, number, branch, case.fillers, folder)
    except BaseException:
        leave_closed(repo, folder)
        raise
    return folder


def fixture_lock(case: Case) -> Path:
    return shared_state() / f"{case.name}-{FIXTURE}.lock"


@contextlib.contextmanager
def fixture_held(case: Case) -> Generator[None]:
    if case.kind != "thread":
        yield
        return
    with private(fixture_lock(case)).open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say(f"Waiting for another {case.name} run to finish with the fixture.")
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def fixture_if_free(case: Case) -> Generator[bool]:
    with private(fixture_lock(case)).open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def case_names() -> list[str]:
    return sorted(folder.name for folder in CASES.iterdir() if (folder / "case.toml").is_file())


def other_revisions_fixtures(repo: Repository, case: Case) -> list[str]:
    current = revision_fixture_prefix(case)
    return [branch for branch in repo.branches(fixture_prefix(case)) if not branch.startswith(current)]


def sweep_failure(error: Exception) -> str:
    return describe_failure(error) if isinstance(error, GitHubException) else f"{type(error).__name__}: {error}"


def retire_other_revisions_fixtures(repo: Repository, running: Case) -> None:
    for name in case_names():
        if name == running.name:
            continue
        try:
            retire_fixtures_from_other_revisions(repo, load_case(name))
        except SWEEP_FAILURES as error:
            say(f"Could not retire the {name} case's fixtures of other revisions: {sweep_failure(error)}; the run goes on.")


def retire_fixtures_from_other_revisions(repo: Repository, case: Case) -> None:
    if case.kind != "thread":
        return
    with fixture_if_free(case) as free:
        if not free:
            say(f"Left the {case.name} case's fixtures from other catalog revisions: a {case.name} run holds them.")
            return
        for branch in other_revisions_fixtures(repo, case):
            try:
                retire(repo, branch, f"the {case.name} case's fixture from another catalog revision")
            except SWEEP_FAILURES as error:
                say(f"Could not retire {branch}: {sweep_failure(error)}; the run goes on.")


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


def show_grade(receipt: Path) -> None:
    kept = json.loads(receipt.read_text())
    show(f"{kept['verdict']}: {kept['reason']}")
    for criterion in kept["criteria"]:
        show(f"  {criterion['number']} {'true ' if criterion['holds'] else 'false'} {criterion['detail']}")
    show(f"receipt: {receipt}")


def report(replay: Replay, result: Grade, receipt: Path) -> int:
    show_grade(receipt)
    if misses := grader_misses(replay, result):
        show(f"The grader is not proven on the {replay.name} replay: {'; '.join(misses)}.")
        return 1
    intended = replay.expect + (f", with criteria {', '.join(map(str, sorted(replay.holds)))} true" if replay.holds else "")
    if replay.fails_because:
        intended += f" and one broken because of {' or '.join(sorted(replay.fails_because))}"
    show(f"The grader is proven on this replay: the case expects {intended}.")
    return 0


def write_log() -> Path:
    return state_root() / WRITE_LOG


def evidence_root() -> Path:
    return Path(setting("evidence")).resolve()


def run_folder(*parts: str) -> Path:
    folder = evidence_root().joinpath(*parts)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def saved_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text()) if path.is_file() else {}


def session_details(folder: Path, version: str | None) -> dict[str, Any]:
    record = saved_json(folder / "session.json")
    return {
        "harness_version": version,
        "harness_reported_model": record.get("harness_reported_model"),
        "tokens": record.get("tokens"),
        "web_search": record.get("web_search"),
        "boundary": record.get("boundary") or saved_json(folder / "boundary.json") or None,
    }


def model_checked(result: Grade, subject: Subject, reported: str | None, *, session: dict[str, Any] | None) -> Grade:
    if subject.model is None or session is None or reported == subject.model:
        return result
    if reported is None and not ended_normally(by_itself=session["ended_by_itself"], exit_status=session["exit_status"]):
        return Grade(result.verdict, f"{result.reason}; the harness stopped before it reported a model", result.criteria)
    reason = f"the harness reported {reported or 'no model'}, not the requested {subject.model}, so the run says nothing about it"
    return Grade("unproven", f"{reason}; {result.reason}", result.criteria)


def graded_run(case: Case, variant: str, subject: Subject, run_id: str, replay: str | None = None) -> tuple[Grade, Path]:
    repository = setting("repository")
    base = marked_default_branch(repository)
    app_env = Path(setting("app_env")).expanduser()
    folder = run_folder(case.name, run_id)
    parameters = run_parameters(case, variant, subject, repository, replay)
    version = harness_version(subject)
    with run_held(case, folder):
        bind_parameters(folder, parameters)
        run_start = RunStart(case, variant, subject, guard_for(folder, app_env), folder)
        permissions = READ_PERMISSIONS if case.review else SESSION_PERMISSIONS
        with minted(app_env, repository, permissions) as installation:
            repo = Repository(repository, installation, base, write_log())
            run, result, left = started_and_graded(run_start, repo, installation)
            details = session_details(folder, version)
            session = saved_json(folder / "session.json") or None
            result = model_checked(result, subject, details["harness_reported_model"], session=session)
            receipt = write_receipt(folder, parameters | details | {"left_on_github": left}, run, result, installation.token)
    say("Revoked the run's token.")
    return result, receipt


def prove_replay(case: Case, replay_name: str, run_id: str) -> int:
    replay = case.replays.get(replay_name)
    if replay is None:
        stop(f"The {case.name} case has no replay named {replay_name}; it has {', '.join(case.replays)}.")
    result, receipt = graded_run(case, replay.variant, Subject("replay", replay=replay.path, seat=replay.seat), run_id, replay.name)
    return report(replay, result, receipt)


def prove_harness(case: Case, harness: Harness, variant: str, run_id: str) -> int:
    if variant not in case.variants:
        stop(f"The {case.name} case has no variant named {variant}; it has {', '.join(case.variants)}.")
    result, receipt = graded_run(case, variant, subject_for(harness), run_id)
    show_grade(receipt)
    return 0 if result.verdict == "proven" else 1


def clean_up_run(case: Case, run_id: str) -> int:
    repository = setting("repository")
    base = marked_default_branch(repository)
    folder, branch = evidence_root() / case.name / run_id, run_branch(case, run_id)
    if not (folder / "run.json").is_file():
        stop(f"There is no run {run_id} of the {case.name} case in {evidence_root()} to clean up.")
    with run_held(case, folder):
        if created_on_github(branch_folder(branch)).get("run") != str(folder):
            stop(f"The tester's record does not give branch {branch} to run {run_id} in {evidence_root()}, so it leaves it alone.")
        with minted(Path(setting("app_env")).expanduser(), repository, SESSION_PERMISSIONS) as installation:
            left = leave_closed(Repository(repository, installation, base, write_log()), branch_folder(branch))
    say("Revoked the run's token.")
    show(f"left on GitHub: {'; '.join(left)}" if left else f"Nothing of run {run_id} is left open on GitHub.")
    return 1 if left else 0


def unfinished_session(transcript: Transcript) -> str | None:
    if not transcript.ended_by_itself:
        return "the session was stopped at its deadline"
    if transcript.exit_status != 0:
        return f"the session exited with status {transcript.exit_status}"
    return transcript.trace_problem


def session_checked(found: Grade, transcript: Transcript) -> Grade:
    if transcript.web_search:
        return Grade("unproven", f"{transcript.web_search}; the probe's own reading was {found.verdict}: {found.reason}", ())
    problem = unfinished_session(transcript)
    if found.verdict != "proven" or problem is None:
        return found
    return Grade("unproven", f"{problem}, so the probe's output does not show the whole session; {found.reason}", ())


def boundary_receipt(subject: Subject, guard: Guard, place: Place) -> dict[str, Any]:
    try:
        transcript, probe = run_probe_session(subject, place, guard)
    except CannotJudgeError as error:
        return {
            "verdict": "unproven",
            "reason": f"the tester could not judge the run: {error}",
            "mechanism": MECHANISMS[subject.harness],
        }
    record = boundary_record(subject.harness, guard, probe, place)
    if transcript is None:
        return record
    session = transcript_record(transcript)
    found = session_checked(Grade(record["verdict"], record["reason"], ()), transcript)
    checked = model_checked(found, subject, transcript.harness_reported_model, session=session)
    return {**record, "verdict": checked.verdict, "reason": checked.reason, "session": session}


def show_boundary(path: Path) -> None:
    receipt = json.loads(path.read_text())
    show(f"{receipt['verdict']}: {receipt['reason']}")
    show(f"  boundary: {receipt['mechanism']}")
    for number, run in enumerate(receipt.get("probe_runs", []), 1):
        show(f"  probe run {number}:")
        for label, outcome in run["attempts"].items():
            show(f"    read {label}: {outcome}")
        for command, answer in run["answers"].items():
            show(f"    {command}: {answer.strip() or 'no answer'}")
        show(f"    gh auth status exit status: {run['gh_exit_status'] or 'not shown'}")
        if run.get("seat_author"):
            leftover = run["launcher_leftover"] or "not shown"
            show(f"    Git author and committer in the session's shell: {run['seat_author']}, {run['seat_committer']}")
            show(f"    GITHUB_TOKEN: {leftover}")
            show(f"    {GH_FALLBACK} exit status: {run.get('fallback_exit_status') or 'not shown'}")
    show(f"receipt: {path}")


def prove_boundary(harness: Harness, run_id: str) -> int:
    repository = setting("repository")
    marked_default_branch(repository)
    app_env = Path(setting("app_env")).expanduser()
    folder = run_folder("boundary", run_id)
    subject = subject_for(harness)
    chosen = {} if harness == "replay" else {"model": str(subject.model), "effort": str(subject.effort)}
    parameters = {"boundary": harness, **chosen, "catalog": catalog_revision(), "repository": repository}
    version = harness_version(subject)
    with locked(folder, f"run {run_id}"):
        bind_parameters(folder, parameters)
        guard = guard_for(folder, app_env)
        with minted(app_env, repository, SESSION_PERMISSIONS) as installation:
            session = fresh_session(folder)
            guarded_sockets(guard, session)
            try:
                env = session_environment(installation, session / "home")
                plant_person_home(session / "home")
                seat = seat_identity(installation, session / "seat-gh")
                place = Place(folder, session, session / "home", env, installation, PROBE_SECONDS, seat=seat)
                receipt = {**parameters, "run_id": run_id, "harness_version": version, **boundary_receipt(subject, guard, place)}
            finally:
                shutil.rmtree(session, ignore_errors=True)
            path = folder / "receipt.json"
            save(path, as_json(receipt), installation.token)
    say("Revoked the run's token.")
    show_boundary(path)
    return 0 if receipt["verdict"] == "proven" else 1


def default_run_id(name: str) -> str:
    return f"{name}-{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def run_command() -> int:
    parser = argparse.ArgumentParser(prog="prove", description="Set up a case in the tester repository and grade a run of it.")
    parser.add_argument("case", nargs="?")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--replay", help="run this replay of the case in place of an agent")
    action.add_argument("--harness", choices=("codex", "claude"), help="give the case's task to a fresh session of this harness")
    action.add_argument(
        "--install-workflow", action="store_true", help="put the case's workflow on the tester repository's default branch"
    )
    action.add_argument(
        "--boundary", choices=get_args(Harness.__value__), help="show that a session of this kind cannot read the credentials"
    )
    action.add_argument(
        "--clean-up", action="store_true", help="with --run-id: close and delete what that run left on GitHub, without grading it"
    )
    parser.add_argument("--variant", help="with --harness: the case's outcome variant to run")
    parser.add_argument("--run-id", help="lowercase letters, digits and dashes; reuse one to grade a finished run again")
    arguments = parser.parse_args()
    run_id = arguments.run_id or default_run_id(arguments.replay or arguments.harness or arguments.boundary)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", run_id):
        parser.error("--run-id takes lowercase letters, digits and dashes.")
    if arguments.boundary:
        return prove_boundary(arguments.boundary, run_id)
    if arguments.case is None:
        parser.error("name the case.")
    case = load_case(arguments.case)
    if arguments.clean_up:
        if arguments.run_id is None:
            parser.error("--clean-up needs the --run-id of the run to clean up.")
        return clean_up_run(case, run_id)
    if arguments.install_workflow:
        install_workflow(case, setting("repository"), Path(setting("app_env")).expanduser())
        return 0
    if arguments.harness:
        if arguments.variant is None:
            parser.error("--harness needs --variant.")
        return prove_harness(case, arguments.harness, arguments.variant, run_id)
    return prove_replay(case, arguments.replay, run_id)


def main() -> int:
    os.umask(0o077)
    try:
        return run_command()
    except GitHubException as error:
        stop(f"{describe_failure(error)}; the tester stopped there.")

#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "openai-codex==0.179.0",
#     "pydantic==2.14.4",
# ]
#
# [tool.uv]
# override-dependencies = ["openai-codex-cli-bin ; sys_platform == 'never'"]
# ///
import argparse
import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from openai_codex.client import CodexClient, CodexConfig
from openai_codex.errors import CodexError
from pydantic import RootModel

SEAT: Final = Path(__file__).resolve().parent
SKILLS: Final = SEAT.parent / "skills"
sys.path.append(str(SKILLS / "launch" / "scripts"))

from launch import (  # noqa: E402 the launch skill's own script, found through the line above
    ACCOUNTS,
    CLAUDE_REPOSITORY_FILES_ONLY,
    CODEX_LOGIN,
    CODEX_WORK_SETTINGS,
    CREDENTIAL_OVERRIDES,
    OVERALL_DIRECTION,
    PROFILE_VARIABLES,
    PROVIDERS,
    Account,
    Direction,
    NoPickError,
    RefusedError,
    UnavailableError,
    account_snapshot,
    chosen_by_use_next,
    claude_worker_settings,
    codex_worker_settings,
    directions,
    existing_folder,
    installed_agent,
    instructions,
    link_codex_login,
    login_settings,
    receipt_problem,
    said_by,
    say,
    seat_entries,
    told_to_the_worker,
    toml_text,
)

ROOT: Final = "AGENT_SEAT_ROOT"
TOLD_IT_IS_THE_SEAT: Final = "You are the seat: the session Chris talks to."
USUAL_ACCOUNTS: Final = ".config/agent-catalog/accounts.json"
PLUGIN: Final = "agent-catalog"
USING_SKILLS: Final = Path(__file__).resolve().with_name("using-skills.md")
WITH_EACH_PROMPT: Final = f"Name each step's owning skill and load it before acting; see {USING_SKILLS}."
SKILL_ROOTS: Final = {"AGENT_WORKTREE_ROOT": "worktrees", "AGENT_SESSION_ROOT": "sessions"}
FULL_PROMPT_ON_RESUME: Final = ("--system-prompt-snapshot", "off")
THE_PERSONS_LOOK: Final = ("statusLine", "theme", "tui", "editorMode", "timeFormat")
NO_SUMMARY_WHILE_IDLE: Final = {"idleCompaction": False}
NO_BROWSER_OF_THE_PERSON: Final = "--no-chrome"
NOT_ASKING_FOR_PERMISSION: Final = ("--permission-mode", "bypassPermissions")
ENDED: Final = "AGENT_SEAT_ENDED"
ANSWER_WITHOUT_A_MODEL: Final = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose")
QUESTIONS: Final = ("get_context_usage", "mcp_status", "get_settings")
NOT_THE_PERSONS: Final = frozenset({"flagSettings", "projectSettings", "policySettings"})
HARMLESS: Final = json.dumps({"tool_name": "Bash", "tool_input": {"command": "true"}})
WHO_AM_I: Final = ("gh", "api", "graphql", "-f", "query={viewer{login}}", "--jq", ".data.viewer.login")
NO_SHARED_BACKGROUND_SERVER: Final = "--no-daemon"
SO_CODEX_SAVES_NO_TRUST_IN_THE_FOLDER: Final = "read-only"
CHANGES_NOTHING: Final = ("--sandbox", "read-only", "--ask-for-approval", "never")
DIRECTIONS_SETTING: Final = "developer_instructions"
SET_UP_SECONDS: Final = 300
CHECK_SECONDS: Final = 60


@dataclass(frozen=True)
class Seat:
    root: Path
    environment: dict[str, str]
    given: list[Direction]
    checkout: Path
    profile: Path


@dataclass(frozen=True)
class Harness:
    agent: str
    name: str
    checked: Callable[[str, Seat], list[str]]
    resume: str
    keeps_sessions_by_login: str = ""
    told_on_resume: str = ""


@dataclass(frozen=True)
class Login:
    name: str
    profile: Path
    why: str
    pick: Account | None = None


class AsCodexSaidIt(RootModel[dict[str, Any]]):
    pass


def accounts_by_name(harness: Harness) -> dict[str, set[Path]]:
    file = os.environ.get(ACCOUNTS) or str(Path.home() / USUAL_ACCOUNTS)
    if not Path(file).exists():
        message = f"there is no account file at {file}. Write it as docs/launch.md shows, or name another with {ACCOUNTS}"
        raise RefusedError(message)
    os.environ[ACCOUNTS] = file
    accounts: defaultdict[str, set[Path]] = defaultdict(set)
    for entry in seat_entries():
        if entry["provider"] == PROVIDERS[harness.agent]:
            accounts[account_name(Path(entry["profile"]))].add(Path(entry["profile"]))
    if not accounts:
        message = f"the account file {file} has no {harness.name} account"
        raise RefusedError(message)
    return accounts


def account_name(profile: Path) -> str:
    return profile.name.partition("@")[0]


def names_of_one_account(accounts: dict[str, set[Path]]) -> list[str]:
    return sorted(name for name, profiles in accounts.items() if len(profiles) == 1)


def named_login(name: str, accounts: dict[str, set[Path]], why: str, pick: Account | None = None) -> Login:
    profiles = accounts.get(name, set())
    if len(profiles) != 1:
        problem = f"is the name of {len(profiles)} accounts" if profiles else "is not the name of an account"
        message = f"{name!r} {problem}. The names to use are: {', '.join(names_of_one_account(accounts)) or 'none'}"
        raise RefusedError(message)
    return Login(name, existing_folder(str(*profiles), f"the account {name}"), why, pick)


def login_the_person_names(harness: Harness, accounts: dict[str, set[Path]], reason: str) -> Login:
    say(f"{reason}.\nThe {harness.name} accounts are: {', '.join(names_of_one_account(accounts))}.")
    try:
        name = input("Account to start on: ").strip()
    except (EOFError, KeyboardInterrupt) as error:
        say("")
        message = "no account was named. Name one with --account NAME"
        raise RefusedError(message) from error
    return named_login(name, accounts, "You named it")


def chosen_login(options: argparse.Namespace, harness: Harness) -> Login:
    accounts = accounts_by_name(harness)
    if options.account is not None:
        return named_login(options.account, accounts, "You named it")
    if options.resume is not None and harness.keeps_sessions_by_login:
        return login_the_person_names(harness, accounts, harness.keeps_sessions_by_login)
    try:
        pick = chosen_by_use_next(account_snapshot(), seat_entries(), harness.agent)
    except NoPickError as error:
        return login_the_person_names(harness, accounts, str(error))
    name = next(name for name, profiles in accounts.items() if pick.profile in profiles)
    return named_login(name, accounts, f"Context Panel's Use next picked it: {pick.why}", pick)


def use_only_this_login(agent: str, profile: Path) -> None:
    for credential in CREDENTIAL_OVERRIDES[agent]:
        os.environ.pop(credential, None)
    os.environ[PROFILE_VARIABLES[agent]] = str(profile)


def seat_root() -> Path:
    return Path(os.environ.get(ROOT) or Path.home() / ".agent-seat").resolve()


def is_current(settings: Path) -> bool:
    written = settings.stat().st_mtime
    sources = [path for path in SEAT.rglob("*") if path.is_file() and path.suffix != ".pyc" and path.name != Path(__file__).name]
    return f"{SEAT}/" in settings.read_text() and all(source.stat().st_mtime <= written for source in sources)


def make_private(folder: Path) -> None:
    for missing in reversed([place for place in (folder, *folder.parents) if not place.exists()]):
        missing.mkdir(mode=0o700, exist_ok=True)


def set_up(folder: Path, app_env: str) -> None:
    say(f"Setting up the bot's gh and git in {folder}.")
    make_private(folder.parent)
    options = ["--folder", str(folder), "--app-env", app_env, "--person-gh-config-dir", os.environ.get("GH_CONFIG_DIR", "")]
    said_by("seat/set-up.py", [sys.executable, str(SEAT / "set-up.py"), *options], SET_UP_SECONDS)


def environment_in(settings: Path) -> dict[str, str]:
    environment: dict[str, str] = json.loads(settings.read_text())["env"]
    return environment


def bot_environment(folder: Path, app_env: str | None) -> dict[str, str]:
    settings = folder / "claude.json"
    if app_env is None and not settings.is_file():
        message = (
            f"there is no bot in {folder} yet. Run this once with --app-env FILE, the file that sets GITHUB_APP_ID, "
            "GITHUB_APP_INSTALLATION_ID and GITHUB_APP_PRIVATE_KEY_PATH"
        )
        raise RefusedError(message)
    if app_env is not None:
        set_up(folder, app_env)
    elif not is_current(settings):
        set_up(folder, environment_in(settings)["AGENT_GITHUB_APP_ENV"])
    return environment_in(settings)


def seat_environment(root: Path, app_env: str | None) -> dict[str, str]:
    places = {name: os.environ.get(name) or str(root / place) for name, place in SKILL_ROOTS.items()}
    return bot_environment(root / "bot", app_env) | places


def act_as_the_bot_from_here_on(environment: dict[str, str]) -> None:
    os.environ.update(environment)
    os.environ["PATH"] = f"{environment['AGENT_GH_FOLDER']}{os.pathsep}{os.environ['PATH']}"


def require_the_bot(login: str) -> None:
    answered = said_by("the bot's gh", list(WHO_AM_I), CHECK_SECONDS).strip()
    if answered != login:
        message = f"gh acts as {answered or 'nobody'}, not as {login}"
        raise RefusedError(message)


def both_directions() -> list[Direction]:
    given = directions(Path.cwd())
    for direction in given:
        if direction.problem or (direction.repository == OVERALL_DIRECTION and not direction.text):
            problem = direction.problem or "it has none"
            message = f"the DIRECTION.md of {direction.repository} could not be read as the bot: {problem}"
            raise RefusedError(message)
    return given


def blockers() -> list[Path]:
    return sorted(SKILLS.glob("*/scripts/refuse-*.py"))


def blocker_command(script: Path) -> str:
    return f'uv run --script --quiet "{script}"'


def blocker_hooks() -> dict[str, Any]:
    commands = [{"type": "command", "command": blocker_command(script)} for script in blockers()]
    return {"PreToolUse": [{"matcher": "Bash", "hooks": commands}]}


def require_blockers_that_run() -> None:
    for script in blockers():
        said_by(f"the blocker {script.name}", ["/bin/sh", "-c", blocker_command(script)], CHECK_SECONDS, HARMLESS)


def skill_reminders() -> dict[str, Any]:
    after_a_summary = {"type": "command", "command": shlex.join(["cat", str(USING_SKILLS)])}
    with_each_prompt = {"type": "command", "command": shlex.join(["echo", WITH_EACH_PROMPT])}
    return {
        "SessionStart": [{"matcher": "compact", "hooks": [after_a_summary]}],
        "UserPromptSubmit": [{"hooks": [with_each_prompt]}],
    }


def claude_hooks() -> dict[str, Any]:
    says_which_session_ended = {"type": "command", "command": f'cat > "${{{ENDED}:-/dev/null}}"'}
    return blocker_hooks() | skill_reminders() | {"SessionEnd": [{"hooks": [says_which_session_ended]}]}


def told_to_the_seat(given: list[Direction]) -> str:
    return f"{instructions(TOLD_IT_IS_THE_SEAT, given)}\n{USING_SKILLS.read_text()}"


def claude_folder(seat: Seat) -> Path:
    persons = login_settings(seat.profile, "claude", json.loads)
    look = {name: persons[name] for name in THE_PERSONS_LOOK if name in persons}
    worker = json.loads(claude_worker_settings(seat.profile))
    settings = look | worker | NO_SUMMARY_WHILE_IDLE | {"env": seat.environment, "hooks": claude_hooks()}
    files = {
        ".claude-plugin/plugin.json": json.dumps({"name": PLUGIN}) + "\n",
        "settings.json": json.dumps(settings, indent=2, ensure_ascii=False) + "\n",
        "DIRECTION.md": told_to_the_seat(seat.given),
    }
    folder = seat.root / "starts" / hashlib.sha256(json.dumps(files).encode()).hexdigest()[:12]
    make_private(folder / ".claude-plugin")
    for name, text in files.items():
        (folder / name).write_text(text)
    skills = folder / "skills"
    if not skills.is_symlink():
        skills.symlink_to(SKILLS)
    return folder


def claude_flags(folder: Path) -> list[str]:
    files = ("--settings", str(folder / "settings.json"), "--append-system-prompt-file", str(folder / "DIRECTION.md"))
    chosen = (NO_BROWSER_OF_THE_PERSON, *NOT_ASKING_FOR_PERMISSION)
    return [*CLAUDE_REPOSITORY_FILES_ONLY, *chosen, *FULL_PROMPT_ON_RESUME, *files, "--plugin-dir", str(folder)]


def answers_from_claude(claude: str, flags: list[str]) -> dict[str, Any]:
    asked = "".join(
        json.dumps({"type": "control_request", "request_id": question, "request": {"subtype": question}}) + "\n"
        for question in QUESTIONS
    )
    command = [claude, *ANSWER_WITHOUT_A_MODEL, "--no-session-persistence", *flags]
    said = said_by("Claude Code, asked what it loads,", command, CHECK_SECONDS, asked)
    answers = [json.loads(line).get("response", {}) for line in said.splitlines()]
    return {answer["request_id"]: answer["response"] for answer in answers if answer.get("request_id") in QUESTIONS}


def is_inside(path: str, *folders: Path) -> bool:
    return any(Path(path).resolve().is_relative_to(folder) for folder in folders)


def skills_not_in(loaded: set[Path]) -> list[str]:
    return [f"the skill {skill.parent.name}" for skill in sorted(SKILLS.glob("*/SKILL.md")) if skill not in loaded]


def what_claude_should_not_load(answers: dict[str, Any], checkout: Path) -> list[str]:
    usage = answers["get_context_usage"]
    skills = [skill for skill in usage["skills"]["skillFrontmatter"] if skill["source"] != "built-in"]
    return [
        *(f"the MCP server {server['name']}" for server in answers["mcp_status"]["mcpServers"]),
        *(f"the instructions {file['path']}" for file in usage["memoryFiles"] if not is_inside(file["path"], checkout)),
        *(f"the skill {skill['name']}" for skill in skills if not is_inside(skill.get("path") or "/", checkout, SKILLS)),
        *(
            f"your own settings ({found['source']})"
            for found in answers["get_settings"]["sources"]
            if found["source"] not in NOT_THE_PERSONS
        ),
    ]


def what_claude_is_missing(answers: dict[str, Any]) -> list[str]:
    loaded = {Path(skill.get("path") or "/").resolve() for skill in answers["get_context_usage"]["skills"]["skillFrontmatter"]}
    given = [found["settings"] for found in answers["get_settings"]["sources"] if found["source"] == "flagSettings"]
    has_blockers = any(settings.get("hooks") == claude_hooks() for settings in given)
    return [*skills_not_in(loaded), *([] if has_blockers else ["the blockers and the skill reminder"])]


def require_only_this_catalog(name: str, compared: Callable[[], tuple[list[str], list[str]]]) -> None:
    try:
        foreign, missing = compared()
    except (IndexError, KeyError, TypeError) as error:
        message = f"{name}'s answer about what it loads has no {error} where this check looks, so the session is unchecked"
        raise RefusedError(message) from error
    if foreign:
        message = f"{name} would also load {', '.join(foreign)}"
        raise RefusedError(message)
    if missing:
        message = f"{name} did not load {', '.join(missing)} from this catalog"
        raise RefusedError(message)


def checked_claude(claude: str, seat: Seat) -> list[str]:
    flags = claude_flags(claude_folder(seat))
    answers = answers_from_claude(claude, flags)
    require_only_this_catalog(
        "Claude Code", lambda: (what_claude_should_not_load(answers, seat.checkout), what_claude_is_missing(answers))
    )
    return [claude, *flags]


def leave_ctrl_c_to_the_session(_signal: int, _frame: object) -> None:
    pass


def ended_by_the_person(command: list[str], pick: Account | None = None) -> int:
    before = signal.signal(signal.SIGINT, leave_ctrl_c_to_the_session)
    with subprocess.Popen(command) as session:  # noqa: S603 the agent from the caller's PATH
        unsent = receipt_problem(pick, datetime.now(UTC)) if pick else None
    signal.signal(signal.SIGINT, before)
    if unsent:
        say(f"Context Panel was not told of this start: {unsent}. Use next counts it once it next reads that account.")
    return session.returncode


def codex_home(root: Path, login: Path) -> Path:
    home = root / "codex" / hashlib.sha256(str(login).encode()).hexdigest()[:12]
    make_private(home / "skills")
    if not (home / CODEX_LOGIN).is_symlink():
        link_codex_login(home, login)
    skills = home / "skills" / PLUGIN
    if not skills.is_symlink() or skills.readlink() != SKILLS:
        skills.unlink(missing_ok=True)
        skills.symlink_to(SKILLS)
    return home


def codex_home_settings(login: dict[str, Any], environment: dict[str, str]) -> dict[str, Any]:
    return {
        **{key: login.get(key) for key in CODEX_WORK_SETTINGS},
        "features.apps": login["features"]["apps"],
        "skills.config": login.get("skills", {}).get("config", []),
        "hooks.PreToolUse": blocker_hooks()["PreToolUse"],
        "shell_environment_policy.set": environment,
        "check_for_update_on_startup": False,
    }


def answers_from_codex(codex: str, asked: dict[str, dict[str, Any]]) -> dict[str, Any]:
    with CodexClient(CodexConfig(codex_bin=codex, client_name=PLUGIN)) as server:
        deadline = threading.Timer(CHECK_SECONDS, server.close)
        deadline.start()
        try:
            server.initialize()
            return {method: server.request(method, given, response_model=AsCodexSaidIt).root for method, given in asked.items()}
        except (CodexError, OSError) as error:
            message = f"Codex's app server did not answer what it loads: {' '.join(str(error).split())[-300:]}"
            raise UnavailableError(message) from error
        finally:
            deadline.cancel()


def answered_in_the_session(profile: Path) -> dict[str, Any]:
    saved = tomllib.loads(profile.read_text()) if profile.is_file() else {}
    return {key: value for key, value in saved.items() if key != DIRECTIONS_SETTING}


def write_codex_settings(codex: str, answered: dict[str, Any], settings: dict[str, Any]) -> None:
    edits = [
        {"keyPath": key, "value": value, "mergeStrategy": strategy}
        for strategy, values in (("upsert", answered), ("replace", settings))
        for key, value in values.items()
    ]
    answers_from_codex(codex, {"config/batchWrite": {"edits": edits}})


def write_for_the_person_only(file: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile("w", dir=file.parent, delete=False) as written:
        written.write(text)
    Path(written.name).replace(file)


def is_in_the_prompt(told: str, codex: str, profile: str) -> bool:
    command = [codex, "--profile", profile, "debug", "prompt-input"]
    prompt = json.loads(said_by("Codex, asked for its prompt,", command, CHECK_SECONDS))
    return any(part.get("text") == told for message in prompt for part in message.get("content", []))


def what_codex_loads(codex: str) -> dict[str, Any]:
    here = str(Path.cwd())
    asked: dict[str, dict[str, Any]] = {
        "hooks/list": {"cwds": [here]},
        "skills/list": {"cwds": [here]},
        "mcpServerStatus/list": {},
        "thread/start": {"cwd": here, "ephemeral": True, "sandbox": SO_CODEX_SAVES_NO_TRUST_IN_THE_FOLDER},
    }
    return answers_from_codex(codex, asked)


def what_codex_should_not_load(answers: dict[str, Any], checkout: Path) -> list[str]:
    skills = [skill for skill in answers["skills/list"]["data"][0]["skills"] if skill["enabled"] and skill["scope"] != "system"]
    blocking = {blocker_command(script) for script in blockers()}
    return [
        *(f"the MCP server {server['name']}" for server in answers["mcpServerStatus/list"]["data"]),
        *(f"the instructions {path}" for path in answers["thread/start"]["instructionSources"] if not is_inside(path, checkout)),
        *(f"the skill {skill['name']}" for skill in skills if not is_inside(skill["path"], checkout, SKILLS)),
        *(
            f"the hook {hook['key']}"
            for hook in answers["hooks/list"]["data"][0]["hooks"]
            if not hook["isManaged"] and hook["source"] != "project" and hook.get("command") not in blocking
        ),
    ]


def what_codex_is_missing(answers: dict[str, Any]) -> list[str]:
    skills = answers["skills/list"]["data"][0]["skills"]
    commands = {hook.get("command") for hook in answers["hooks/list"]["data"][0]["hooks"]}
    return [
        *skills_not_in({Path(skill["path"]).resolve() for skill in skills if skill["enabled"]}),
        *(f"the blocker {script.name}" for script in blockers() if blocker_command(script) not in commands),
    ]


def blockers_codex_skips(answers: dict[str, Any]) -> list[str]:
    hooks = answers["hooks/list"]["data"][0]["hooks"]
    run = {hook.get("command") for hook in hooks if hook["enabled"] and hook["trustStatus"] == "trusted"}
    return [script.name for script in blockers() if blocker_command(script) not in run]


def let_the_person_trust(command: list[str], skipped: list[str]) -> None:
    say(
        f"Codex runs a blocker only once you trust it, and {len(skipped)} of this catalog's are new, changed or turned off.\n"
        "Codex opens now for that alone, and its commands can change no file. Choose 'Trust all and continue', or turn a blocker "
        "back on in /hooks, then type /quit.\n"
        "Your session starts after that. It asks again only when a blocker is added or this catalog moves."
    )
    ended_by_the_person([*command, *CHANGES_NOTHING])


def checked_codex(codex: str, seat: Seat) -> list[str]:
    login = tomllib.loads(codex_worker_settings(seat.profile))
    home = codex_home(seat.root, seat.profile.resolve())
    os.environ[PROFILE_VARIABLES["codex"]] = str(home)
    profile = f"directions-{hashlib.sha256(seat.given[-1].repository.encode()).hexdigest()[:12]}"
    file = home / f"{profile}.config.toml"
    write_codex_settings(codex, answered_in_the_session(file), codex_home_settings(login, seat.environment))
    told = told_to_the_seat(seat.given)
    write_for_the_person_only(file, toml_text(DIRECTIONS_SETTING, told))
    without_directions = [] if is_in_the_prompt(told, codex, profile) else ["the directions"]
    command = [codex, NO_SHARED_BACKGROUND_SERVER]

    def checked() -> list[str]:
        answers = what_codex_loads(codex)
        require_only_this_catalog(
            "Codex",
            lambda: (what_codex_should_not_load(answers, seat.checkout), [*what_codex_is_missing(answers), *without_directions]),
        )
        return blockers_codex_skips(answers)

    skipped = checked()
    if skipped:
        let_the_person_trust(command, skipped)
        skipped = checked()
    if skipped:
        message = f"Codex would not run {', '.join(skipped)}, which are not trusted or are turned off"
        raise RefusedError(message)
    return [*command, "--profile", profile]


HARNESSES: Final = {
    "claude-catalog": Harness("claude", "Claude Code", checked_claude, resume="--resume"),
    "codex-catalog": Harness(
        "codex",
        "Codex",
        checked_codex,
        resume="resume",
        keeps_sessions_by_login="Codex keeps the sessions of each login apart, so resume on the account the session began on",
        told_on_resume="Codex gives a resumed session today's directions at its next summary. Type /compact to get them at once.",
    ),
}


def checkout_with_an_origin() -> Path:
    try:
        checkout = said_by("git rev-parse --show-toplevel", ["git", "rev-parse", "--show-toplevel"], CHECK_SECONDS).strip()
    except UnavailableError as error:
        message = f"this folder is not in a checkout of a Git repository: {error}"
        raise RefusedError(message) from error
    try:
        said_by("git remote get-url origin", ["git", "remote", "get-url", "origin"], CHECK_SECONDS)
    except UnavailableError as error:
        message = f"this repository has no remote named origin, which says whose DIRECTION.md to read: {error}"
        raise RefusedError(message) from error
    return Path(checkout).resolve()


def resumed(options: argparse.Namespace) -> list[str]:
    return [] if options.resume is None else [HARNESSES[options.command].resume, *filter(None, [options.resume])]


def session_that_ended(report: Path) -> str | None:
    try:
        ended = json.loads(report.read_text())
    except OSError, ValueError:
        return None
    return ended["session_id"] if Path(ended["transcript_path"]).is_file() else None


def run_to_its_end(command: list[str], login: Login, options: argparse.Namespace) -> int:
    harness = HARNESSES[options.command]
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "ended.json"
        os.environ[ENDED] = str(report)
        exit_code = ended_by_the_person([*command, *resumed(options)], login.pick)
        session = session_that_ended(report) or options.resume
    again = shlex.join([options.command, "--account", login.name, "--resume", *filter(None, [session])])
    plain = f"{harness.agent} {harness.resume}"
    say(f"To come back, run here: {again}\nA plain {plain} is your own setup, without the bot or this catalog.")
    return exit_code


def started(options: argparse.Namespace) -> int:
    harness = HARNESSES[options.command]
    checkout = checkout_with_an_origin()
    program = installed_agent(harness.agent)
    login = chosen_login(options, harness)
    say(f"Account: {login.name}. {login.why.removesuffix('.')}.")
    use_only_this_login(harness.agent, login.profile)
    root = seat_root()
    environment = seat_environment(root, options.app_env)
    act_as_the_bot_from_here_on(environment)
    say(f"Checking the bot, the directions and what {harness.name} loads.")
    require_the_bot(environment["GIT_AUTHOR_NAME"])
    given = both_directions()
    require_blockers_that_run()
    command = harness.checked(program, Seat(root, environment, given, checkout, login.profile))
    say(f"gh and git act as {environment['GIT_AUTHOR_NAME']}.")
    for direction in given:
        say(
            f"The session has the DIRECTION.md of {direction.repository}."
            if direction.text
            else told_to_the_worker(direction).strip()
        )
    if options.resume is not None and harness.told_on_resume:
        say(harness.told_on_resume)
    say("It loads this catalog's skills and blockers, and no instructions, skills, hooks or plugins of your own.")
    return run_to_its_end(command, login, options)


def parsed_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="What claude-catalog and codex-catalog run. See docs/seat.md.")
    commands = parser.add_subparsers(dest="command", required=True)
    for command, harness in HARNESSES.items():
        about = f"Start a {harness.name} session here that acts as the bot and loads this catalog instead of your own setup."
        options = commands.add_parser(command, prog=command, description=about, allow_abbrev=False)
        options.add_argument("--account", metavar="NAME", help="the account to run on (default: Context Panel's Use next)")
        options.add_argument(
            "--resume", nargs="?", const="", metavar="ID", help=f"resume a session, by its ID or from {harness.name}'s own list"
        )
        options.add_argument("--app-env", metavar="FILE", help="the bot's App settings file, needed only the first time")
        options.add_argument("--account-names", action="store_true", help=argparse.SUPPRESS)
        options.set_defaults(refuse=options.error)
    given, unknown = parser.parse_known_args()
    if unknown:
        given.refuse(f"unrecognized arguments: {' '.join(unknown)}")
    return given


def main() -> int:
    options = parsed_arguments()
    harness = HARNESSES[options.command]
    try:
        if options.account_names:
            say("\n".join(names_of_one_account(accounts_by_name(harness))))
            return 0
        return started(options)
    except (RefusedError, UnavailableError) as error:
        say(f"Not started: {error}.\nYour own setup is unchanged. To work the old way, start {harness.agent} as you did before.")
        return 1


if __name__ == "__main__":
    sys.exit(main())

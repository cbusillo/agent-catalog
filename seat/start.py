#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "httpx2==2.18.1",
#     "openai-codex==0.179.0",
#     "psutil==7.2.2",
#     "pydantic==2.14.4",
#     "websocat==1.13.0",
# ]
#
# [tool.uv]
# override-dependencies = ["openai-codex-cli-bin ; sys_platform == 'never'"]
# ///
import argparse
import contextlib
import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections import defaultdict
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from openai_codex.client import CodexClient, CodexConfig
from openai_codex.errors import CodexError
from pydantic import RootModel

SEAT: Final = Path(__file__).resolve().parent
sys.path.append(str(SEAT.parent / "skills" / "launch" / "scripts"))

from bot import act_as_the_bot_from_here_on, bot_environment, make_private  # noqa: E402 bot uses the same launch script
from chat import (  # noqa: E402 chat uses the same launch script
    Chat,
    NoChatError,
    chat_of,
    is_approved,
    is_the_chats_server,
    other_plugins,
    sign_of_an_agent,
)
from launch import (  # noqa: E402 the launch skill's own script, found through the line above
    ACCOUNTS,
    CLAUDE_REPOSITORY_FILES_ONLY,
    CODEX_LOGIN,
    CODEX_WORK_SETTINGS,
    CREDENTIAL_OVERRIDES,
    EVIDENCE,
    KEEP,
    OVERALL_DIRECTION,
    PLUGIN,
    PROFILE_VARIABLES,
    PROVIDERS,
    SKILLS,
    STARTED_BY,
    WATCH,
    Account,
    Direction,
    NoPickError,
    RefusedError,
    UnavailableError,
    account_snapshot,
    blocker_command,
    blocker_hooks,
    blockers,
    chosen_by_use_next,
    claude_worker_settings,
    codex_worker_settings,
    directions,
    existing_folder,
    installed_agent,
    instructions_with_the_skill_reminder,
    is_json_object,
    leave_the_environment_uv_made_for_this_script,
    link_codex_login,
    link_skills,
    login_settings,
    plugin_files,
    receipt_problem,
    said_by,
    say,
    seat_entries,
    seat_root,
    skill_reminders,
    told_to_the_worker,
)
from wake import LOOK, Request, loaded_conversations, watch  # noqa: E402 wake uses the same launch script

TOLD_IT_IS_THE_SEAT: Final = (
    "You are the seat: the session Chris talks to, and the Supervisor of the work he asks for.\n"
    "Load the `supervise` skill before your first step, when you are resumed, and again after your conversation is summarized."
)
USUAL_ACCOUNTS: Final = ".config/agent-catalog/accounts.json"
SETTINGS: Final = ".config/agent-catalog/settings.json"
SKILL_ROOTS: Final = {"worktrees": "AGENT_WORKTREE_ROOT", "sessions": "AGENT_SESSION_ROOT", "evidence": EVIDENCE, "keep": KEEP}
EXAMPLE_SETTINGS: Final = json.dumps({key: f"/Users/example/agents/{key}" for key in SKILL_ROOTS}, indent=2)
FULL_PROMPT_ON_RESUME: Final = ("--system-prompt-snapshot", "off")
THE_PERSONS_LOOK: Final = ("statusLine", "theme", "tui", "editorMode", "timeFormat")
THE_PERSONS_WAY_OF_WORKING: Final = ("switchModelsOnFlag", "crossSessionInbound", "voice", "voiceEnabled")
THE_PERSONS_ENVIRONMENT: Final = ("CLAUDE_CODE_DISABLE_ARTIFACT", "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG")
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
CHECK_SECONDS: Final = 60
LOOK_SECONDS: Final = 30
WEBSOCAT_OF_THIS_SCRIPT: Final = shutil.which("websocat") or "websocat"
WARNING: Final = "AGENT_SEAT_WARNING"
REPORT_WARNING: Final = 'if test -s "$AGENT_SEAT_WARNING"; then cat "$AGENT_SEAT_WARNING"; fi'
DIRECTIONS: Final = "AGENT_SEAT_DIRECTIONS"
GIVE_DIRECTIONS: Final = (
    """cat "$AGENT_SEAT_DIRECTIONS" || echo '{"continue":false,"stopReason":"Cannot load directions. Restart the seat."}'"""
)


@dataclass(frozen=True)
class Seat:
    root: Path
    environment: dict[str, str]
    given: list[Direction]
    checkout: Path
    profile: Path
    sign_of_an_agent: str | None
    is_trial: bool


@dataclass(frozen=True)
class Harness:
    agent: str
    name: str
    checked: Callable[[str, Seat], contextlib.AbstractContextManager[list[str]]]
    resume: str
    keeps_sessions_by_login: str = ""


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


def refused_settings(file: Path, problem: str) -> RefusedError:
    return RefusedError(
        f"the settings file {file} {problem}. Write it like this, with your own folders:\n{EXAMPLE_SETTINGS}\n"
        "Each is the absolute path of a folder that is already there"
    )


def what_is_wrong_with_the_folder(key: str, folder: object) -> str | None:
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        return f'has "{key}": {json.dumps(folder)}, which is not an absolute path'
    if not Path(folder).is_dir():
        return f'has "{key}": {json.dumps(folder)}, which is not there: mount its disk, or make the folder yourself'
    return None


def folders_the_person_set() -> dict[str, str]:
    file = Path.home() / SETTINGS
    try:
        found = json.loads(file.read_text())
    except FileNotFoundError as error:
        raise refused_settings(file, "is missing") from error
    except (OSError, ValueError) as error:
        raise refused_settings(file, f"could not be read as JSON ({error})") from error
    if not is_json_object(found):
        raise refused_settings(file, "does not hold a JSON object")
    problems = [
        *(f'has no "{key}"' for key in SKILL_ROOTS if key not in found),
        *(f'has "{key}", which is not a setting' for key in found if key not in SKILL_ROOTS),
        *filter(None, (what_is_wrong_with_the_folder(key, found[key]) for key in SKILL_ROOTS if key in found)),
    ]
    if problems:
        raise refused_settings(file, ", and ".join(problems))
    return {variable: found[key] for key, variable in SKILL_ROOTS.items()}


def say_which_values_of_this_terminal_are_not_used(folders: dict[str, str]) -> None:
    for variable, folder in folders.items():
        if (os.environ.get(variable) or folder) != folder:
            say(f"{variable} is {os.environ[variable]} in this terminal. The session uses {folder}, from ~/{SETTINGS}.")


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


def require_blockers_that_run() -> None:
    for script in blockers():
        said_by(f"the blocker {script.name}", ["/bin/sh", "-c", blocker_command(script)], CHECK_SECONDS, HARMLESS)


def look_hook() -> dict[str, Any]:
    return {"type": "command", "command": f'uv run --script --quiet "{LOOK}"', "timeout": LOOK_SECONDS}


def claude_hooks() -> dict[str, Any]:
    says_which_session_ended = {"type": "command", "command": f'cat > "${{{ENDED}:-/dev/null}}"'}
    reminders = skill_reminders()
    at_each_start_and_after_a_summary = [*reminders["SessionStart"], {"hooks": [look_hook()]}]
    return (
        blocker_hooks()
        | reminders
        | {"SessionStart": at_each_start_and_after_a_summary, "SessionEnd": [{"hooks": [says_which_session_ended]}]}
    )


def told_to_the_seat(given: list[Direction]) -> str:
    return instructions_with_the_skill_reminder(TOLD_IT_IS_THE_SEAT, given)


def kept_of_the_persons(persons: dict[str, Any]) -> dict[str, Any]:
    return {name: persons[name] for name in (*THE_PERSONS_LOOK, *THE_PERSONS_WAY_OF_WORKING) if name in persons}


def kept_of_the_persons_environment(persons: dict[str, Any]) -> dict[str, str]:
    environment = persons.get("env")
    found: dict[str, Any] = environment if is_json_object(environment) else {}
    return {name: str(found[name]) for name in THE_PERSONS_ENVIRONMENT if name in found}


def claude_folder(seat: Seat, chat: Chat | None) -> Path:
    persons = login_settings(seat.profile, "claude", json.loads)
    worker = json.loads(claude_worker_settings(seat.profile))
    environment = kept_of_the_persons_environment(persons) | seat.environment | (chat.environment if chat else {})
    settings = {
        **kept_of_the_persons(persons),
        **worker,
        **NO_SUMMARY_WHILE_IDLE,
        **(chat.settings if chat else {}),
        "env": environment,
        "hooks": claude_hooks(),
    }
    files = plugin_files() | {
        "settings.json": json.dumps(settings, indent=2, ensure_ascii=False) + "\n",
        "DIRECTION.md": told_to_the_seat(seat.given),
    }
    folder = seat.root / "starts" / hashlib.sha256(json.dumps(files).encode()).hexdigest()[:12]
    make_private(folder / ".claude-plugin")
    for name, text in files.items():
        (folder / name).write_text(text)
    link_skills(folder / "skills")
    return folder


def claude_flags(folder: Path, chat: Chat | None) -> list[str]:
    files = ("--settings", str(folder / "settings.json"), "--append-system-prompt-file", str(folder / "DIRECTION.md"))
    chosen = (NO_BROWSER_OF_THE_PERSON, *NOT_ASKING_FOR_PERMISSION)
    return [
        *(chat.flags if chat else CLAUDE_REPOSITORY_FILES_ONLY),
        *chosen,
        *FULL_PROMPT_ON_RESUME,
        *files,
        "--plugin-dir",
        str(folder),
    ]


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


def what_claude_should_not_load(answers: dict[str, Any], checkout: Path, chat: Chat | None) -> list[str]:
    usage = answers["get_context_usage"]
    skills = [skill for skill in usage["skills"]["skillFrontmatter"] if skill["source"] != "built-in"]
    servers = answers["mcp_status"]["mcpServers"]
    return [
        *(f"the MCP server {server['name']}" for server in servers if not (chat and is_the_chats_server(server))),
        *(f"the plugin {name}" for name in (other_plugins(answers["get_settings"]["effective"]) if chat else [])),
        *(f"the instructions {file['path']}" for file in usage["memoryFiles"] if not is_inside(file["path"], checkout)),
        *(f"the skill {skill['name']}" for skill in skills if not is_inside(skill.get("path") or "/", checkout, SKILLS)),
        *(
            f"your own settings ({found['source']})"
            for found in answers["get_settings"]["sources"]
            if found["source"] not in NOT_THE_PERSONS
        ),
    ]


def what_claude_is_missing(answers: dict[str, Any], chat: Chat | None) -> list[str]:
    loaded = {Path(skill.get("path") or "/").resolve() for skill in answers["get_context_usage"]["skills"]["skillFrontmatter"]}
    given = [found["settings"] for found in answers["get_settings"]["sources"] if found["source"] == "flagSettings"]
    servers = answers["mcp_status"]["mcpServers"]
    has_blockers = any(settings.get("hooks") == claude_hooks() for settings in given)
    return [
        *skills_not_in(loaded),
        *([] if has_blockers else ["the blockers and the skill reminder"]),
        *(["the chat's client"] if chat and not any(is_the_chats_server(server) for server in servers) else []),
        *(["the approval of the chat's channel"] if chat and not is_approved(answers["get_settings"]["effective"]) else []),
    ]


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


def checked_flags(claude: str, seat: Seat, chat: Chat | None) -> list[str]:
    flags = claude_flags(claude_folder(seat, chat), chat)
    answers = answers_from_claude(claude, flags)
    require_only_this_catalog(
        "Claude Code", lambda: (what_claude_should_not_load(answers, seat.checkout, chat), what_claude_is_missing(answers, chat))
    )
    return flags


def checked_flags_with(chat: Chat, claude: str, seat: Seat) -> list[str]:
    try:
        return checked_flags(claude, seat, chat)
    except (RefusedError, UnavailableError) as error:
        message = f"Claude Code did not load its client alone and as asked ({error})"
        raise NoChatError(message) from error


def flags_with_the_chat_if_it_can(claude: str, seat: Seat, folder: Path) -> list[str]:
    try:
        chat = chat_of(claude, seat.checkout, folder, seat.sign_of_an_agent, is_trial=seat.is_trial)
        if chat is None:
            return checked_flags(claude, seat, None)
        flags = checked_flags_with(chat, claude, seat)
    except NoChatError as error:
        say(f"Launchplane's chat is not connected: {error}.")
        return checked_flags(claude, seat, None)
    chat.may_connect()
    state = f"is not connected yet: {chat.waits_for}. Its client keeps trying" if chat.waits_for else "takes this seat's key"
    say(f"Launchplane's chat {state}.")
    return flags


@contextlib.contextmanager
def checked_claude(claude: str, seat: Seat) -> Generator[list[str]]:
    with tempfile.TemporaryDirectory(dir=seat.root) as folder:
        yield [claude, *flags_with_the_chat_if_it_can(claude, seat, Path(folder))]


def leave_ctrl_c_to_the_session(_signal: int, _frame: object) -> None:
    pass


def server_of(command: list[str]) -> Request:
    socket = Path(command[2].removeprefix("unix://"))
    return lambda method, params: answers_from_codex(command[0], {method: params}, socket)[method]


def ended_by_the_person(command: list[str], pick: Account | None = None) -> int:
    before = signal.signal(signal.SIGINT, leave_ctrl_c_to_the_session)
    remote = "--remote" in command
    with subprocess.Popen(guarded(command) if remote else command) as session:  # noqa: S603 the agent from the caller's PATH
        unsent = receipt_problem(pick, datetime.now(UTC)) if pick else None
        if remote:
            watch(session, server_of(command), Path(os.environ[WARNING]))
    signal.signal(signal.SIGINT, before)
    if unsent:
        say(f"Context Panel was not told of this start: {unsent}. Use next counts it once it next reads that account.")
    return session.returncode


def codex_home_of(root: Path, login: Path) -> Path:
    return root / "codex" / hashlib.sha256(str(login).encode()).hexdigest()[:12]


def codex_home(root: Path, login: Path) -> Path:
    home = codex_home_of(root, login)
    make_private(home / "skills")
    if not (home / CODEX_LOGIN).is_symlink():
        link_codex_login(home, login)
    link_skills(home / "skills" / PLUGIN)
    return home


def shared_environment(environment: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in environment.items() if name not in (*SKILL_ROOTS.values(), STARTED_BY)}


def codex_home_settings(login: dict[str, Any], environment: dict[str, str]) -> dict[str, Any]:
    return {
        **{key: login.get(key) for key in CODEX_WORK_SETTINGS},
        "features.apps": login["features"]["apps"],
        "skills.config": login.get("skills", {}).get("config", []),
        "hooks.PreToolUse": blocker_hooks()["PreToolUse"],
        "hooks.SessionStart": [
            {
                "hooks": [
                    {"type": "command", "command": GIVE_DIRECTIONS, "additionalContextLimit": 0},
                    look_hook() | {"additionalContextLimit": 0},
                ]
            }
        ],
        "hooks.UserPromptSubmit": [{"hooks": [{"type": "command", "command": REPORT_WARNING}]}],
        "shell_environment_policy.set": shared_environment(environment),
        "check_for_update_on_startup": False,
    }


def answers_from_codex(codex: str, asked: dict[str, dict[str, Any]], socket: Path | None = None) -> dict[str, Any]:
    transport = (WEBSOCAT_OF_THIS_SCRIPT, "-E", "-t", "-B", "16777216", "-", f"ws-c:unix:{socket.resolve()}") if socket else None
    with CodexClient(CodexConfig(codex_bin=codex, client_name=PLUGIN, launch_args_override=transport)) as server:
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


def what_codex_loads(codex: str, socket: Path) -> dict[str, Any]:
    here = str(Path.cwd())
    asked: dict[str, dict[str, Any]] = {
        "config/read": {"cwd": here},
        "hooks/list": {"cwds": [here]},
        "skills/list": {"cwds": [here]},
        "mcpServerStatus/list": {},
        "thread/start": {"cwd": here, "ephemeral": True, "sandbox": SO_CODEX_SAVES_NO_TRUST_IN_THE_FOLDER},
    }
    return answers_from_codex(codex, asked, socket)


def codex_hooks() -> dict[str, str]:
    return {blocker_command(script): script.name for script in blockers()} | {
        look_hook()["command"]: LOOK.name,
        GIVE_DIRECTIONS: "the directions",
        REPORT_WARNING: "wake warnings",
    }


def what_codex_should_not_load(answers: dict[str, Any], checkout: Path) -> list[str]:
    skills = [skill for skill in answers["skills/list"]["data"][0]["skills"] if skill["enabled"] and skill["scope"] != "system"]
    expected = codex_hooks()
    return [
        *(f"the MCP server {server['name']}" for server in answers["mcpServerStatus/list"]["data"]),
        *(f"the instructions {path}" for path in answers["thread/start"]["instructionSources"] if not is_inside(path, checkout)),
        *(f"the skill {skill['name']}" for skill in skills if not is_inside(skill["path"], checkout, SKILLS)),
        *(
            f"the hook {hook['key']}"
            for hook in answers["hooks/list"]["data"][0]["hooks"]
            if not hook["isManaged"] and hook["source"] != "project" and hook.get("command") not in expected
        ),
    ]


def what_codex_is_missing(answers: dict[str, Any], environment: dict[str, str]) -> list[str]:
    skills = answers["skills/list"]["data"][0]["skills"]
    loaded = answers["config/read"]["config"]["shell_environment_policy"]["set"]
    hooks = answers["hooks/list"]["data"][0]["hooks"]
    commands = {hook.get("command") for hook in hooks if hook.get("eventName") == "preToolUse" and hook["matcher"] == "Bash"}
    starts = {
        hook.get("command")
        for hook in hooks
        if hook.get("eventName") == "sessionStart" and not hook["matcher"] and hook["additionalContextLimit"] == 0
    }
    return [
        *skills_not_in({Path(skill["path"]).resolve() for skill in skills if skill["enabled"]}),
        *(f"the blocker {script.name}" for script in blockers() if blocker_command(script) not in commands),
        *([] if shared_environment(environment).items() <= loaded.items() else ["the bot and seat environment"]),
        *(
            []
            if any(hook.get("command") == REPORT_WARNING and hook["eventName"] == "userPromptSubmit" for hook in hooks)
            else ["wake warnings"]
        ),
        *([] if GIVE_DIRECTIONS in starts else ["the directions"]),
        *([] if look_hook()["command"] in starts else ["the SessionStart hook for look.py"]),
    ]


def hooks_codex_skips(answers: dict[str, Any]) -> list[str]:
    hooks = answers["hooks/list"]["data"][0]["hooks"]
    run = {hook.get("command") for hook in hooks if hook["enabled"] and hook["trustStatus"] == "trusted"}
    return [name for command, name in codex_hooks().items() if command not in run]


def let_the_person_trust(command: list[str], skipped: list[str]) -> None:
    say(
        f"Codex runs a hook only once you trust it, and {len(skipped)} of this catalog's are new, changed or turned off.\n"
        "Codex opens now for that alone, and its commands can change no file. Choose 'Trust all and continue', or turn a hook "
        "back on in /hooks, then type /quit.\n"
        "Your session starts after that. It asks again for new or changed hooks, including when this catalog moves."
    )
    ended_by_the_person([*command, *CHANGES_NOTHING])


def guarded(command: list[str]) -> list[str]:
    return [sys.executable, str(SEAT / "child.py"), str(os.getpid()), *command]


@contextlib.contextmanager
def private_server(codex: str, folder: Path) -> Generator[Path]:
    socket = folder / "server"
    command = guarded([codex, "app-server", "--listen", f"unix://{socket}"])
    deadline = time.monotonic() + CHECK_SECONDS
    with subprocess.Popen(  # noqa: S603 the seat's own Codex
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    ) as server:
        try:
            while not socket.is_socket():
                if server.poll() is not None or time.monotonic() >= deadline:
                    problem = "Codex did not open its private socket. Check the installed app server"
                    raise UnavailableError(problem)
                time.sleep(0.05)
            yield socket
        finally:
            server.terminate()


def check_server(codex: str, socket: Path, seat: Seat) -> list[str]:
    answers = what_codex_loads(codex, socket)
    require_only_this_catalog(
        "Codex", lambda: (what_codex_should_not_load(answers, seat.checkout), what_codex_is_missing(answers, seat.environment))
    )
    if said_by("the direction hook", ["/bin/sh", "-c", GIVE_DIRECTIONS], CHECK_SECONDS) != told_to_the_seat(seat.given):
        problem = "the startup hook did not deliver both directions. Restart the seat"
        raise RefusedError(problem)
    return hooks_codex_skips(answers)


@contextlib.contextmanager
def checked_codex(codex: str, seat: Seat) -> Generator[list[str]]:
    login = tomllib.loads(codex_worker_settings(seat.profile))
    home = codex_home(seat.root, seat.profile.resolve())
    os.environ[PROFILE_VARIABLES["codex"]] = str(home)
    profile = f"directions-{hashlib.sha256(seat.given[-1].repository.encode()).hexdigest()[:12]}"
    file = home / f"{profile}.config.toml"
    write_codex_settings(codex, answered_in_the_session(file), codex_home_settings(login, seat.environment))
    if file.exists():
        file.unlink()
    for attempt in range(2):
        with tempfile.TemporaryDirectory(dir=home) as start:
            folder = Path(start)
            os.environ[WARNING] = str(folder / "warning")
            os.environ[WATCH] = str(folder / "watch")
            os.environ[DIRECTIONS] = str(folder / "DIRECTION.md")
            write_for_the_person_only(folder / "DIRECTION.md", told_to_the_seat(seat.given))
            with private_server(codex, folder) as socket:
                skipped = check_server(codex, socket, seat)
                if not skipped:
                    yield [codex, "--remote", f"unix://{socket}"]
                    return
            if attempt:
                message = f"Codex would not run {', '.join(skipped)}, which are not trusted or are turned off"
                raise RefusedError(message)
            let_the_person_trust([codex, NO_SHARED_BACKGROUND_SERVER], skipped)


HARNESSES: Final = {
    "claude-catalog": Harness("claude", "Claude Code", checked_claude, resume="--resume"),
    "codex-catalog": Harness(
        "codex",
        "Codex",
        checked_codex,
        resume="resume",
        keeps_sessions_by_login="Codex keeps the sessions of each login apart, so resume on the account the session began on",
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


def only_conversation_left(command: list[str]) -> str | None:
    try:
        conversations = loaded_conversations(server_of(command))
    except UnavailableError, OSError, KeyError:
        return None
    return conversations[0]["id"] if len(conversations) == 1 and conversations[0]["preview"] else None


def run_to_its_end(command: list[str], login: Login, options: argparse.Namespace) -> int:
    harness = HARNESSES[options.command]
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "ended.json"
        os.environ[ENDED] = str(report)
        exit_code = ended_by_the_person([*command, *resumed(options)], login.pick)
        session = only_conversation_left(command) if "--remote" in command else session_that_ended(report) or options.resume
    again = shlex.join([options.command, "--account", login.name, "--resume", *filter(None, [session])])
    plain = f"{harness.agent} {harness.resume}"
    say(f"To come back, run here: {again}\nA plain {plain} is your own setup, without the bot or this catalog.")
    return exit_code


def started(options: argparse.Namespace) -> int:
    harness = HARNESSES[options.command]
    before_this_start_sets_its_own = sign_of_an_agent()
    checkout = checkout_with_an_origin()
    program = installed_agent(harness.agent)
    folders = folders_the_person_set()
    say_which_values_of_this_terminal_are_not_used(folders)
    login = chosen_login(options, harness)
    say(f"Account: {login.name}. {login.why.removesuffix('.')}.")
    use_only_this_login(harness.agent, login.profile)
    root = seat_root()
    environment = bot_environment(root / "bot", options.app_env) | folders | {STARTED_BY: str(checkout)}
    act_as_the_bot_from_here_on(environment)
    say(f"Checking the bot, the directions and what {harness.name} loads.")
    require_the_bot(environment["GIT_AUTHOR_NAME"])
    given = both_directions()
    require_blockers_that_run()
    seat = Seat(root, environment, given, checkout, login.profile, before_this_start_sets_its_own, options.trial)
    with harness.checked(program, seat) as command:
        say(f"gh and git act as {environment['GIT_AUTHOR_NAME']}.")
        for direction in given:
            say(
                f"The session has the DIRECTION.md of {direction.repository}."
                if direction.text
                else told_to_the_worker(direction).strip()
            )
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
        if harness.agent == "claude":
            options.add_argument("--trial", action="store_true", help="a session an agent starts to try: never counts as Chris's")
        options.set_defaults(refuse=options.error, trial=False)
    given, unknown = parser.parse_known_args()
    if unknown:
        given.refuse(f"unrecognized arguments: {' '.join(unknown)}")
    return given


def main() -> int:
    options = parsed_arguments()
    harness = HARNESSES[options.command]
    leave_the_environment_uv_made_for_this_script()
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

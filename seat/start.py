#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Final

SEAT: Final = Path(__file__).resolve().parent
SKILLS: Final = SEAT.parent / "skills"
sys.path.append(str(SKILLS / "launch" / "scripts"))

from launch import (  # noqa: E402 the launch skill's own script, found through the line above
    CLAUDE_REPOSITORY_FILES_ONLY,
    OVERALL_DIRECTION,
    Direction,
    RefusedError,
    UnavailableError,
    claude_worker_settings,
    directions,
    installed_agent,
    said_by,
    say,
    told_to_the_worker,
)

ROOT: Final = "AGENT_SEAT_ROOT"
PLUGIN: Final = "agent-catalog"
SKILL_ROOTS: Final = {"AGENT_WORKTREE_ROOT": "worktrees", "AGENT_SESSION_ROOT": "sessions"}
FULL_PROMPT_ON_RESUME: Final = ("--system-prompt-snapshot", "off")
NO_BROWSER_OF_THE_PERSON: Final = "--no-chrome"
ANSWER_WITHOUT_A_MODEL: Final = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose")
QUESTIONS: Final = ("get_context_usage", "mcp_status", "get_settings")
NOT_THE_PERSONS: Final = frozenset({"flagSettings", "projectSettings", "policySettings"})
HARMLESS: Final = json.dumps({"tool_name": "Bash", "tool_input": {"command": "true"}})
WHO_AM_I: Final = ("gh", "api", "graphql", "-f", "query={viewer{login}}", "--jq", ".data.viewer.login")
SET_UP_SECONDS: Final = 300
CHECK_SECONDS: Final = 60


def seat_root() -> Path:
    return Path(os.environ.get(ROOT) or Path.home() / ".agent-seat").resolve()


def is_current(settings: Path) -> bool:
    written = settings.stat().st_mtime
    sources = [path for path in SEAT.rglob("*") if path.is_file() and path.suffix != ".pyc" and path.name != Path(__file__).name]
    return f"{SEAT}/" in settings.read_text() and all(source.stat().st_mtime <= written for source in sources)


def set_up(folder: Path, app_env: str) -> None:
    say(f"Setting up the bot's gh and git in {folder}.")
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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


def login_folder() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def session_folder(root: Path, environment: dict[str, str], given: list[Direction]) -> Path:
    settings = json.loads(claude_worker_settings(login_folder())) | {"env": environment, "hooks": blocker_hooks()}
    files = {
        ".claude-plugin/plugin.json": json.dumps({"name": PLUGIN}) + "\n",
        "settings.json": json.dumps(settings, indent=2, ensure_ascii=False) + "\n",
        "DIRECTION.md": "\n".join(map(told_to_the_worker, given)),
    }
    folder = root / "starts" / hashlib.sha256(json.dumps(files).encode()).hexdigest()[:12]
    (folder / ".claude-plugin").mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, text in files.items():
        (folder / name).write_text(text)
    skills = folder / "skills"
    if not skills.is_symlink():
        skills.symlink_to(SKILLS)
    return folder


def session_flags(folder: Path) -> list[str]:
    files = ("--settings", str(folder / "settings.json"), "--append-system-prompt-file", str(folder / "DIRECTION.md"))
    return [*CLAUDE_REPOSITORY_FILES_ONLY, NO_BROWSER_OF_THE_PERSON, *FULL_PROMPT_ON_RESUME, *files, "--plugin-dir", str(folder)]


def answers_from(claude: str, flags: list[str]) -> dict[str, Any]:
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


def what_should_not_load(answers: dict[str, Any], checkout: Path) -> list[str]:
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


def what_is_missing(answers: dict[str, Any]) -> list[str]:
    loaded = {Path(skill.get("path") or "/").resolve() for skill in answers["get_context_usage"]["skills"]["skillFrontmatter"]}
    given = [found["settings"] for found in answers["get_settings"]["sources"] if found["source"] == "flagSettings"]
    has_blockers = any(settings.get("hooks") == blocker_hooks() for settings in given)
    return [
        *(f"the skill {skill.parent.name}" for skill in sorted(SKILLS.glob("*/SKILL.md")) if skill not in loaded),
        *([] if has_blockers else ["the blockers"]),
    ]


def require_only_this_catalog(answers: dict[str, Any], checkout: Path) -> None:
    try:
        foreign, missing = what_should_not_load(answers, checkout), what_is_missing(answers)
    except (KeyError, TypeError) as error:
        message = f"Claude Code's answer about what it loads has no {error} where this check looks, so the session is unchecked"
        raise RefusedError(message) from error
    if foreign:
        message = f"Claude Code would also load {', '.join(foreign)}"
        raise RefusedError(message)
    if missing:
        message = f"Claude Code did not load {', '.join(missing)} from this catalog"
        raise RefusedError(message)


def resumed(options: argparse.Namespace) -> list[str]:
    if options.continue_last:
        return ["--continue"]
    return [] if options.resume is None else ["--resume", *filter(None, [options.resume])]


def leave_ctrl_c_to_claude_code(_signal: int, _frame: object) -> None:
    pass


def started(options: argparse.Namespace) -> int:
    claude = installed_agent("claude")
    checkout = Path(
        said_by("git rev-parse --show-toplevel", ["git", "rev-parse", "--show-toplevel"], CHECK_SECONDS).strip()
    ).resolve()
    root = seat_root()
    environment = seat_environment(root, options.app_env)
    act_as_the_bot_from_here_on(environment)
    say("Checking the bot, the directions and what Claude Code loads.")
    require_the_bot(environment["GIT_AUTHOR_NAME"])
    given = both_directions()
    require_blockers_that_run()
    flags = session_flags(session_folder(root, environment, given))
    require_only_this_catalog(answers_from(claude, flags), checkout)
    say(f"gh and git act as {environment['GIT_AUTHOR_NAME']}.")
    for direction in given:
        say(
            f"The session has the DIRECTION.md of {direction.repository}."
            if direction.text
            else told_to_the_worker(direction).strip()
        )
    say("It loads this catalog's skills and blockers and nothing of your own Claude Code setup.")
    signal.signal(signal.SIGINT, leave_ctrl_c_to_claude_code)
    ended = subprocess.run([claude, *flags, *resumed(options)], check=False)  # noqa: S603 claude from the caller's PATH
    say(f"To resume on this catalog, run here: {SEAT / 'start.py'} --resume\nA plain claude --resume brings back your own setup.")
    return ended.returncode


def parsed_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Start a Claude Code session here that acts as the bot and loads this catalog instead of your own setup."
    )
    resuming = parser.add_mutually_exclusive_group()
    resuming.add_argument(
        "--resume", nargs="?", const="", metavar="SESSION", help="resume a session, by its id or from Claude Code's list"
    )
    resuming.add_argument("--continue", action="store_true", dest="continue_last", help="resume this checkout's latest session")
    parser.add_argument("--app-env", metavar="FILE", help="the bot's App settings file, needed only the first time")
    return parser.parse_args()


def main() -> int:
    try:
        return started(parsed_arguments())
    except (RefusedError, UnavailableError) as error:
        say(f"Not started: {error}.\nYour own setup is unchanged. To work the old way, start claude as you did before.")
        return 1


if __name__ == "__main__":
    sys.exit(main())

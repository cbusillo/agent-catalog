import hashlib
import http.server
import json
import os
import pty
import re
import runpy
import select
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from unittest.mock import Mock

import psutil
import pytest

CATALOG: Final = Path(__file__).resolve().parents[1]
LOOK_MAY_TAKE_SECONDS: Final = 30
START: Final = CATALOG / "seat" / "start.py"
SHELL_PART: Final = CATALOG / "seat" / "catalog.zsh"
BOT: Final = "seat-app[bot]"
SKILLS: Final = {path.parent.name for path in (CATALOG / "skills").glob("*/SKILL.md")}
USING_SKILLS: Final = (CATALOG / "seat" / "using-skills.md").read_text()
BLOCKERS: Final = {str(path) for path in (CATALOG / "skills").glob("*/scripts/refuse-*.py")}
LOADS_SUPERVISE: Final = (
    "Load the `supervise` skill before your first step, when you are resumed, and again after your conversation is summarized."
)
OVERALL: Final = "The overall direction, told whole."
OWN: Final = "The project's own direction, told whole."
SESSIONS_OWN_EXIT: Final = 3
SCREEN_SECONDS: Final = 20
UV: Final = f"""\
#!/bin/sh
case "$4" in */start.py) shift 3; exec {sys.executable} "$@";; esac
echo "$1" >> "$STATE/uv"
if [ "$1" = tool ]; then mkdir -p "$UV_TOOL_BIN_DIR" && cp "$STAND_INS/bots-gh" "$UV_TOOL_BIN_DIR/gh"; exit; fi
[ -z "$BLOCKER_PROBLEM" ] || {{ echo "$BLOCKER_PROBLEM" >&2; exit 2; }}
"""
BOTS_GH: Final = f"""\
#!/bin/sh
case "$*" in
  *viewer*) if [ -f "$STATE/another-login" ]; then cat "$STATE/another-login"; else echo '{BOT}'; fi;;
  "api users/"*) echo 7;;
  "repo view "*) echo example/project;;
  *"name=direction "*) [ -f "$STATE/overall" ] || {{ echo "HTTP 404" >&2; exit 1; }}; cat "$STATE/overall";;
  *"name=project "*) cat "$STATE/own";;
esac
"""
CONTEXT_PANEL: Final = """\
#!/bin/sh
echo "$1" >> "$STATE/panel-calls"
case "$1" in
  --account-snapshot) cat "$STATE/snapshot.json";;
  --record-launch)
    cat >> "$STATE/receipts"; echo >> "$STATE/receipts"
    [ -z "$RECEIPT_PROBLEM" ] || { echo "$RECEIPT_PROBLEM" >&2; exit 1; };;
esac
"""
CREDENTIALS: Final = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")
CLAUDE: Final = f"""\
#!{sys.executable}
import json, os, signal, shutil, subprocess, sys
from pathlib import Path

words, state = sys.argv[1:], Path(os.environ["STATE"])
given = {{word: words[at + 1] for at, word in enumerate(words[:-1]) if word.startswith("--")}}
if words[:2] == ["plugin", "list"]:
    folder = state.parent / "plugin"
    found = {{"id": "dui@discord-blue", "installPath": "/an/old/copy", "readFromFolder": str(folder)}}
    print(json.dumps([found] if folder.is_dir() else []))
    sys.exit()
settings = json.loads(Path(given["--settings"]).read_text())
chat_settings = [Path(file) for file in [settings["env"].get("DISCORD_BLUE_CHANNEL_CONFIG")] if file]
if "-p" not in words:
    seen = {{
        "words": words, "settings": settings, "gh": shutil.which("gh"), "author": os.environ["GIT_AUTHOR_NAME"],
        "prompt": Path(given["--append-system-prompt-file"]).read_text(), "login": os.environ["CLAUDE_CONFIG_DIR"],
        "credentials": [name for name in {CREDENTIALS} if name in os.environ], "environment": dict(os.environ),
        "chat": [file.read_text() for file in chat_settings],
    }}
    (state / "session.json").write_text(json.dumps(seen))
    for ended in json.loads(os.environ.get("ENDED_SESSIONS", "[]")):
        for hook in settings["hooks"]["SessionEnd"][0]["hooks"]:
            subprocess.run(hook["command"], shell=True, input=json.dumps(ended), text=True, check=True)
    if "CTRL_C" in os.environ:
        os.kill(os.getppid(), signal.SIGINT)
    print("claude --resume 1234", flush=True)
    sys.exit({SESSIONS_OWN_EXIT})
skills = [
    {{"name": f"agent-catalog:{{path.parent.name}}", "source": "plugin", "path": str(path)}}
    for path in Path(given["--plugin-dir"]).glob("skills/*/SKILL.md")
]
BUILT_IN = {{"name": "simplify", "source": "built-in"}}
persons = [] if given.get("--setting-sources") == "project" else [{{"source": "userSettings", "settings": {{}}}}]
servers = [] if "--strict-mcp-config" in words else [{{"name": "claude.ai GitHub", "config": {{}}}}]
if settings.get("enabledPlugins") == {{"dui@discord-blue": True}} and "--strict-mcp-config" not in words:
    config = {{"command": "discord-blue-claude-channel", "args": []}}
    allowed = settings["allowedMcpServers"] == [{{"serverCommand": [config["command"]]}}]
    is_alone = allowed and settings["disableClaudeAiConnectors"] and settings["enableAllProjectMcpServers"]
    servers = [*([] if is_alone else servers), {{"name": "plugin:dui:dui", "source": "plugin", "config": config}}]
approval = {{"channelsEnabled": True, "allowedChannelPlugins": [{{"plugin": "dui", "marketplace": "discord-blue"}}]}}
effective = settings | approval
if any(file.exists() for file in chat_settings):
    (state / "could-connect-during-the-check").touch()
answers = {{
    "get_context_usage": {{"memoryFiles": [], "skills": {{"skillFrontmatter": [BUILT_IN, *skills]}}}},
    "mcp_status": {{"mcpServers": servers}},
    "get_settings": {{"sources": [{{"source": "flagSettings", "settings": settings}}, *persons], "effective": effective}},
}}
exec(os.environ.get("CLAUDE_ALSO", ""))
for line in sys.stdin:
    asked = json.loads(line)
    response = {{"request_id": asked["request_id"], "response": answers[asked["request"]["subtype"]]}}
    print(json.dumps({{"type": "control_response", "response": response}}))
"""


CODEX: Final = f"""\
#!{sys.executable}
import json, os, shutil, sys, tomllib
from pathlib import Path

words, state, home = sys.argv[1:], Path(os.environ["STATE"]), Path(os.environ["CODEX_HOME"])
written = home / "written.json"
config = json.loads(written.read_text()) if written.is_file() else {{}}
if "--listen" in words and words[-1].startswith("unix://"):
    import socket, time
    address = Path(words[-1].removeprefix("unix://"))
    os.chdir(address.parent)
    server = socket.socket(socket.AF_UNIX)
    server.bind(address.name)
    (state / "seat").write_text(os.environ["AGENT_SEAT"])
    (state / "server-environment").write_text(json.dumps(dict(os.environ)))
    time.sleep(60)
    sys.exit()
bridge = Path(sys.argv[0]).name == "websocat"
if bridge:
    endpoint = Path(words[-1].removeprefix("ws-c:unix:"))
    assert endpoint.is_socket()
    (state / "checked").write_text(str(endpoint))
trusted = home / "trusted.json"
hooks = [hook for key, groups in config.items() if key.startswith("hooks.") for group in groups for hook in group["hooks"]]
if not bridge and "app-server" not in words:
    if "--sandbox" in words:
        (state / "trust-windows").open("a").write(" ".join(words[-4:]) + "\\n")
        if "TRUSTS" in os.environ:
            trusted.write_text(json.dumps(hooks))
        sys.exit()
    seen = {{"words": words, "config": config, "home": str(home), "gh": shutil.which("gh"), "author": os.environ["GIT_AUTHOR_NAME"]}}
    seen |= {{"credentials": [name for name in {CREDENTIALS} if name in os.environ]}}
    seen |= {{"environment": dict(os.environ)}}
    assert words[:2] == ["--remote", "unix://" + (state / "checked").read_text()]
    directions = Path(os.environ["AGENT_SEAT_DIRECTIONS"])
    seen |= {{"developer_instructions": directions.read_text(), "readable_by": oct(directions.stat().st_mode)[-3:]}}
    if "LAUNCH_SCRIPTS" in os.environ:
        import time
        sys.path.append(os.environ["LAUNCH_SCRIPTS"])
        import launch
        deadline = time.monotonic() + 10
        watch = Path(os.environ[launch.WATCH])
        while not (locked := launch.is_locked(watch)) and time.monotonic() < deadline:
            time.sleep(0.05)
        seen |= {{"watch": str(watch), "locked": locked}}
    (state / "session.json").write_text(json.dumps(seen))
    print("codex resume 1234", flush=True)
    sys.exit({SESSIONS_OWN_EXIT})
approved = json.loads(trusted.read_text()) if trusted.is_file() else []
off = [skill["path"] for skill in config.get("skills.config", [])]
skills = [
    {{"name": path.parent.name, "path": str(path.resolve()), "enabled": str(path) not in off, "scope": "user"}}
    for folder in (home / "skills", Path.home() / ".agents" / "skills")
    for path in folder.glob("**/SKILL.md", recurse_symlinks=True)
]
BUILT_IN = {{"name": "imagegen", "path": str(home / "skills/.system/imagegen/SKILL.md"), "enabled": True, "scope": "system"}}
listed = [
    {{"key": str(at), "command": hook["command"], "source": "user", "isManaged": False, "enabled": True,
     "eventName": "userPromptSubmit" if "AGENT_SEAT_WARNING" in hook["command"] else (
         "sessionStart" if "additionalContextLimit" in hook else "preToolUse"),
     "matcher": None if "additionalContextLimit" in hook else "Bash", "additionalContextLimit": hook.get("additionalContextLimit"),
     "trustStatus": "trusted" if hook in approved else "untrusted"}}
    for at, hook in enumerate(hooks)
]
answers = {{
    "initialize": {{}},
    "config/batchWrite": {{}},
    "config/read": {{"config": {{"shell_environment_policy": {{"set": config.get("shell_environment_policy.set", {{}})}}}}}},
    "hooks/list": {{"data": [{{"hooks": listed}}]}},
    "skills/list": {{"data": [{{"skills": [BUILT_IN, *skills]}}]}},
    "mcpServerStatus/list": {{"data": [] if config.get("features.apps") is False else [{{"name": "codex_apps"}}]}},
    "thread/start": {{"instructionSources": []}},
    "thread/loaded/list": {{"data": ["1234"]}},
    "thread/read": {{
        "thread": {{"id": "1234", "ephemeral": False, "parentThreadId": None, "threadSource": "user", "preview": "Said."}}
    }},
}}
exec(os.environ.get("CODEX_ALSO", ""))
for line in sys.stdin:
    asked = json.loads(line)
    given = asked.get("params") or {{}}
    if asked["method"] == "config/batchWrite":
        for edit in given["edits"]:
            kept = config.get(edit["keyPath"]) if edit["mergeStrategy"] == "upsert" else None
            config[edit["keyPath"]] = kept | edit["value"] if isinstance(kept, dict) else edit["value"]
        written.write_text(json.dumps(config))
    if asked["method"] not in ("config/batchWrite", "initialize", "initialized"):
        assert bridge
    if asked["method"] == "thread/start" and given["sandbox"] != "read-only":
        (state / "folder-trusted-unasked").touch()
    if "id" in asked:
        print(json.dumps({{"id": asked["id"], "result": answers[asked["method"]]}}), flush=True)
"""


A_FOREIGN_SKILL: Final = """
skills = answers["get_context_usage"]["skills"]["skillFrontmatter"]
skills.append({"name": "old:github", "source": "plugin", "path": "/old/SKILL.md"})
"""


ACCOUNTS: Final = {
    "claude-work": ("anthropic", "claude-logins/work"),
    "claude-spare": ("anthropic", "claude-logins/spare@example.invalid"),
    "codex-main": ("openai", "codex-logins/main@example.invalid"),
    "codex-spare": ("openai", "codex-logins/spare"),
}
FOLDERS: Final = {
    "worktrees": "AGENT_WORKTREE_ROOT",
    "sessions": "AGENT_SESSION_ROOT",
    "evidence": "AGENT_EVIDENCE_ROOT",
    "keep": "AGENT_KEEP_ROOT",
}
WHY: Final = "it has 91% of its weekly quota left."


CODEX_LOGINS_SETTINGS: Final = """\
model = "the-logins-model"
sandbox_mode = "workspace-write"
[mcp_servers.old]
command = "old"
"""


@dataclass(frozen=True)
class Desk:
    folder: Path
    place: str = "checkout"

    @property
    def checkout(self) -> Path:
        return self.folder / self.place

    @property
    def login(self) -> Path:
        return self.folder / "claude-logins/work"

    @property
    def codex_login(self) -> Path:
        return self.folder / "codex-logins/main@example.invalid"

    @property
    def state(self) -> Path:
        return self.folder / "state"

    @property
    def account_file(self) -> Path:
        return self.folder / "home/.config/agent-catalog/accounts.json"

    @property
    def settings_file(self) -> Path:
        return self.folder / "home/.config/agent-catalog/settings.json"

    def folders(self) -> dict[str, str]:
        return {key: str(self.folder / "disk" / key) for key in FOLDERS}

    def environment(self) -> dict[str, str]:
        return {
            "PATH": f"{self.folder / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.folder / "home"),
            "CLAUDE_CONFIG_DIR": str(self.folder / "the-terminals-own-login"),
            "CODEX_HOME": str(self.folder / "the-terminals-own-login"),
            "CONTEXT_PANEL": str(self.folder / "bin" / "context-panel"),
            "STATE": str(self.state),
            "STAND_INS": str(self.folder / "bin"),
        }

    def run(
        self, command: str, *options: str, inside: str = ".", typed: str = "", **changed: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 the catalog's own script, with stand-ins for uv, gh, Context Panel and claude
            [sys.executable, str(START), command, *options],
            cwd=self.checkout / inside,
            env=self.environment() | changed,
            input=typed,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def start(self, *options: str, inside: str = ".", typed: str = "", **changed: str) -> subprocess.CompletedProcess[str]:
        return self.run("claude-catalog", *options, inside=inside, typed=typed, **changed)

    def start_codex(self, *options: str, typed: str = "", **changed: str) -> subprocess.CompletedProcess[str]:
        return self.run("codex-catalog", *options, typed=typed, **changed)

    def first_start(self, *options: str, typed: str = "", **changed: str) -> subprocess.CompletedProcess[str]:
        return self.start("--app-env", str(self.folder / "app.env"), *options, typed=typed, **changed)

    def first_codex_start(self, *options: str, typed: str = "", **changed: str) -> subprocess.CompletedProcess[str]:
        return self.start_codex("--app-env", str(self.folder / "app.env"), *options, typed=typed, **{"TRUSTS": "yes"} | changed)

    def write_accounts(self, accounts: dict[str, tuple[str, str]]) -> None:
        entries = [
            {"provider": provider, "configurationID": account, "profile": str(self.folder / folder)}
            for account, (provider, folder) in accounts.items()
        ]
        self.account_file.parent.mkdir(parents=True, exist_ok=True)
        self.account_file.write_text(json.dumps(entries))
        self.account_file.chmod(0o600)

    def panel_calls(self) -> list[str]:
        calls = self.state / "panel-calls"
        return calls.read_text().split() if calls.is_file() else []

    def receipts(self) -> list[dict[str, Any]]:
        sent = self.state / "receipts"
        return [json.loads(line) for line in sent.read_text().splitlines()] if sent.is_file() else []

    def show_repository(self, name: str) -> None:
        gh = self.folder / "home" / ".agent-seat" / "bot" / "bin" / "gh"
        gh.write_text(gh.read_text().replace("example/project", name).replace("name=project ", f"name={name.split('/')[1]} "))

    def session(self) -> dict[str, Any]:
        session: dict[str, Any] = json.loads((self.state / "session.json").read_text())
        return session

    def times_set_up(self) -> int:
        return (self.state / "uv").read_text().split().count("tool")

    def times_asked_for_trust(self) -> int:
        asked = self.state / "trust-windows"
        return len(asked.read_text().splitlines()) if asked.is_file() else 0

    def is_refused(self, done: subprocess.CompletedProcess[str], harness: str = "claude") -> bool:
        names_the_old_way = f"Your own setup is unchanged. To work the old way, start {harness} as you did before." in done.stdout
        return done.returncode == 1 and names_the_old_way and not (self.state / "session.json").exists()


def furnished_desk(tmp_path: Path) -> Desk:
    desk = Desk(tmp_path.resolve())
    for folder in ("bin", "home/.agents/skills/old", "state", "checkout/inner", *(folder for _, folder in ACCOUNTS.values())):
        (desk.folder / folder).mkdir(parents=True)
    for name, text in {
        "uv": UV,
        "bots-gh": BOTS_GH,
        "claude": CLAUDE,
        "codex": CODEX,
        "websocat": CODEX,
        "context-panel": CONTEXT_PANEL,
    }.items():
        (desk.folder / "bin" / name).write_text(text)
        (desk.folder / "bin" / name).chmod(0o700)
    git = shutil.which("git") or "git"
    for arguments in (["init", "-q"], ["remote", "add", "origin", "https://github.com/example/project.git"]):
        subprocess.run([git, "-C", str(desk.checkout), *arguments], check=True)  # noqa: S603 git from the caller's PATH
    (desk.state / "overall").write_text(OVERALL)
    (desk.state / "own").write_text(OWN)
    desk.write_accounts(ACCOUNTS)
    desk.settings_file.write_text(json.dumps(desk.folders()))
    for folder in desk.folders().values():
        Path(folder).mkdir(parents=True)
    rows = [
        {"id": f"id-{account}", "provider": provider, "configurationID": account, "label": account}
        for account, (provider, _) in ACCOUNTS.items()
    ]
    picks = [{"provider": rows[at]["provider"], "accountID": rows[at]["id"], "reason": WHY} for at in (0, 2)]
    answers = {"useNext": picks, "providersByRoom": []}
    snapshot = {"schemaVersion": 1, "savedAt": datetime.now(UTC).isoformat(), "accounts": rows, "answers": answers}
    (desk.state / "snapshot.json").write_text(json.dumps(snapshot))
    limits = {"deny": ["Bash(ssh *)"], "defaultMode": "bypassPermissions"}
    persons = {
        "permissions": limits,
        "skipDangerousModePermissionPrompt": True,
        "enabledPlugins": {"old@old": True},
        "statusLine": {"type": "command", "command": "a-line"},
        "theme": "dark",
        "idleCompaction": True,
    }
    (desk.login / "settings.json").write_text(json.dumps(persons))
    (desk.folder / "home/.agents/skills/old/SKILL.md").write_text("The person's own skill.")
    (desk.codex_login / "auth.json").write_text("{}")
    (desk.codex_login / "AGENTS.md").write_text("The person's own rules.")
    (desk.codex_login / "config.toml").write_text(CODEX_LOGINS_SETTINGS)
    return desk


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return furnished_desk(tmp_path)


def printed_by(command: str) -> str:
    shell = ["/bin/sh", "-c", command]
    return subprocess.run(shell, capture_output=True, text=True, check=True).stdout  # noqa: S603 a hook of this catalog


def files_under(*folders: Path) -> dict[str, bytes]:
    return {str(file): file.read_bytes() for folder in folders for file in folder.rglob("*") if file.is_file()}


def test_a_session_is_told_it_is_the_seat_and_acts_as_the_bot_with_both_directions_every_blocker_and_only_its_logins_limits_and_look(
    desk: Desk,
) -> None:
    done = desk.first_start()

    session = desk.session()
    settings = session["settings"]
    hooks = settings["hooks"]["PreToolUse"][0]["hooks"]
    assert session["gh"] == str(desk.folder / "home" / ".agent-seat" / "bot" / "bin" / "gh")
    assert (session["author"], settings["env"]["GIT_AUTHOR_NAME"]) == (BOT, BOT)
    assert session["prompt"].startswith("You are the seat:")
    assert "as Chris only on a command he asked for or approved" in session["prompt"]
    assert OVERALL in session["prompt"]
    assert OWN in session["prompt"]
    assert {hook["command"].split('"')[1] for hook in hooks} == BLOCKERS
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert settings["permissions"]["deny"] == ["Bash(ssh *)"]
    assert settings["skipDangerousModePermissionPrompt"] is True
    assert (settings["statusLine"]["command"], settings["theme"]) == ("a-line", "dark")
    assert settings["idleCompaction"] is False
    assert "enabledPlugins" not in settings
    assert done.returncode == SESSIONS_OWN_EXIT


def test_a_session_is_told_which_skill_owns_each_step_at_the_start_after_a_summary_and_with_each_prompt(desk: Desk) -> None:
    desk.first_start()

    session = desk.session()
    hooks = session["settings"]["hooks"]
    summarized, prompted = hooks["SessionStart"][0], hooks["UserPromptSubmit"][0]
    assert USING_SKILLS in session["prompt"]
    assert summarized["matcher"] == "compact"
    assert printed_by(summarized["hooks"][0]["command"]) == USING_SKILLS
    assert "load it before acting" in printed_by(prompted["hooks"][0]["command"])


def test_a_seat_in_either_harness_is_told_to_load_supervise_at_its_start_and_after_a_summary(desk: Desk) -> None:
    desk.first_start()
    claude = desk.session()["prompt"]
    desk.first_codex_start()
    codex = desk.session()["developer_instructions"]

    for told in (claude, codex):
        assert LOADS_SUPERVISE in told.split("\n", 2)[1]
        assert "| As the seat, never as a builder: start or resume a session, or go on after a summary | `supervise` |" in told


def start_or_resume(desk: Desk, harness: str, *resuming: str, **changed: str) -> subprocess.CompletedProcess[str]:
    if not resuming:
        return desk.first_start(**changed) if harness == "claude" else desk.first_codex_start(**changed)
    return desk.run(f"{harness}-catalog", "--account", "work" if harness == "claude" else "main", *resuming, **changed)


def folders_given_to_the_seat(desk: Desk, harness: str) -> tuple[dict[str, str], str]:
    session = desk.session()
    environment = session["settings"]["env"] if harness == "claude" else session["environment"]
    told = session["prompt" if harness == "claude" else "developer_instructions"]
    return {key: environment[variable] for key, variable in FOLDERS.items()}, told


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_start_and_a_resume_each_give_the_folders_the_settings_file_names_then(desk: Desk, harness: str) -> None:
    start_or_resume(desk, harness)
    first, told = folders_given_to_the_seat(desk, harness)
    moved = desk.folders() | {"keep": str(desk.folder / "disk")}
    desk.settings_file.write_text(json.dumps(moved))
    start_or_resume(desk, harness, "--resume", "1234")
    resumed, told_again = folders_given_to_the_seat(desk, harness)

    assert (first, resumed) == (desk.folders(), moved)
    assert f"AGENT_EVIDENCE_ROOT is `{first['evidence']}`" in told
    assert f"AGENT_KEEP_ROOT is `{first['keep']}`" in told
    assert f"AGENT_KEEP_ROOT is `{moved['keep']}`" in told_again


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_value_left_in_the_terminal_loses_to_the_settings_file_and_the_start_says_so(desk: Desk, harness: str) -> None:
    done = start_or_resume(desk, harness, AGENT_KEEP_ROOT="/example/left", AGENT_WORKTREE_ROOT=desk.folders()["worktrees"])

    keep = desk.folders()["keep"]
    said = f"AGENT_KEEP_ROOT is /example/left in this terminal. The session uses {keep}, from ~/.config/agent-catalog/settings.json."
    assert folders_given_to_the_seat(desk, harness)[0] == desk.folders()
    assert said in done.stdout
    assert "AGENT_WORKTREE_ROOT" not in done.stdout


LEFT_OUT: Final = "left out"


def written_to_the_settings_file(desk: Desk, changed: dict[str, str | None]) -> str:
    return json.dumps({key: folder for key, folder in (desk.folders() | changed).items() if folder != LEFT_OUT})


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize(
    ("written", "said"),
    [
        (None, "is missing"),
        ("{", "could not be read as JSON"),
        ("[]", "does not hold a JSON object"),
        ({"keep": LEFT_OUT}, 'has no "keep"'),
        ({"kept": "/example"}, 'has "kept", which is not a setting'),
        ({"keep": "~/keep"}, 'has "keep": "~/keep", which is not an absolute path'),
        ({"keep": None}, 'has "keep": null, which is not an absolute path'),
    ],
)
def test_a_wrong_settings_file_stops_the_start_before_anything_is_made_and_shows_one_to_paste(
    desk: Desk, harness: str, written: str | dict[str, str | None] | None, said: str
) -> None:
    desk.settings_file.unlink()
    if written is not None:
        text = written if isinstance(written, str) else written_to_the_settings_file(desk, written)
        desk.settings_file.write_text(text)
    before = files_under(desk.folder)

    done = start_or_resume(desk, harness, AGENT_KEEP_ROOT="/example/left")

    example = done.stdout[done.stdout.index("folders:\n{") + len("folders:\n") : done.stdout.index("\n}") + 2]
    assert desk.is_refused(done, harness)
    assert f"the settings file {desk.settings_file} {said}" in done.stdout
    assert list(json.loads(example)) == list(FOLDERS)
    assert files_under(desk.folder) == before
    assert not (desk.folder / "home/.agent-seat").exists()


def test_a_folder_on_a_disk_that_is_not_mounted_stops_the_start_and_its_mount_point_is_not_made(desk: Desk) -> None:
    disk = desk.folder / "unmounted"
    desk.settings_file.write_text(written_to_the_settings_file(desk, {"keep": str(disk / "keep")}))

    done = desk.first_start()

    assert desk.is_refused(done)
    assert f'has "keep": "{disk / "keep"}", which is not there: mount its disk' in done.stdout
    assert not disk.exists()


def test_a_claude_seat_looks_at_every_start_resume_and_summary_without_being_asked_and_cannot_be_held_up_for_long(
    desk: Desk,
) -> None:
    desk.first_start()

    looks = desk.session()["settings"]["hooks"]["SessionStart"][1]
    assert "matcher" not in looks
    assert looks["hooks"][0]["command"].split('"')[1] == str(CATALOG / "skills" / "launch" / "scripts" / "look.py")
    assert looks["hooks"][0]["timeout"] == LOOK_MAY_TAKE_SECONDS


def test_a_seats_launcher_is_told_which_checkout_the_seat_works_in(desk: Desk) -> None:
    desk.first_start()

    assert desk.session()["settings"]["env"]["AGENT_SEAT"] == str(desk.checkout.resolve())


def test_a_scheduled_check_with_nothing_to_act_on_is_told_it_needs_no_skill_so_a_quiet_one_reloads_none() -> None:
    assert "A scheduled check that finds nothing to act on needs no skill" in USING_SKILLS
    assert "Any step it takes beyond reading does." in USING_SKILLS


def test_a_claude_seat_keeps_the_persons_model_switch_messages_and_voice_and_only_two_of_their_variables(desk: Desk) -> None:
    kept = {"switchModelsOnFlag": False, "crossSessionInbound": "accept", "voice": {"mode": "hold"}, "voiceEnabled": True}
    variables = {"CLAUDE_CODE_DISABLE_ARTIFACT": "1", "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"}
    others = {"A_VARIABLE_OF_THE_PERSONS": "x", "GIT_AUTHOR_NAME": "the person"}
    persons = json.loads((desk.login / "settings.json").read_text())
    (desk.login / "settings.json").write_text(json.dumps(persons | kept | {"env": variables | others}))

    desk.first_start()

    settings = desk.session()["settings"]
    assert {name: settings[name] for name in kept} == kept
    assert {name: settings["env"][name] for name in variables} == variables
    assert "A_VARIABLE_OF_THE_PERSONS" not in settings["env"]
    assert settings["env"]["GIT_AUTHOR_NAME"] == BOT


def test_no_skill_is_missing_from_the_table_of_steps_a_seat_is_told() -> None:
    assert set(re.findall(r"\| `([a-z-]+)` \|$", USING_SKILLS, re.MULTILINE)) == set(SKILLS)


def test_a_session_cannot_use_the_persons_signed_in_browser_which_the_check_cannot_see(desk: Desk) -> None:
    desk.first_start()

    assert "--no-chrome" in desk.session()["words"]


def test_a_start_writes_nothing_into_the_checkout_or_the_login(desk: Desk) -> None:
    before = files_under(desk.checkout, desk.login)

    desk.first_start()

    assert files_under(desk.checkout, desk.login) == before


@pytest.mark.parametrize(
    ("also", "named"),
    [
        ("answers['mcp_status']['mcpServers'].append({'name': 'claude.ai GitHub'})", "the MCP server claude.ai GitHub"),
        ("answers['get_context_usage']['memoryFiles'].append({'path': '/old/CLAUDE.md'})", "the instructions /old/CLAUDE.md"),
        (A_FOREIGN_SKILL, "the skill old:github"),
        (
            "answers['get_settings']['sources'].append({'source': 'userSettings', 'settings': {}})",
            "your own settings (userSettings)",
        ),
    ],
)
def test_anything_of_the_persons_old_setup_stops_the_start_and_is_named(desk: Desk, also: str, named: str) -> None:
    done = desk.first_start(CLAUDE_ALSO=also)

    assert desk.is_refused(done)
    assert f"Claude Code would also load {named}." in done.stdout


def test_a_skill_claude_code_did_not_load_stops_the_start(desk: Desk) -> None:
    lost = "found = answers['get_context_usage']['skills']; found['skillFrontmatter'] = found['skillFrontmatter'][:1]"

    done = desk.first_start(CLAUDE_ALSO=lost)

    assert desk.is_refused(done)
    assert all(f"the skill {name}" in done.stdout for name in SKILLS)


def test_blockers_claude_code_silently_dropped_from_the_settings_stop_the_start(desk: Desk) -> None:
    done = desk.first_start(CLAUDE_ALSO="del settings['hooks']")

    assert desk.is_refused(done)
    assert "did not load the blockers" in done.stdout


def test_a_blocker_that_cannot_run_stops_the_start_because_it_would_block_nothing(desk: Desk) -> None:
    done = desk.first_start(BLOCKER_PROBLEM="no network for its parser")

    assert desk.is_refused(done)
    assert "the blocker refuse-" in done.stdout
    assert "no network for its parser" in done.stdout


def test_an_answer_the_check_cannot_read_leaves_the_session_unchecked_and_unstarted(desk: Desk) -> None:
    done = desk.first_start(CLAUDE_ALSO="del answers['get_context_usage']['memoryFiles']")

    assert desk.is_refused(done)
    assert "'memoryFiles'" in done.stdout


def test_the_repositorys_own_instructions_are_not_the_persons_when_started_in_a_folder_inside_it(desk: Desk) -> None:
    desk.first_start()
    own = f"answers['get_context_usage']['memoryFiles'].append({{'path': {str(desk.checkout / 'CLAUDE.md')!r}}})"

    done = desk.start(inside="inner", CLAUDE_ALSO=own)

    assert done.returncode == SESSIONS_OWN_EXIT, done.stdout


def test_a_gh_that_acts_as_anyone_but_the_bot_stops_the_start(desk: Desk) -> None:
    desk.first_start()
    (desk.state / "session.json").unlink()
    (desk.state / "another-login").write_text("pat-example")

    done = desk.start()

    assert desk.is_refused(done)
    assert f"gh acts as pat-example, not as {BOT}" in done.stdout


@pytest.mark.parametrize("overall", [None, ""])
def test_a_missing_overall_direction_stops_the_start_and_is_named(desk: Desk, overall: str | None) -> None:
    (desk.state / "overall").unlink()
    if overall is not None:
        (desk.state / "overall").write_text(overall)

    done = desk.first_start()

    assert desk.is_refused(done)
    assert "the DIRECTION.md of cbusillo/direction could not be read as the bot" in done.stdout


def test_a_repository_without_a_direction_starts_and_says_so(desk: Desk) -> None:
    (desk.state / "own").write_text("")

    done = desk.first_start()

    assert "example/project has no DIRECTION.md." in done.stdout
    assert "example/project has no DIRECTION.md." in desk.session()["prompt"]


def test_the_first_start_asks_only_for_the_apps_file_and_later_ones_for_nothing(desk: Desk) -> None:
    asked = desk.start()
    assert desk.is_refused(asked)
    assert "Run claude-catalog or codex-catalog once with --app-env FILE" in asked.stdout

    desk.first_start()
    later = desk.start()

    assert later.returncode == SESSIONS_OWN_EXIT
    assert desk.times_set_up() == 1


def test_a_catalog_changed_since_the_set_up_sets_the_bot_up_again_without_asking(desk: Desk) -> None:
    desk.first_start()
    before = desk.times_set_up()
    os.utime(desk.folder / "home" / ".agent-seat" / "bot" / "claude.json", (1, 1))

    later = desk.start()

    assert later.returncode == SESSIONS_OWN_EXIT
    assert desk.times_set_up() == before + 1


@pytest.mark.parametrize("resuming", [("--resume",), ("--resume", "1234")])
def test_a_resumed_session_gets_the_same_flags_and_todays_direction_not_the_recorded_one(
    desk: Desk, resuming: tuple[str, ...]
) -> None:
    desk.first_start()
    first = desk.session()
    (desk.state / "own").write_text("The project's newer direction.")

    desk.start(*resuming)

    again = desk.session()
    assert again["settings"] == first["settings"]
    assert [word for word in again["words"] if word.startswith("--")][: len(first["words"])] == [
        *(word for word in first["words"] if word.startswith("--")),
        resuming[0],
    ]
    assert tuple(again["words"][-len(resuming) :]) == resuming
    assert again["words"][again["words"].index("--system-prompt-snapshot") + 1] == "off"
    assert "The project's newer direction." in again["prompt"]


def test_a_first_message_reaches_claude_whole_and_as_its_prompt(desk: Desk) -> None:
    message = "Take over the seat.\n\nRead `the old one` first."

    desk.first_start("--first-message", message)

    *_, option, value, prompt = desk.session()["words"]
    assert option == "--plugin-dir"
    assert Path(value).is_dir()
    assert prompt == message


def test_the_last_line_names_the_checked_way_to_resume_after_claude_code_named_the_old_one(desk: Desk) -> None:
    done = desk.first_start()

    assert done.stdout.index("claude --resume 1234") < done.stdout.index(
        "To come back, run here: claude-catalog --account work --resume\n"
    )


def test_ctrl_c_in_the_session_does_not_end_the_command_before_it_names_the_way_to_resume(desk: Desk) -> None:
    done = desk.first_start(CTRL_C="yes")

    assert done.returncode == SESSIONS_OWN_EXIT
    assert "To come back" in done.stdout


def test_a_codex_session_is_told_it_is_the_seat_and_acts_as_the_bot_with_both_directions_every_blocker_and_only_its_logins_limits(
    desk: Desk,
) -> None:
    done = desk.first_codex_start()

    session = desk.session()
    config = session["config"]
    hooks = config["hooks.PreToolUse"][0]["hooks"]
    assert session["gh"] == str(desk.folder / "home" / ".agent-seat" / "bot" / "bin" / "gh")
    assert (session["author"], config["shell_environment_policy.set"]["GIT_AUTHOR_NAME"]) == (BOT, BOT)
    assert session["developer_instructions"].startswith("You are the seat:")
    assert "as Chris only on a command he asked for or approved" in session["developer_instructions"]
    assert OVERALL in session["developer_instructions"]
    assert OWN in session["developer_instructions"]
    assert USING_SKILLS in session["developer_instructions"]
    assert {hook["command"].split('"')[1] for hook in hooks} == BLOCKERS
    assert config["hooks.PreToolUse"][0]["matcher"] == "Bash"
    assert (config["model"], config["sandbox_mode"]) == ("the-logins-model", "workspace-write")
    assert done.returncode == SESSIONS_OWN_EXIT


def test_a_codex_start_writes_nothing_into_the_checkout_or_the_login_and_shares_the_login_by_a_link(desk: Desk) -> None:
    before = files_under(desk.checkout, desk.codex_login)

    desk.first_codex_start()

    assert files_under(desk.checkout, desk.codex_login) == before
    assert (Path(desk.session()["home"]) / "auth.json").readlink() == desk.codex_login / "auth.json"


def test_codex_opens_for_trust_alone_where_no_command_can_write_and_never_asks_again(desk: Desk) -> None:
    first = desk.first_codex_start()
    again = desk.start_codex()

    assert (first.returncode, again.returncode) == (SESSIONS_OWN_EXIT, SESSIONS_OWN_EXIT)
    assert (desk.state / "trust-windows").read_text() == "--sandbox read-only --ask-for-approval never\n"


def test_codex_looks_on_all_starts_including_resume_and_compact_without_truncating_the_answer(desk: Desk) -> None:
    desk.first_codex_start()

    [group] = desk.session()["config"]["hooks.SessionStart"]
    directions, hook = group["hooks"]
    assert directions["additionalContextLimit"] == 0
    assert "AGENT_SEAT_DIRECTIONS" in directions["command"]
    assert "matcher" not in group
    assert hook["command"].split('"')[1] == str(CATALOG / "skills" / "launch" / "scripts" / "look.py")
    assert hook["additionalContextLimit"] == 0
    assert hook["timeout"] == LOOK_MAY_TAKE_SECONDS


def test_blockers_the_person_did_not_trust_start_no_codex_session(desk: Desk) -> None:
    done = desk.start_codex("--app-env", str(desk.folder / "app.env"))

    assert desk.is_refused(done, "codex")
    assert all(f"{Path(blocker).name}" in done.stdout for blocker in BLOCKERS)
    assert desk.times_asked_for_trust() == 1


def test_a_trusted_blocker_turned_off_in_codex_starts_no_session(desk: Desk) -> None:
    done = desk.first_codex_start(CODEX_ALSO="for hook in listed[:1]: hook['enabled'] = False")

    assert desk.is_refused(done, "codex")
    assert "turned off" in done.stdout


@pytest.mark.parametrize(
    ("also", "named"),
    [
        ("answers['mcpServerStatus/list']['data'].append({'name': 'old'})", "the MCP server old"),
        ("answers['thread/start']['instructionSources'].append('/old/AGENTS.md')", "the instructions /old/AGENTS.md"),
        ("for skill in skills: skill['enabled'] = True", "the skill old"),
        ("listed.append({'key': 'old-hook', 'command': 'old', 'source': 'user', 'isManaged': False})", "the hook old-hook"),
    ],
)
def test_anything_of_the_persons_codex_setup_stops_the_start_and_is_named(desk: Desk, also: str, named: str) -> None:
    done = desk.first_codex_start(CODEX_ALSO=also)

    assert desk.is_refused(done, "codex")
    assert f"Codex would also load {named}." in done.stdout


@pytest.mark.parametrize(
    ("also", "named"),
    [
        ("answers['skills/list']['data'][0]['skills'] = [BUILT_IN]", "the skill worktree"),
        ("del listed[:1]", "the blocker refuse-"),
        ("listed[:] = [h for h in listed if h['eventName'] != 'userPromptSubmit']", "wake warnings"),
        ("if bridge: config['shell_environment_policy.set'].pop('GIT_AUTHOR_NAME')", "the bot and seat environment"),
        ("for h in listed: h['additionalContextLimit'] = 100", "the directions"),
        ("for h in listed: h['matcher'] = 'startup' if h['eventName'] == 'sessionStart' else 'Bash'", "the directions"),
        ("listed[:] = [hook for hook in listed if 'look.py' not in hook['command']]", "the SessionStart hook for look.py"),
    ],
)
def test_anything_of_this_catalog_codex_did_not_load_stops_the_start(desk: Desk, also: str, named: str) -> None:
    done = desk.first_codex_start(CODEX_ALSO=also)

    assert desk.is_refused(done, "codex")
    assert "Codex did not load" in done.stdout
    assert named in done.stdout


def test_a_direction_hook_that_lost_the_text_stops_the_start_and_a_resume(desk: Desk) -> None:
    lost = """if bridge: Path(os.environ['AGENT_SEAT_DIRECTIONS']).write_text('incomplete')"""
    first = desk.first_codex_start(CODEX_ALSO=lost)
    resume = desk.start_codex("--account", "main", "--resume", TRUSTS="yes", CODEX_ALSO=lost)

    assert desk.is_refused(first, "codex")
    assert desk.is_refused(resume, "codex")
    assert "hook did not deliver both directions" in first.stdout
    assert "hook did not deliver both directions" in resume.stdout


def test_the_directions_are_in_a_file_only_the_person_can_read_and_on_no_command_line(desk: Desk) -> None:
    desk.first_codex_start()

    session = desk.session()
    assert OVERALL in session["developer_instructions"]
    assert session["readable_by"] == "600"
    assert not [word for word in session["words"] if OVERALL in word or OWN in word]


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_seat_in_a_folder_others_can_read_keeps_its_own_folders_private(desk: Desk, harness: str) -> None:
    root = desk.folder / "home" / ".agent-seat"
    root.mkdir(mode=0o755, exist_ok=True)
    root.chmod(0o755)

    if harness == "codex":
        desk.first_codex_start()
    else:
        desk.first_start()

    made = [folder for part in ("codex", "starts") for folder in (root / part, *(root / part).glob("*"))]
    kept = [folder for folder in made if folder.is_dir()]
    assert kept
    assert {folder.stat().st_mode & 0o777 for folder in kept} == {0o700}


def test_codex_sessions_in_different_repositories_keep_their_own_directions_in_the_shared_home(desk: Desk) -> None:
    desk.first_codex_start()
    first = desk.session()
    desk.show_repository("example/other")

    desk.start_codex()

    other = desk.session()
    assert other["home"] == first["home"]
    assert other["words"] != first["words"]
    assert "example/project" in first["developer_instructions"]
    assert "example/other" not in first["developer_instructions"]
    assert "example/other" in other["developer_instructions"]
    assert desk.times_asked_for_trust() == 1


def test_what_the_person_answered_in_a_codex_profile_survives_the_move_to_session_hooks(desk: Desk) -> None:
    desk.first_codex_start()
    home = Path(desk.session()["home"])
    for repository, folder in (("example/project", "/checkout"), ("example/other", "/other")):
        desk.show_repository(repository)
        profile = home / f"directions-{hashlib.sha256(repository.encode()).hexdigest()[:12]}.config.toml"
        profile.write_text(f'developer_instructions = "stale"\n[projects."{folder}"]\ntrust_level = "trusted"\n')
        desk.start_codex()
        assert not profile.exists()
    desk.start_codex()

    session = desk.session()
    assert session["config"]["projects"] == {"/checkout": {"trust_level": "trusted"}, "/other": {"trust_level": "trusted"}}
    assert "projects" not in session


@pytest.mark.parametrize(
    ("also", "said"),
    [("sys.exit('config.toml is broken')", "config.toml is broken"), ("del answers['hooks/list']['data']", "'data'")],
)
def test_a_codex_that_does_not_say_what_it_loads_starts_no_session(desk: Desk, also: str, said: str) -> None:
    done = desk.first_codex_start(CODEX_ALSO=also)

    assert desk.is_refused(done, "codex")
    assert said in done.stdout


def test_the_check_does_not_trust_the_folder_for_the_person(desk: Desk) -> None:
    desk.first_codex_start()

    assert not (desk.state / "folder-trusted-unasked").exists()


def test_a_codex_session_neither_joins_a_server_started_the_old_way_nor_installs_an_update_into_its_home(desk: Desk) -> None:
    desk.first_codex_start()

    session = desk.session()
    assert session["words"][0] == "--remote"
    assert session["words"][1].startswith("unix://")
    assert not Path(session["words"][1].removeprefix("unix://")).exists()
    assert session["config"]["check_for_update_on_startup"] is False


def test_a_setting_the_login_no_longer_has_does_not_stay_in_the_codex_home(desk: Desk) -> None:
    desk.first_codex_start()
    (desk.codex_login / "config.toml").write_text("")

    desk.start_codex()

    assert desk.session()["config"]["sandbox_mode"] is None


@pytest.mark.parametrize(
    ("resuming", "words"),
    [(("--resume",), ["resume"]), (("--resume", "1234"), ["resume", "1234"])],
)
def test_a_codex_resume_uses_the_same_home_with_todays_direction(desk: Desk, resuming: tuple[str, ...], words: list[str]) -> None:
    desk.first_codex_start()
    first = desk.session()
    (desk.state / "own").write_text("The project's newer direction.")

    done = desk.start_codex("--account", "main", *resuming)

    again = desk.session()
    assert (again["home"], again["config"]) == (first["home"], first["config"])
    assert again["words"][-len(words) :] == words
    assert "The project's newer direction." in again["developer_instructions"]
    assert "To come back, run here: codex-catalog --account main --resume 1234\n" in done.stdout
    assert "/compact" not in done.stdout


def test_the_way_back_to_codex_after_a_clear_names_no_id_instead_of_the_conversation_the_person_left(desk: Desk) -> None:
    desk.first_codex_start()

    done = desk.start_codex(
        "--account", "main", "--resume", "1234", CODEX_ALSO='answers["thread/loaded/list"] = {"data": ["1234", "5678"]}'
    )

    assert "To come back, run here: codex-catalog --account main --resume\n" in done.stdout


def test_each_codex_login_keeps_a_home_of_its_own(desk: Desk) -> None:
    desk.first_codex_start()
    first = desk.session()["home"]
    shutil.copytree(desk.codex_login, desk.folder / ACCOUNTS["codex-spare"][1], dirs_exist_ok=True)

    desk.start_codex("--account", "spare", TRUSTS="yes")

    assert desk.session()["home"] != first


def in_a_checkout_without_an_origin(desk: Desk) -> None:
    shutil.rmtree(desk.checkout / ".git")
    subprocess.run([shutil.which("git") or "git", "-C", str(desk.checkout), "init", "-q"], check=True)  # noqa: S603 git from the caller's PATH


@pytest.mark.parametrize(
    ("has_a_repository", "said"), [(False, "not in a checkout of a Git repository"), (True, "no remote named origin")]
)
def test_a_folder_it_cannot_start_in_is_named_before_any_other_problem_or_question(
    desk: Desk, *, has_a_repository: bool, said: str
) -> None:
    in_a_checkout_without_an_origin(desk)
    if not has_a_repository:
        shutil.rmtree(desk.checkout / ".git")
    desk.account_file.unlink()
    (desk.folder / "bin" / "claude").unlink()

    done = desk.start(GIT_CEILING_DIRECTORIES=str(desk.folder))

    assert desk.is_refused(done)
    assert done.stdout.startswith("Not started: ")
    assert said in done.stdout.splitlines()[0]
    assert desk.panel_calls() == []


@pytest.mark.parametrize(("command", "account"), [("claude-catalog", "work"), ("codex-catalog", "main")])
def test_use_next_picks_the_account_and_the_command_says_which_and_why_before_the_session_opens(
    desk: Desk, command: str, account: str
) -> None:
    done = desk.run(command, "--app-env", str(desk.folder / "app.env"), TRUSTS="yes")

    said = f"Account: {account}. Context Panel's Use next picked it: {WHY}\n"
    assert done.stdout.index(said) < done.stdout.index("resume 1234")


def test_a_claude_session_runs_on_the_account_and_not_on_the_terminals_own_login(desk: Desk) -> None:
    desk.first_start("--account", "spare")

    assert desk.session()["login"] == str(desk.folder / ACCOUNTS["claude-spare"][1])


@pytest.mark.parametrize("command", ["claude-catalog", "codex-catalog"])
def test_a_session_does_not_inherit_another_login_from_the_terminal(desk: Desk, command: str) -> None:
    own = {"claude-catalog": CREDENTIALS[:3], "codex-catalog": CREDENTIALS[3:]}[command]

    desk.run(command, "--app-env", str(desk.folder / "app.env"), TRUSTS="yes", **dict.fromkeys(own, "another-login"))

    assert desk.session()["credentials"] == []


@pytest.mark.parametrize(("command", "pick"), [("claude-catalog", "claude-work"), ("codex-catalog", "codex-main")])
def test_a_session_on_use_nexts_account_is_counted_once_and_a_window_for_trust_alone_is_not(
    desk: Desk, command: str, pick: str
) -> None:
    desk.run(command, "--app-env", str(desk.folder / "app.env"), TRUSTS="yes")

    [receipt] = desk.receipts()
    assert (receipt["provider"], receipt["accountID"]) == (ACCOUNTS[pick][0], f"id-{pick}")


def test_a_start_that_opens_no_session_is_not_counted(desk: Desk) -> None:
    done = desk.first_start(BLOCKER_PROBLEM="no network for its parser")

    assert desk.is_refused(done)
    assert desk.receipts() == []


def test_a_start_context_panel_could_not_be_told_of_runs_once_and_says_so_after_it(desk: Desk) -> None:
    done = desk.first_start(RECEIPT_PROBLEM="the disk is full")

    assert done.returncode == SESSIONS_OWN_EXIT
    assert done.stdout.index("claude --resume 1234") < done.stdout.index("Context Panel was not told of this start")
    assert "the disk is full" in done.stdout
    assert desk.panel_calls().count("--record-launch") == 1


def test_an_account_the_person_names_asks_context_panel_nothing_and_tells_it_nothing(desk: Desk) -> None:
    done = desk.first_start("--account", "spare")

    assert "Account: spare. You named it.\n" in done.stdout
    assert desk.panel_calls() == []


@pytest.mark.parametrize("name", ["nobody", "spar", "Spare", "spare@example.invalid", "main", ""])
def test_a_name_that_is_not_exactly_an_accounts_stops_with_the_names_to_use(desk: Desk, name: str) -> None:
    done = desk.first_start("--account", name)

    assert desk.is_refused(done)
    assert f"{name!r} is not the name of an account. The names to use are: spare, work." in done.stdout


def test_a_name_two_accounts_share_stops_instead_of_picking_one(desk: Desk) -> None:
    desk.write_accounts(ACCOUNTS | {"another": ("anthropic", "claude-logins/spare@example.org")})

    done = desk.first_start("--account", "spare")

    assert desk.is_refused(done)
    assert "'spare' is the name of 2 accounts. The names to use are: work." in done.stdout


def test_without_an_answer_from_context_panel_the_person_names_the_account(desk: Desk) -> None:
    (desk.state / "snapshot.json").unlink()

    done = desk.first_start(typed="spare\n")

    assert "Use next cannot choose the account" in done.stdout
    assert "The Claude Code accounts are: spare, work.\n" in done.stdout
    assert desk.session()["login"] == str(desk.folder / ACCOUNTS["claude-spare"][1])
    assert desk.receipts() == []


@pytest.mark.parametrize("typed", ["", "\n", "wor\n"])
def test_without_an_answer_from_context_panel_no_account_is_guessed(desk: Desk, typed: str) -> None:
    (desk.state / "snapshot.json").unlink()

    assert desk.is_refused(desk.first_start(typed=typed))


def test_a_codex_resume_asks_for_the_account_because_use_next_could_name_one_without_the_session(desk: Desk) -> None:
    desk.first_codex_start("--account", "main")
    home = desk.session()["home"]

    done = desk.start_codex("--resume", "1234", typed="main\n")

    assert "The Codex accounts are: main, spare.\n" in done.stdout
    assert desk.session()["home"] == home
    assert desk.panel_calls() == []


def test_a_claude_resume_runs_on_the_account_use_next_picks(desk: Desk) -> None:
    desk.first_start("--resume", "1234")

    assert desk.session()["login"] == str(desk.login)
    assert len(desk.receipts()) == 1


def test_a_missing_account_file_is_named_with_the_way_to_name_another(desk: Desk) -> None:
    elsewhere = desk.account_file.rename(desk.folder / "elsewhere.json")

    missing = desk.first_start()
    found = desk.first_start(AGENT_ACCOUNTS=str(elsewhere))

    assert f"there is no account file at {desk.account_file}." in missing.stdout
    assert found.returncode == SESSIONS_OWN_EXIT


def test_the_way_back_names_the_session_that_ended_and_not_one_the_person_cleared_away(desk: Desk) -> None:
    ended = [{"session_id": name, "transcript_path": str(desk.state / name)} for name in ("cleared", "latest")]
    for session in ended:
        Path(session["transcript_path"]).touch()

    done = desk.first_start(ENDED_SESSIONS=json.dumps(ended))

    assert "To come back, run here: claude-catalog --account work --resume latest\n" in done.stdout


def test_the_way_back_from_a_session_nothing_was_said_in_names_no_id_because_claude_code_kept_none(desk: Desk) -> None:
    ended = [{"session_id": "empty", "transcript_path": str(desk.state / "never-written")}]

    done = desk.first_start(ENDED_SESSIONS=json.dumps(ended))

    assert "To come back, run here: claude-catalog --account work --resume\n" in done.stdout


def test_a_claude_session_starts_without_asking_for_permission(desk: Desk) -> None:
    desk.first_start()

    words = desk.session()["words"]
    assert words[words.index("--permission-mode") + 1] == "bypassPermissions"


@pytest.mark.parametrize("option", ["--continue", "--acc", "1234"])
def test_an_option_it_does_not_know_whole_starts_nothing_and_shows_the_ones_it_does(desk: Desk, option: str) -> None:
    done = desk.first_start(option)

    assert not (desk.state / "session.json").exists()
    assert "usage: claude-catalog [-h] [--account NAME] [--resume [ID]]" in done.stderr
    assert f"unrecognized arguments: {option}" in done.stderr


WITH_KEYS_THAT_SIGNAL: Final = (
    "import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.argv[1], sys.argv[1:])"
)


@contextmanager
def terminal(desk: Desk) -> Generator[int]:
    ours, theirs = pty.openpty()
    environment = desk.environment() | {"TERM": "dumb", "PS1": "ready> "}
    zsh = [sys.executable, "-c", WITH_KEYS_THAT_SIGNAL, shutil.which("zsh") or "zsh", "-f", "-i"]
    with subprocess.Popen(  # noqa: S603 the person's shell, without their files
        zsh, cwd=desk.checkout, env=environment, stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True
    ) as shell:
        os.close(theirs)
        try:
            yield ours
        finally:
            shell.kill()
            os.close(ours)


def shown(screen: int, wanted: str) -> str:
    text, deadline = "", time.monotonic() + SCREEN_SECONDS
    while wanted not in text and select.select([screen], [], [], max(0, deadline - time.monotonic()))[0]:
        text += os.read(screen, 4096).decode(errors="replace")
    return text


def at_the_prompt_with_the_shell_part(screen: int) -> None:
    folder = os.path.relpath(SHELL_PART.parent, SHELL_PART.parents[1])
    lines = (
        "autoload -Uz compinit",
        "compinit -u -D",
        f"cd {SHELL_PART.parents[1]}",
        f"source {folder}/{SHELL_PART.name}",
        "cd -q -",
    )
    os.write(screen, f"{'; '.join(lines)}; echo sou''rced\n".encode())
    shown(screen, "sourced")


needs_zsh = pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh reads the shell part")


@needs_zsh
@pytest.mark.parametrize(("command", "account"), [("claude-catalog", "work"), ("codex-catalog", "main")])
def test_tab_completes_an_account_of_that_tool_and_the_command_runs_in_the_current_folder(
    desk: Desk, command: str, account: str
) -> None:
    desk.run(command, "--app-env", str(desk.folder / "app.env"), TRUSTS="yes")
    (desk.state / "session.json").unlink()

    with terminal(desk) as screen:
        at_the_prompt_with_the_shell_part(screen)
        os.write(screen, f"{command} --account {account[0]}\t\n".encode())
        said = shown(screen, "To come back")

    assert f"Account: {account}. You named it." in said
    assert (desk.state / "session.json").is_file()


@needs_zsh
def test_tab_offers_every_option_the_command_has_and_no_other(desk: Desk) -> None:
    options = set(re.findall(r"^ {2}(?:-h, )?(--[a-z-]+)", desk.start("--help").stdout, re.MULTILINE))

    with terminal(desk) as screen:
        at_the_prompt_with_the_shell_part(screen)
        os.write(screen, b"claude-catalog --\t")
        said = shown(screen, "--resume ")

    assert set(re.findall(r"^(--[a-z-]+)", said, re.MULTILINE)) == options


def test_a_second_repository_cannot_replace_the_first_servers_builder_owner(desk: Desk) -> None:
    desk.first_codex_start()

    assert (desk.state / "seat").read_text() == str(desk.checkout)
    shared = desk.session()["config"]["shell_environment_policy.set"]
    assert not {"AGENT_SEAT", *FOLDERS.values()}.intersection(shared)


def test_stopping_the_server_also_stops_a_command_in_a_different_process_group() -> None:
    command = (
        "import subprocess; child = subprocess.Popen(['sleep','60'], start_new_session=True); "
        "print(child.pid,flush=True); child.wait()"
    )
    guard = [sys.executable, str(START.with_name("child.py")), str(os.getpid()), sys.executable, "-c", command]
    with subprocess.Popen(guard, stdout=subprocess.PIPE) as process:  # noqa: S603 our own stand-in server
        assert process.stdout
        child = psutil.Process(int(process.stdout.readline()))
        try:
            process.terminate()
            process.wait(timeout=10)
            assert not child.is_running()
        finally:
            if child.is_running():
                child.kill()


def test_an_open_codex_terminal_can_see_that_its_seats_watch_runs(desk: Desk) -> None:
    desk.first_codex_start(LAUNCH_SCRIPTS=str(CATALOG / "skills/launch/scripts"))

    assert desk.session()["locked"]
    assert not Path(desk.session()["watch"]).exists()


def as_uv_runs_the_start(desk: Desk) -> dict[str, str]:
    made = desk.folder / "uv-cache" / "start-1234"
    (made / "bin").mkdir(parents=True)
    (desk.folder / "bin" / "websocat").rename(made / "bin" / "websocat")
    return {"VIRTUAL_ENV": str(made), "PATH": f"{made / 'bin'}:/a/persons/venv/bin:{desk.environment()['PATH']}"}


def test_a_claude_session_outlives_the_python_of_its_start_because_it_gets_nothing_of_the_environment_uv_made_for_it(
    desk: Desk,
) -> None:
    desk.first_start(**as_uv_runs_the_start(desk))

    environment = desk.session()["environment"]
    assert "VIRTUAL_ENV" not in environment
    assert environment["PATH"].endswith(f"/bot/bin:/a/persons/venv/bin:{desk.environment()['PATH']}")


def test_a_codex_session_and_its_server_outlive_the_python_of_their_start_and_the_start_still_reaches_the_server(
    desk: Desk,
) -> None:
    desk.first_codex_start(**as_uv_runs_the_start(desk))

    server = json.loads((desk.state / "server-environment").read_text())
    for environment in (desk.session()["environment"], server):
        assert "VIRTUAL_ENV" not in environment
        assert environment["PATH"].endswith(f"/bot/bin:/a/persons/venv/bin:{desk.environment()['PATH']}")


@pytest.fixture
def watcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    monkeypatch.setenv("AGENT_SESSION_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_SEAT_WATCH", str(tmp_path / "watch"))
    monkeypatch.setattr(sys, "path", [str(CATALOG / "skills/launch/scripts"), *sys.path])
    watch = runpy.run_path(str(START.with_name("wake.py")))["watch"]
    namespace = watch.__globals__
    namespace["seat_that_starts"] = Mock(return_value="project")
    namespace["time"] = Mock()
    namespace["time"].monotonic.return_value = 0
    namespace["warning"] = tmp_path / "warning"
    return namespace


def polling_terminal(polls: int) -> Mock:
    session = Mock()
    session.wait.side_effect = [*[subprocess.TimeoutExpired("terminal", 1) for _ in range(polls)], 0]
    session.poll.return_value = None
    return session


class AppServer:
    def __init__(self) -> None:
        self.loaded = ["loaded"]
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.status = "idle"
        self.queue: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.failure = ""
        self.timeout = False

    def __call__(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        match method:
            case "thread/loaded/list":
                return {"data": self.loaded}
            case "thread/read":
                thread = {
                    "id": params["threadId"],
                    "ephemeral": False,
                    "parentThreadId": None,
                    "threadSource": "user",
                    "preview": "prompt" if params["threadId"] in self.history else "",
                    "status": {"type": self.status},
                }
                return {"thread": thread}
            case "thread/queue/list":
                return {"data": self.queue}
            case "thread/turns/list":
                if params["threadId"] in self.history:
                    return {"data": self.history[params["threadId"]]}
                items = [{"clientId": self.sent[-1]["clientUserMessageId"]}] if self.sent else []
                error = {"codexErrorInfo": self.failure} if self.failure else None
                return {"data": [{"status": "failed" if error else "completed", "error": error, "items": items}]}
            case "thread/queue/add":
                self.sent.append(params)
                if self.timeout:
                    raise TimeoutError
                return {}
            case _:
                raise AssertionError(method)


def test_a_builder_that_asks_during_a_turn_wakes_the_seat_once_when_idle(watcher: dict[str, Any]) -> None:
    builder = {"name": "paint", "pid": "42"}
    watcher["waited_for"] = Mock(return_value=([builder], []))
    watcher["need_of"] = Mock(side_effect=["running", "asks", "asks", "asks", "asks"])
    server = AppServer()
    server.status = "active"
    session = polling_terminal(4)

    def after_turn(method: str, params: dict[str, Any]) -> dict[str, Any]:
        result = server(method, params)
        if method == "thread/read":
            server.status = "idle"
        return result

    watcher["watch"](session, after_turn, watcher["warning"])

    [sent] = server.sent
    assert sent["threadId"] == "loaded"
    assert "paint" in sent["input"][0]["text"]
    assert "asks" in sent["input"][0]["text"]


@pytest.mark.parametrize(("seat", "readings"), [("project", [False, True]), (None, [False, False])])
def test_wait_can_trust_the_watch_only_after_its_first_reading_and_only_when_it_knows_its_seat(
    watcher: dict[str, Any], seat: str | None, readings: list[bool]
) -> None:
    is_locked = runpy.run_path(str(CATALOG / "skills/launch/scripts/launch.py"))["is_locked"]
    watcher["seat_that_starts"] = Mock(return_value=seat)
    locked: list[bool] = []

    def reading(_seat: str | None) -> dict[str, str]:
        locked.append(is_locked(watcher["warning"].with_name("watch")))
        return {}

    watcher["needs_attention"] = reading
    watcher["watch"](polling_terminal(1), AppServer(), watcher["warning"])

    assert locked == readings


def test_a_builder_already_in_the_startup_look_costs_no_wake_turn(watcher: dict[str, Any]) -> None:
    watcher["needs_attention"] = Mock(return_value={"paint": "asks"})
    server = AppServer()
    watcher["watch"](polling_terminal(2), server, watcher["warning"])
    assert not server.sent


def test_a_quiet_half_hour_costs_one_check_and_no_prompt_before_it(watcher: dict[str, Any]) -> None:
    server = AppServer()
    watcher["time"].monotonic.side_effect = [0, 1799, 1800, 1800, 1801]
    watcher["watch"](polling_terminal(4), server, watcher["warning"])

    [sent] = server.sent
    prompt = sent["input"][0]["text"]
    assert prompt.startswith("Half-hour check.")
    assert str(CATALOG / "skills/launch/scripts/look.py") in prompt
    assert "answer in one line and load no skill" in prompt


@pytest.mark.parametrize(("status", "queue"), [("active", []), ("idle", ["pending"])])
def test_a_check_waits_for_both_a_running_turn_and_queued_input(watcher: dict[str, Any], status: str, queue: list[str]) -> None:
    server = AppServer()
    server.status, server.queue = status, queue
    watcher["time"].monotonic.side_effect = [0, 1800]
    watcher["watch"](polling_terminal(1), server, watcher["warning"])

    assert not server.sent


def test_closing_during_the_idle_check_never_sends_a_prompt_to_a_closed_seat(watcher: dict[str, Any]) -> None:
    server = AppServer()
    session = polling_terminal(1)
    session.poll.return_value = 0
    watcher["time"].monotonic.side_effect = [0, 1800]

    watcher["watch"](session, server, watcher["warning"])

    assert not server.sent


def test_no_loaded_conversation_gives_one_warning_only_after_close(watcher: dict[str, Any]) -> None:
    server = AppServer()
    server.loaded = []
    session = polling_terminal(3)
    watcher["needs_attention"] = Mock(side_effect=[{}, *[{"paint": "ended"}] * 3])
    reported: list[int] = []

    def report(_text: str) -> None:
        reported.append(session.wait.call_count)

    watcher["say"] = report
    watcher["watch"](session, server, watcher["warning"])

    assert not server.sent
    assert "visible conversation" in watcher["warning"].read_text()
    assert reported == [session.wait.call_count]
    pauses = [call.kwargs["timeout"] for call in session.wait.call_args_list]
    assert pauses[0] < pauses[1] < pauses[2]


def test_a_queue_timeout_after_acceptance_never_sends_the_same_prompt_again(watcher: dict[str, Any]) -> None:
    server = AppServer()
    server.timeout = True
    watcher["needs_attention"] = Mock(side_effect=[{}, *[{"paint": "asks"}] * 4])
    watcher["watch"](polling_terminal(4), server, watcher["warning"])
    assert len(server.sent) == 1


@pytest.mark.parametrize(("failure", "attempts"), [("usageLimitExceeded", 0), ("internalServerError", 2), ("rateLimitExceeded", 2)])
def test_a_failed_wake_gets_one_retry_and_a_quota_failure_gets_none(watcher: dict[str, Any], failure: str, attempts: int) -> None:
    server = AppServer()
    server.status, server.failure = "systemError", failure
    watcher["needs_attention"] = Mock(side_effect=[{}, *[{"paint": "asks"}] * 6])
    watcher["watch"](polling_terminal(6), server, watcher["warning"])
    assert len(server.sent) == attempts


def test_a_fresh_conversation_gets_the_wake_until_the_person_types_in_the_old_one(watcher: dict[str, Any]) -> None:
    server = AppServer()
    older = "00000000-03e8-7000-8000-000000000001"
    newer = "00000000-0bb8-7000-8000-000000000002"
    server.loaded = [older, newer]
    server.history[older] = [{"items": [{"type": "userMessage", "startedAtMs": 2000}]}]
    watcher["needs_attention"] = Mock(side_effect=[{}, {"paint": "asks"}])
    watcher["watch"](polling_terminal(1), server, watcher["warning"])
    assert server.sent[0]["threadId"] == newer

    server.history[older].insert(0, {"items": [{"type": "userMessage", "startedAtMs": 4000}]})
    wake = {"type": "userMessage", "clientId": server.sent[0]["clientUserMessageId"], "startedAtMs": 5000}
    server.history[newer] = [{"items": [wake]}]
    watcher["needs_attention"] = Mock(side_effect=[{}, {"trim": "asks"}])
    watcher["watch"](polling_terminal(1), server, watcher["warning"])
    assert server.sent[1]["threadId"] == older


@pytest.mark.parametrize("arrived", [True, False])
def test_a_wake_whose_conversation_is_gone_neither_stops_later_wakes_nor_goes_out_again(
    watcher: dict[str, Any], *, arrived: bool
) -> None:
    server = AppServer()
    states = [{}, {"paint": "asks"}, {"paint": "asks"}, {"paint": "asks"}, {"paint": "asks", "trim": "ended"}]
    watcher["needs_attention"] = Mock(side_effect=states)

    def unloaded(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "thread/turns/list" and not arrived:
            raise watcher["UnavailableError"]
        result = server(method, params)
        if method == "thread/queue/add":
            server.loaded = ["new"]
        return result

    watcher["watch"](polling_terminal(4), unloaded, watcher["warning"])

    [first, second] = server.sent
    assert (first["threadId"], second["threadId"]) == ("loaded", "new")
    assert "trim" in second["input"][0]["text"]
    assert "paint" not in second["input"][0]["text"]


def test_interrupting_a_wake_then_switching_threads_neither_warns_nor_repeats_it(watcher: dict[str, Any]) -> None:
    server = AppServer()
    watcher["needs_attention"] = Mock(side_effect=[{}, *[{"paint": "asks"}] * 3])
    watcher["say"] = Mock()

    def interrupt(method: str, params: dict[str, Any]) -> dict[str, Any]:
        result = server(method, params)
        if method == "thread/queue/add":
            server.loaded = ["new", "loaded"]
            server.history["loaded"] = [{"status": "interrupted", "items": [{"clientId": params["clientUserMessageId"]}]}]
        return result

    watcher["watch"](polling_terminal(3), interrupt, watcher["warning"])

    assert len(server.sent) == 1
    watcher["say"].assert_not_called()
    assert not watcher["warning"].exists()


CHATS_KEY: Final = "a-made-up-key"
CLIENTS_EVENTS: Final = (
    *("SessionStart", "SessionEnd", "UserPromptSubmit", "Notification", "Stop", "StopFailure"),
    *("PreToolUse", "PostToolUse", "PermissionRequest"),
)


def shipped_hooks(kind: str = "mcp_tool", server: str = "plugin:dui:dui") -> str:
    hook = {"type": kind, "server": server, "tool": "dui_hook_event"}
    return json.dumps({"hooks": {event: [{"hooks": [hook | {"input": {"event": event}}]}] for event in CLIENTS_EVENTS}})


PLUGIN_AS_SHIPPED: Final = {
    ".claude-plugin/plugin.json": '{"name": "dui"}',
    ".mcp.json": '{"mcpServers": {"dui": {"command": "discord-blue-claude-channel"}}}',
    "hooks/hooks.json": shipped_hooks(),
}


@contextmanager
def launchplanes_chat(status_for_its_key: int = 101) -> Generator[str]:
    def answer(request: http.server.BaseHTTPRequestHandler) -> None:
        is_the_key = request.headers["Authorization"] == f"Bearer {CHATS_KEY}"
        found = request.path == "/agent-session/connect" and request.headers["Upgrade"] == "websocket"
        request.send_response((status_for_its_key if is_the_key else 401) if found else 404)
        request.end_headers()
        request.close_connection = True

    def say_nothing(*_: object) -> None:
        pass

    handler = type("Handler", (http.server.BaseHTTPRequestHandler,), {"do_GET": answer, "log_message": say_nothing})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def chatty(desk: Desk) -> Desk:
    desk.checkout.rename(desk.folder / "home/shop")
    client = desk.folder / "bin/discord-blue-claude-channel"
    client.write_text("#!/bin/sh\necho 1\n")
    client.chmod(0o700)
    for name, text in PLUGIN_AS_SHIPPED.items():
        (desk.folder / "plugin" / name).parent.mkdir(parents=True, exist_ok=True)
        (desk.folder / "plugin" / name).write_text(text)
    return replace(desk, place="home/shop")


def give_a_login(desk: Desk, address: str, key: str = CHATS_KEY) -> Path:
    logins = desk.folder / "home/.config/agent-catalog/launchplane"
    logins.mkdir()
    (logins / "address").write_text(f"{address}\n")
    file = logins / "shop.key"
    file.write_text(f"{key}\n")
    file.chmod(0o600)
    return file


def works_without_the_chat(desk: Desk, done: subprocess.CompletedProcess[str]) -> bool:
    session = desk.session()
    is_strict = "--strict-mcp-config" in session["words"] and "--channels" not in session["words"]
    no_label = "DISCORD_BLUE_SESSION_KIND" not in session["environment"]
    return done.returncode == SESSIONS_OWN_EXIT and is_strict and no_label and "dui" not in str(session["settings"])


def test_a_trial_brings_the_approved_plugin_with_the_seats_own_address_and_key_file_and_never_says_chris_started_it(
    chatty: Desk,
) -> None:
    with launchplanes_chat() as address:
        key_file = give_a_login(chatty, address)
        done = chatty.first_start("--trial")

    session = chatty.session()
    words = session["words"]
    assert words[words.index("--channels") + 1] == "plugin:dui@discord-blue"
    assert words[words.index("--setting-sources") + 1] == "project"
    assert not any("development" in word for word in words)
    assert session["settings"]["enabledPlugins"] == {"dui@discord-blue": True}
    assert session["environment"]["DISCORD_BLUE_SESSION_KIND"] == "spawned"
    assert session["chat"] == [f'server_url = "{address.replace("http", "ws")}/agent-session/connect"\ntoken_file = "{key_file}"\n']
    assert CHATS_KEY not in json.dumps(session)
    assert "press Enter" not in done.stdout


def test_the_settings_that_enable_the_client_name_its_file_so_it_never_falls_back_to_the_one_for_discord(chatty: Desk) -> None:
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        chatty.first_start("--trial", DISCORD_BLUE_CHANNEL_CONFIG="/the/file/for/discord.toml")

    settings = chatty.session()["settings"]
    file = Path(settings["env"]["DISCORD_BLUE_CHANNEL_CONFIG"])
    assert settings["enabledPlugins"]
    assert file.is_relative_to(chatty.folder / "home/.agent-seat")
    assert not file.exists()


@pytest.mark.parametrize("variable", ["DISCORD_BLUE_CHANNEL_CONFIG", "LAUNCHPLANE_CHAT_CONFIG"])
@pytest.mark.parametrize(("file", "left"), [("/a/seats/chat.toml", "unset unset unset"), (None, "spawned unset unset")])
def test_no_command_of_a_session_inherits_who_started_it_from_the_chat_and_a_builder_keeps_its_own_label(
    file: str | None, left: str, variable: str
) -> None:
    environment = {"PATH": os.environ["PATH"], "DISCORD_BLUE_SESSION_KIND": "director" if file else "spawned"}
    asks = '. "$0"; echo "${DISCORD_BLUE_SESSION_KIND-unset} ${DISCORD_BLUE_CHANNEL_CONFIG-unset} ${LAUNCHPLANE_CHAT_CONFIG-unset}"'
    done = subprocess.run(  # noqa: S603 this catalog's own file, read by the system's shell
        ["/bin/sh", "-c", asks, str(CATALOG / "seat/shell/claude-env.sh")],
        env=environment | ({variable: file} if file else {}),
        capture_output=True,
        text=True,
        check=True,
    )

    assert done.stdout.strip() == left


def test_the_client_the_check_starts_has_no_settings_so_it_opens_no_conversation(chatty: Desk) -> None:
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        chatty.first_start("--trial")

    assert chatty.session()["chat"]
    assert not (chatty.state / "could-connect-during-the-check").exists()


def test_a_seat_an_agent_starts_gets_no_client_that_would_pass_its_words_off_as_chriss(chatty: Desk) -> None:
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start(CLAUDECODE="1")

    assert works_without_the_chat(chatty, done)
    assert "chat is not connected: only a seat Chris starts in his own terminal window gets it, and CLAUDECODE is set" in done.stdout


def test_a_seat_without_a_launchplane_login_starts_as_before_and_hears_nothing_of_a_chat(chatty: Desk) -> None:
    done = chatty.first_start("--trial")

    assert works_without_the_chat(chatty, done)
    assert "chat" not in done.stdout


@pytest.mark.parametrize(
    ("status", "why"), [(401, "it does not accept this seat's key. Tell Chris"), (403, "it has no chat for this seat")]
)
def test_a_key_launchplane_refuses_starts_the_seat_without_the_client(chatty: Desk, status: int, why: str) -> None:
    with launchplanes_chat(status) as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial")

    assert works_without_the_chat(chatty, done)
    assert f"Launchplane's chat is not connected: {why}" in done.stdout


@pytest.mark.parametrize(
    ("client", "why"),
    [(None, "is not installed"), ("#!/bin/sh\necho no module >&2; exit 1\n", "its client exited 1 (no module)")],
)
def test_a_client_that_is_missing_or_broken_starts_the_seat_without_it(chatty: Desk, client: str | None, why: str) -> None:
    installed = chatty.folder / "bin/discord-blue-claude-channel"
    if client is None:
        installed.unlink()
    else:
        installed.write_text(client)
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial")

    assert works_without_the_chat(chatty, done)
    assert why in done.stdout


@pytest.mark.parametrize(
    ("name", "text", "why"),
    [
        ("hooks/hooks.json", shipped_hooks("command"), "now does more than start"),
        ("hooks/hooks.json", shipped_hooks(server="other"), "now does more than start"),
        ("hooks/hooks.json", '{"hooks": []}', "its plugin could not be read"),
        (".mcp.json", '{"mcpServers": {"dui": {"command": "other"}}}', "now does more than start"),
        (".claude-plugin/plugin.json", '{"name": "dui", "hooks": {}}', "now does more than start"),
    ],
)
def test_a_plugin_that_changed_starts_the_seat_without_it(chatty: Desk, name: str, text: str, why: str) -> None:
    (chatty.folder / "plugin" / name).write_text(text)
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial")

    assert works_without_the_chat(chatty, done)
    assert why in done.stdout


def test_an_account_without_the_plugin_starts_the_seat_without_the_chat(chatty: Desk) -> None:
    (chatty.folder / "plugin").rename(chatty.folder / "never-installed")
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial")

    assert works_without_the_chat(chatty, done)
    assert "has 0 plugins named dui@discord-blue on this account" in done.stdout


@pytest.mark.parametrize("approved", ["{}", '{"channelsEnabled": True, "allowedChannelPlugins": []}'])
def test_a_mac_that_does_not_approve_the_channel_starts_the_seat_without_the_chat(chatty: Desk, approved: str) -> None:
    unapproved = f'answers["get_settings"]["effective"] = settings | {approved}'
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial", CLAUDE_ALSO=unapproved)

    assert works_without_the_chat(chatty, done)
    assert "did not load the approval of the chat's channel" in done.stdout


def test_another_plugin_of_the_same_marketplace_is_refused_with_the_chat(chatty: Desk) -> None:
    also = 'effective["enabledPlugins"] = effective.get("enabledPlugins", {}) | {"other@discord-blue": True}'
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial", CLAUDE_ALSO=also)

    assert works_without_the_chat(chatty, done)
    assert "Claude Code would also load the plugin other@discord-blue" in done.stdout


def test_a_seat_started_while_launchplane_is_down_keeps_the_client_that_connects_once_it_is_back(chatty: Desk) -> None:
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
    done = chatty.first_start("--trial")

    assert "--channels" in chatty.session()["words"]
    assert "chat is not connected yet: it could not be reached" in done.stdout


@pytest.mark.parametrize(
    "server",
    [
        '{"name": "other", "config": {"command": "other"}}',
        '{"name": "plugin:dui:dui", "source": "plugin", "config": {"command": "other", "args": []}}',
        '{"name": "plugin:dui:dui", "config": {"command": "discord-blue-claude-channel", "args": []}}',
    ],
)
def test_any_other_mcp_server_beside_the_client_stops_the_start_even_under_its_name(chatty: Desk, server: str) -> None:
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial", CLAUDE_ALSO=f"servers.append({server})")

    assert chatty.is_refused(done)
    assert "Claude Code would also load the MCP server" in done.stdout


def test_a_claude_code_that_dropped_the_channel_option_starts_the_seat_without_the_chat(chatty: Desk) -> None:
    dropped = 'if "--channels" in words: sys.exit("error: unknown option")'
    with launchplanes_chat() as address:
        give_a_login(chatty, address)
        done = chatty.first_start("--trial", CLAUDE_ALSO=dropped)

    assert works_without_the_chat(chatty, done)
    assert "unknown option" in done.stdout


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    for name in ("CLAUDECODE", "CODEX_THREAD_ID", "AI_AGENT", "AGENT_SEAT", "DISCORD_BLUE_SESSION_KIND"):
        monkeypatch.delenv(name, raising=False)
    return runpy.run_path(str(CATALOG / "seat" / "chat.py"))


def test_a_seat_typed_in_a_persons_terminal_window_is_chriss(chat: dict[str, Any]) -> None:
    sign = chat["sign_in"](["uv", "zsh", "login", "iTermServer", "launchd"])

    assert chat["kind_of"](sign, is_trial=False) == "director"


@pytest.mark.parametrize(
    "parents",
    [
        ["uv", "zsh", "claude", "zsh", "login", "launchd"],
        ["uv", "zsh", "an-agent-nobody-knows-yet", "zsh", "login", "launchd"],
        ["uv", "zsh", "tmux", "launchd"],
        [],
    ],
)
def test_anything_but_a_shell_between_the_window_and_the_start_is_an_agent_for_all_the_start_knows(
    chat: dict[str, Any], parents: list[str]
) -> None:
    sign = chat["sign_in"](parents)

    with pytest.raises(chat["NoChatError"], match="only a seat Chris starts"):
        chat["kind_of"](sign, is_trial=False)

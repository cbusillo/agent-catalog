# ruff: noqa: INP001 (start.py loads this from its own folder, which is not a package)
import base64
import json
import os
import shutil
import sys
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final

import httpx2
import psutil

SEAT: Final = Path(__file__).resolve().parent
sys.path += [str(SEAT.parent / "skills" / name / "scripts") for name in ("launch", "people")]

from launch import UnavailableError, said_by, toml_text  # noqa: E402 the launch skill's script, found through the line above
from launchplane import (  # noqa: E402 the people skill's script, found through the line above
    REFUSALS,
    NoAnswerError,
    NoLoginError,
    key_file,
    launchplane_address,
    response_to,
    seat_key,
)

CLIENT: Final = "discord-blue-claude-channel"
PLUGIN: Final = "dui@discord-blue"
APPROVAL: Final = {"plugin": "dui", "marketplace": "discord-blue"}
SERVER: Final = "plugin:dui:dui"
ITS_SERVERS: Final = {"mcpServers": {"dui": {"command": CLIENT}}}
WHICH_FILE_TO_READ: Final = "DISCORD_BLUE_CHANNEL_CONFIG"
WHO_STARTED_IT: Final = "DISCORD_BLUE_SESSION_KIND"
CONNECT: Final = "/agent-session/connect"
CLIENT_SECONDS: Final = 10
LAUNCHPLANE_SECONDS: Final = 5
A_PERSONS_WINDOW: Final = "login"
BETWEEN_A_WINDOW_AND_A_START: Final = frozenset({"uv", "zsh", "bash", "sh", "fish"})
SET_BY_AGENTS: Final = ("CLAUDECODE", "CODEX_THREAD_ID", "AI_AGENT", "AGENT_SEAT", WHO_STARTED_IT)
SWITCHED_OFF: Final = "it has no chat for this seat. Chris switches one on there"


class NoChatError(Exception):
    pass


@dataclass(frozen=True)
class Chat:
    file: Path
    kind: str
    login: str
    waits_for: str

    # --strict-mcp-config would leave out the plugin's server too, so the allowed list keeps every other one out. The
    # repository's own count as approved only so that Claude Code does not ask about servers that list then drops.
    @property
    def settings(self) -> dict[str, Any]:
        return {
            "enabledPlugins": {PLUGIN: True},
            "allowedMcpServers": [{"serverCommand": [CLIENT]}],
            "enableAllProjectMcpServers": True,
            "disableClaudeAiConnectors": True,
        }

    # In the settings that enable the plugin, so no session has the client without it: alone, it would post to Discord.
    @property
    def environment(self) -> dict[str, str]:
        return {WHICH_FILE_TO_READ: str(self.file)}

    @property
    def flags(self) -> tuple[str, ...]:
        return "--setting-sources", "project", "--channels", f"plugin:{PLUGIN}"

    # Until this, the client connects nowhere: it is told to read this file and takes no other.
    def may_connect(self) -> None:
        os.environ[WHO_STARTED_IT] = self.kind
        self.file.write_text(self.login)


def is_the_chats_server(server: dict[str, Any]) -> bool:
    found = server["config"]
    return (server["name"], server.get("source"), found.get("command"), found.get("args")) == (SERVER, "plugin", CLIENT, [])


def other_plugins(settings: dict[str, Any]) -> list[str]:
    return [name for name, is_on in settings.get("enabledPlugins", {}).items() if is_on and name != PLUGIN]


def is_approved(settings: dict[str, Any]) -> bool:
    return settings.get("channelsEnabled") is True and APPROVAL in settings.get("allowedChannelPlugins", [])


def sign_of_an_agent() -> str | None:
    try:
        return sign_in([parent.name() for parent in psutil.Process().parents()])
    except psutil.Error as error:
        return f"what started it could not be read ({type(error).__name__})"


def sign_in(parents: list[str]) -> str | None:
    if found := [name for name in SET_BY_AGENTS if name in os.environ]:
        return f"{found[0]} is set, as in an agent's session"
    if A_PERSONS_WINDOW not in parents:
        return "it was not started in a terminal window"
    between = parents[: parents.index(A_PERSONS_WINDOW)]
    if others := [name for name in between if name not in BETWEEN_A_WINDOW_AND_A_START]:
        return f"{others[0]} started it"
    return None


def kind_of(sign: str | None, *, is_trial: bool) -> str:
    if is_trial:
        return "spawned"
    if sign:
        message = f"only a seat Chris starts in his own terminal window gets it, and {sign}. An agent's trial says --trial"
        raise NoChatError(message)
    return "director"


def require_a_client_that_runs() -> None:
    found = shutil.which(CLIENT)
    if found is None:
        message = f"its client, {CLIENT}, is not installed"
        raise NoChatError(message)
    try:
        said_by("its client", [found, "--version"], CLIENT_SECONDS)
    except UnavailableError as error:
        raise NoChatError(str(error)) from error


def folder_of_the_plugin(claude: str) -> Path:
    try:
        installed = json.loads(said_by("claude plugin list", [claude, "plugin", "list", "--json"], CLIENT_SECONDS))
        folders = [Path(found.get("readFromFolder") or found["installPath"]) for found in installed if found["id"] == PLUGIN]
    except (UnavailableError, ValueError, KeyError, TypeError) as error:
        message = f"Claude Code did not say where its plugin is ({type(error).__name__}: {error})"
        raise NoChatError(message) from error
    if len(folders) != 1:
        message = f"Claude Code has {len(folders)} plugins named {PLUGIN} on this account, not one"
        raise NoChatError(message)
    return folders[0]


def require_a_plugin_that_only_calls_the_client(folder: Path) -> None:
    try:
        servers = json.loads((folder / ".mcp.json").read_text())
        events = json.loads((folder / "hooks" / "hooks.json").read_text())["hooks"]
        called = {(hook["type"], hook.get("server")) for groups in events.values() for group in groups for hook in group["hooks"]}
        added = {"hooks", "mcpServers"} & json.loads((folder / ".claude-plugin" / "plugin.json").read_text()).keys()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        message = f"its plugin could not be read ({type(error).__name__}: {error})"
        raise NoChatError(message) from error
    if servers != ITS_SERVERS or called != {("mcp_tool", SERVER)} or added:
        message = f"its plugin in {folder} now does more than start {CLIENT} and call it"
        raise NoChatError(message)


def what_it_waits_for() -> str:
    asks_for_a_socket = {
        "Connection": "Upgrade",
        "Upgrade": "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode(),
    }
    try:
        status = response_to("GET", CONNECT, headers=asks_for_a_socket, seconds=LAUNCHPLANE_SECONDS).status_code
    except NoAnswerError as error:
        return str(error)
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        raise NoChatError(REFUSALS.get(status, SWITCHED_OFF))
    return "" if status == HTTPStatus.SWITCHING_PROTOCOLS else f"it answered HTTP {status}"


def login_of_the_client(seat: Path) -> str:
    address = httpx2.URL(launchplane_address())
    scheme = {"https": "wss", "http": "ws"}[address.scheme]
    url = address.copy_with(scheme=scheme, path=f"{address.path.rstrip('/')}{CONNECT}")
    return toml_text("server_url", str(url)) + toml_text("token_file", str(key_file(seat)))


def chat_of(claude: str, seat: Path, folder: Path, sign: str | None, *, is_trial: bool) -> Chat | None:
    try:
        seat_key()
        login = login_of_the_client(seat)
    except NoLoginError:
        return None
    except NoAnswerError as error:
        raise NoChatError(str(error)) from error
    kind = kind_of(sign, is_trial=is_trial)
    require_a_client_that_runs()
    require_a_plugin_that_only_calls_the_client(folder_of_the_plugin(claude))
    return Chat(folder / "chat.toml", kind, login, what_it_waits_for())

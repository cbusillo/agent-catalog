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
SHIPPED_HOOKS: Final = "source/claude-plugin/dui/hooks/hooks.json"
SERVER: Final = "dui"
SERVER_IN_ITS_HOOKS: Final = "plugin:dui:dui"
CHANNELS: Final = ("--dangerously-load-development-channels", f"server:{SERVER}", f"plugin:{SERVER}@inline")
CONNECT: Final = "/agent-session/connect"
WHAT_THE_CHAT_NEEDS: Final = ("SessionStart", "SessionEnd", "UserPromptSubmit", "Notification", "Stop", "StopFailure")
LONGEST_HOLD_SECONDS: Final = 3
CLIENT_SECONDS: Final = 10
LAUNCHPLANE_SECONDS: Final = 5
A_PERSONS_WINDOW: Final = "login"
BETWEEN_A_WINDOW_AND_A_START: Final = frozenset({"uv", "zsh", "bash", "sh", "fish"})
SET_BY_AGENTS: Final = ("CLAUDECODE", "CODEX_THREAD_ID", "AI_AGENT", "AGENT_SEAT", "DISCORD_BLUE_SESSION_KIND")
SWITCHED_OFF: Final = "it has no chat for this seat. Chris switches one on there"


class NoChatError(Exception):
    pass


@dataclass(frozen=True)
class Chat:
    folder: Path
    command: str
    kind: str
    hooks: dict[str, Any]
    login: str
    waits_for: str

    @property
    def arguments(self) -> list[str]:
        return ["--config", str(self.folder / "chat.toml")]

    def flags(self) -> list[str]:
        server = {"command": self.command, "args": self.arguments, "env": {"DISCORD_BLUE_SESSION_KIND": self.kind}}
        file = self.folder / "mcp.json"
        file.write_text(json.dumps({"mcpServers": {SERVER: server}}))
        return ["--mcp-config", str(file), *CHANNELS]

    def is_server(self, server: dict[str, Any]) -> bool:
        found = server["config"]
        return (server["name"], found.get("command"), found.get("args")) == (SERVER, self.command, self.arguments)

    # Until this, the client connects nowhere: it is told to read this file and takes no other.
    def may_connect(self) -> None:
        (self.folder / "chat.toml").write_text(self.login)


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


def installed_client() -> str:
    found = shutil.which(CLIENT)
    if found is None:
        message = f"its client, {CLIENT}, is not installed"
        raise NoChatError(message)
    try:
        said_by("its client", [found, "--version"], CLIENT_SECONDS)
    except UnavailableError as error:
        raise NoChatError(str(error)) from error
    return found


def only_the_clients_own(hook: dict[str, Any]) -> dict[str, Any]:
    if (hook["type"], hook["server"]) != ("mcp_tool", SERVER_IN_ITS_HOOKS):
        message = f"its client's hooks now do more than call {SERVER_IN_ITS_HOOKS}"
        raise NoChatError(message)
    return hook | {"server": SERVER, "timeout": LONGEST_HOLD_SECONDS}


def hooks_of_the_client(client: str) -> dict[str, Any]:
    file = Path(client).resolve().parents[2] / SHIPPED_HOOKS
    try:
        shipped = json.loads(file.read_text())["hooks"]
        return {
            event: [group | {"hooks": [only_the_clients_own(hook) for hook in group["hooks"]]} for group in shipped[event]]
            for event in WHAT_THE_CHAT_NEEDS
        }
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        message = f"its client's hooks could not be read ({type(error).__name__}: {error})"
        raise NoChatError(message) from error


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


def chat_of(seat: Path, folder: Path, sign: str | None, *, is_trial: bool) -> Chat | None:
    try:
        seat_key()
        login = login_of_the_client(seat)
    except NoLoginError:
        return None
    except NoAnswerError as error:
        raise NoChatError(str(error)) from error
    kind = kind_of(sign, is_trial=is_trial)
    client = installed_client()
    return Chat(folder, client, kind, hooks_of_the_client(client), login, what_it_waits_for())

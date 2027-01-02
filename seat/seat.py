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
import json
import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, DirectoryPath, RootModel, ValidationError

SEAT: Final = Path(__file__).resolve().parent
sys.path.insert(0, str(SEAT))

from chat import PLUGIN, WHICH_FILE_TO_READ, WHO_STARTED_IT, kind_of, sign_of_an_agent  # noqa: E402 found above
from conversations import (  # noqa: E402 found through the line above
    TAKES_OVER,
    Conversation,
    claude_conversations,
    codex_conversations,
    could_be_the_seats,
    is_open_in_codex,
    seats_before_helpers,
    surely_the_last,
)
from launch import (  # noqa: E402 start puts the launch skill's scripts on the path
    NAME,
    PROFILE_VARIABLES,
    STARTED_BY,
    RefusedError,
    UnavailableError,
    installed_agent,
    leave_the_environment_uv_made_for_this_script,
    said_by,
    say,
    seat_root,
)
from start import (  # noqa: E402 found through the line above
    CHECK_SECONDS,
    HARNESSES,
    accounts_by_name,
    answers_from_codex,
    chosen_login,
    codex_home_of,
    ended_by_the_person,
    names_of_one_account,
    use_only_this_login,
)

SEATS: Final = ".config/agent-catalog/seats.toml"
CHATS: Final = ".config/launchplane-next/agent"
EXAMPLE: Final = '[example]\nfolder = "/Users/example/code/project"\ntool = "claude"\ncatalog = "new"'
OLD_CATALOG: Final = {
    "claude": ("--allow-dangerously-skip-permissions", "--autocompact", "1M"),
    "codex": (),
}


@dataclass(frozen=True)
class ChatProgram:
    plugin: str
    reads: str


OLD_CHAT: Final = ChatProgram(PLUGIN, WHICH_FILE_TO_READ)
NEW_CHAT: Final = ChatProgram("chat@launchplane", "LAUNCHPLANE_CHAT_CONFIG")
SEATS_ON_THE_NEW_CHAT: Final = frozenset({"launchplane"})
READ_BEFORE_EACH_COMMAND: Final = "CLAUDE_ENV_FILE"
TAKES_THE_LABEL_OUT: Final = SEAT / "shell" / "claude-env.sh"
FIRST_MESSAGE: Final = (
    TAKES_OVER
    + """{name}.

You are the {name} seat, the session Chris talks to about that work. Chris opened this session to take over from the one before it.

{file} is the saved conversation of the session before you, one JSON record a line. \
Read how it ended, then what Chris typed in it (records with promptSource "typed"), \
and search it for whatever you still need to know.

It says what was true then, so check it against GitHub and Launchplane before you act on it. \
It may hold secrets: never print or copy one. Its timers and background waits ended with it.

First tell Chris where things stand."""
)
LISTED: Final = 9
LISTED_WHEN_ASKED: Final = 20
TITLE_CHARACTERS: Final = 70


class SeatLine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    folder: DirectoryPath
    tool: Literal["claude", "codex"]
    catalog: Literal["old", "new"]


class Seats(RootModel[dict[str, SeatLine]]):
    pass


def refused_seats(file: Path, problem: str) -> RefusedError:
    return RefusedError(f"the seats file {file} {problem}. Write a block like this for each seat, and nothing else:\n{EXAMPLE}\n")


def seats() -> dict[str, SeatLine]:
    file = Path.home() / SEATS
    try:
        found = Seats.model_validate(tomllib.loads(file.read_text())).root
    except FileNotFoundError as error:
        raise refused_seats(file, "is missing") from error
    except ValidationError as error:
        problems = "; ".join(f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}" for problem in error.errors())
        raise refused_seats(file, f"is not right ({problems})") from error
    except (OSError, ValueError) as error:
        raise refused_seats(file, f"could not be read as TOML ({error})") from error
    problems = [
        *(f"{name!r} is not a seat's name: use small letters, digits and hyphens" for name in found if not NAME.fullmatch(name)),
        *(f"the folder of {name} is not an absolute path" for name, seat in found.items() if not seat.folder.is_absolute()),
    ]
    if problems:
        raise refused_seats(file, f"is not right ({'; '.join(problems)})")
    return found


def seat_named(name: str) -> SeatLine:
    found = seats()
    if name not in found:
        message = f"there is no seat named {name!r}. The seats are: {', '.join(found) or 'none'}"
        raise RefusedError(message)
    return found[name]


def show_the_seats() -> None:
    found = seats()
    width = max(map(len, found), default=0)
    for name, seat in found.items():
        say(f"{name:{width}}  {seat.tool}, {seat.catalog} catalog, {seat.folder}")
    say("Open one with: seat NAME")


def accounts_to_look_in(tool: str, named: str | None) -> dict[str, Path]:
    accounts = accounts_by_name(HARNESSES[f"{tool}-catalog"])
    names = names_of_one_account(accounts)
    if named is not None and named not in names:
        message = f"{named!r} is not the name of one account. The names to use are: {', '.join(names) or 'none'}"
        raise RefusedError(message)
    return {name: next(iter(accounts[name])) for name in names if named in (None, name)}


def conversations_of(seat: SeatLine, accounts: dict[str, Path]) -> list[Conversation]:
    if seat.tool == "claude":
        return claude_conversations(accounts, seat.folder)
    codex = installed_agent("codex")
    homes = {
        name: codex_home_of(seat_root(), profile.resolve()) if seat.catalog == "new" else profile
        for name, profile in accounts.items()
    }
    found: list[Conversation] = []
    for name, home in homes.items():
        if home.is_dir():
            os.environ[PROFILE_VARIABLES["codex"]] = str(home)
            found += codex_conversations(lambda asked: answers_from_codex(codex, asked), seat.folder, name)
    return found


def open_in_claude() -> set[str]:
    claude = installed_agent("claude")
    profiles = {profile for found in accounts_by_name(HARNESSES["claude-catalog"]).values() for profile in found}
    found: set[str] = set()
    for profile in {*profiles, Path.home() / ".claude"}:
        command = ["/usr/bin/env", f"{PROFILE_VARIABLES['claude']}={profile}", claude, "agents", "--json"]
        try:
            running = json.loads(said_by("Claude Code, asked which sessions are open,", command, CHECK_SECONDS))
            found |= {session["sessionId"] for session in running if "sessionId" in session}
        except (ValueError, TypeError) as error:
            message = f"Claude Code did not say which sessions are open ({error})"
            raise UnavailableError(message) from error
    return found


def are_open(tool: str, conversations: list[Conversation]) -> set[str]:
    if tool == "claude":
        return open_in_claude()
    return {conversation.id for conversation in conversations if is_open_in_codex(conversation.id)}


def described(conversation: Conversation) -> str:
    title = "".join(letter if letter.isprintable() else " " for letter in conversation.title)[:TITLE_CHARACTERS].strip()
    return f"{conversation.last_used.astimezone():%a %b %-d, %-I:%M %p}  {title or '(no title)'}"


def chosen_by_the_person(shown: list[Conversation], is_open: set[str]) -> Conversation:
    say("Which conversation? Each with when it was last used:")
    for number, conversation in enumerate(shown, 1):
        say(f"  {number}  {described(conversation)}{'  (open now)' if conversation.id in is_open else ''}")
    try:
        answer = input(f"Number, 1 to {len(shown)}: ").strip()
    except (EOFError, KeyboardInterrupt) as error:
        say("")
        message = "no conversation was chosen"
        raise RefusedError(message) from error
    if answer not in map(str, range(1, len(shown) + 1)):
        message = f"{answer!r} is not one of the numbers"
        raise RefusedError(message)
    return shown[int(answer) - 1]


def last_conversation(options: argparse.Namespace, seat: SeatLine) -> Conversation | None:
    found = conversations_of(seat, accounts_to_look_in(seat.tool, None if options.new else options.account))
    likely = seats_before_helpers(found)[:LISTED_WHEN_ASKED] if options.list else could_be_the_seats(found)[:LISTED]
    if not likely:
        other = f" {len(found)} there look like helpers': seat {options.name} --list shows them." if found else ""
        nothing = f"no conversation of {options.name} was found in {seat.folder}.{other}"
        if not options.new:
            message = f"{nothing} seat {options.name} --new starts one"
            raise RefusedError(message)
        say(f"This one starts empty: {nothing}")
        return None
    is_open = are_open(seat.tool, likely)
    newest, *older = likely
    chosen = newest if not options.list and surely_the_last(newest, older) else chosen_by_the_person(likely, is_open)
    if chosen.id in is_open:
        message = f"{options.name} is open already, in another window: {described(chosen)}"
        raise RefusedError(message)
    if not options.new:
        say(f"Conversation: {described(chosen)}. Not the one? seat {options.name} --list shows all.")
    return chosen


def first_message_after(last: Conversation, name: str) -> str | None:
    if last.file is None:
        say(f"Last conversation: {described(last)}. Codex is not told of it: this one starts empty.")
        return None
    say(f"Taking over from: {described(last)}.")
    return FIRST_MESSAGE.format(name=name, file=last.file)


def why_it_has_no_chat(file: Path, sign: str | None) -> str | None:
    if sign:
        return f"only a seat you start in your own terminal window gets it, and {sign}"
    return None if file.is_file() else f"there is no {file}"


def has_plugin(claude: str, plugin: str) -> bool:
    try:
        installed = json.loads(said_by("claude plugin list", [claude, "plugin", "list", "--json"], CHECK_SECONDS))
        return any(found["id"] == plugin and found["enabled"] for found in installed)
    except UnavailableError, ValueError, KeyError, TypeError:
        return False


def chat_program_for(options: argparse.Namespace, claude: str) -> ChatProgram:
    if options.old_chat or options.name not in SEATS_ON_THE_NEW_CHAT:
        return OLD_CHAT
    if has_plugin(claude, NEW_CHAT.plugin):
        say(f"Chat program: {NEW_CHAT.plugin}. To go back: seat {options.name} --old-chat")
        return NEW_CHAT
    say(f"Chat program: the old one, since {NEW_CHAT.plugin} is not ready on this account.")
    return OLD_CHAT


def give_it_its_chat(name: str, folder: Path, sign: str | None, program: ChatProgram) -> None:
    for known in (OLD_CHAT, NEW_CHAT):
        os.environ.pop(known.reads, None)
    file = Path.home() / CHATS / f"{name}-seat.chat.toml"
    problem = why_it_has_no_chat(file, sign)
    if problem is None:
        label = {program.reads: str(file), WHO_STARTED_IT: kind_of(sign, is_trial=False)}
        os.environ |= label | {STARTED_BY: str(folder), READ_BEFORE_EACH_COMMAND: str(TAKES_THE_LABEL_OUT)}
        return
    say(f"Launchplane's chat is not connected: {problem}.")
    if sign:
        os.environ[WHO_STARTED_IT] = kind_of(sign, is_trial=True)


def start_on_the_old_catalog(seat: SeatLine, begins_with: list[str], options: argparse.Namespace, account: str | None) -> int:
    sign = sign_of_an_agent()
    login = chosen_login(argparse.Namespace(account=account, resume=None), HARNESSES[f"{seat.tool}-catalog"])
    say(f"Account: {login.name}. {login.why.removesuffix('.')}.")
    use_only_this_login(seat.tool, login.profile)
    agent, channel = installed_agent(seat.tool), []
    if seat.tool == "claude":
        program = chat_program_for(options, agent)
        give_it_its_chat(options.name, seat.folder, sign, program)
        channel = ["--channels", f"plugin:{program.plugin}"]
    exit_code = ended_by_the_person([agent, *channel, *OLD_CATALOG[seat.tool], *begins_with], login.pick)
    say(f"To come back, run: seat {options.name}")
    return exit_code


def start_on_this_catalog(command: str, begins_with: list[str], account: str | None) -> None:
    words = [command, *(["--account", account] if account else []), *begins_with]
    sys.stdout.flush()
    os.execv(SEAT / "start.py", [str(SEAT / "start.py"), *words])  # noqa: S606 this catalog's own start


def opened(options: argparse.Namespace) -> int:
    seat = seat_named(options.name)
    os.chdir(seat.folder)
    last = last_conversation(options, seat)
    resumed = None if options.new else last
    first_message = first_message_after(last, options.name) if options.new and last else None
    account = options.account or (resumed.account if resumed else None)
    command = f"{seat.tool}-catalog"
    if seat.catalog == "new":
        begins_with = ["--resume", resumed.id] if resumed else ["--first-message", first_message] if first_message else []
        start_on_this_catalog(command, begins_with, account)
    begins_with = [HARNESSES[command].resume, resumed.id] if resumed else [first_message] if first_message else []
    return start_on_the_old_catalog(seat, begins_with, options, account)


def parsed_arguments() -> argparse.Namespace:
    about = "Open a seat in its folder and bring back its last conversation. Without a name, list the seats. See docs/seat.md."
    parser = argparse.ArgumentParser(prog="seat", description=about, allow_abbrev=False)
    parser.add_argument("name", nargs="?", metavar="NAME", help="the seat to open")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--new", action="store_true", help="start a fresh conversation that takes over from the last one")
    which.add_argument("--list", action="store_true", help="choose from every conversation in its folder, helpers' too")
    parser.add_argument("--account", metavar="NAME", help="the account to run on this once (default: Context Panel's Use next)")
    parser.add_argument("--old-chat", action="store_true", help="use the chat program from before the move to Launchplane")
    parser.add_argument("--names", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--folder", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.name is None and (options.new or options.list or options.account):
        parser.error("name the seat too")
    return options


def main() -> int:
    options = parsed_arguments()
    leave_the_environment_uv_made_for_this_script()
    try:
        if options.names:
            say("\n".join(seats()))
        elif options.folder:
            say(str(seat_named(options.name).folder))
        elif options.name is None:
            show_the_seats()
        else:
            return opened(options)
    except (RefusedError, UnavailableError) as error:
        say(f"Not opened: {str(error).removesuffix('.')}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

# /// script
# requires-python = ">=3.15"
# dependencies = ["tree-sitter==0.27.0", "tree-sitter-bash==0.25.1"]
# ///
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Final, NamedTuple

import tree_sitter_bash
from tree_sitter import Language, Node, Parser, Query, QueryCursor

RECORD: Final = "LAUNCH_RECORD"
BASH: Final = Language(tree_sitter_bash.language())
PARSER: Final = Parser(BASH)
COMMANDS: Final = Query(BASH, "(command) @command")
SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash"})
WRAPPERS: Final = frozenset({"timeout", "env", "nohup", "nice", "time", "command", "exec", "stdbuf", "sudo"})
PROGRAMS: Final = WRAPPERS | SHELLS | {"tmux", "eval", "xargs"}
SERVER_OPTIONS: Final = frozenset("LS")
OPTIONS_WITH_A_VALUE: Final = frozenset("cfLST")
LOOKUPS: Final = frozenset({"-v", "-V"})
READ_ONLY: Final = frozenset(
    {
        "list-sessions",
        "ls",
        "list-windows",
        "lsw",
        "list-panes",
        "lsp",
        "list-clients",
        "lsc",
        "list-buffers",
        "lsb",
        "list-keys",
        "lsk",
        "list-commands",
        "lscm",
    }
)
SHELL_IN_A_FORMAT: Final = "#("
DISPLAYS: Final = frozenset({"display-message", "display"})
DISPLAY_OPTIONS_WITH_A_VALUE: Final = frozenset("cdFt")
TMUX_WORD: Final = re.compile(r"(?<![\w.-])tmux(?![\w-])")
SERVER_WORD: Final = re.compile(r"(?<!\S)-[A-Za-z0-9]*[LS]")


class Command(NamedTuple):
    words: list[str]
    clears_tmux: bool
    fed: list[str]


def text_of(node: Node) -> str:
    return (node.text or b"").decode()


def unquoted(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def is_a_word(node: Node) -> bool:
    return node.type != "variable_assignment" and not node.type.endswith("redirect")


def words_of(command: Node) -> list[str]:
    return [word for node in filter(is_a_word, command.named_children) for word in unquoted(text_of(node))]


def is_empty_tmux_assignment(node: Node) -> bool:
    if node.type != "variable_assignment":
        return False
    name, _, value = text_of(node).partition("=")
    return name == "TMUX" and value in {"", "''", '""'}


def descendants(node: Node) -> list[Node]:
    return [node, *(found for child in node.named_children for found in descendants(child))]


def redirected_text(node: Node) -> list[str]:
    found = descendants(node)
    strings = [
        " ".join(unquoted(text_of(given)))
        for child in found
        if child.type == "herestring_redirect"
        for given in child.named_children
    ]
    return strings + [text_of(child) for child in found if child.type == "heredoc_body"]


def fed_by_redirects(command: Node) -> list[str]:
    parent = command.parent
    return redirected_text(parent if parent is not None and parent.type == "redirected_statement" else command)


def fed_by_a_pipe(command: Node) -> list[str]:
    parent = command.parent
    if parent is None or parent.type != "pipeline":
        return []
    earlier = parent.named_children[: parent.named_children.index(command)]
    holder = parent.parent
    fed = redirected_text(holder) if holder is not None and holder.type == "heredoc_redirect" else []
    for node in earlier:
        arguments = words_of(node)[1:] if node.type == "command" else unquoted(text_of(node))
        fed += [" ".join(arguments), *arguments, *redirected_text(node)]
    return fed


def commands_in(source: str) -> list[Command]:
    found = QueryCursor(COMMANDS).captures(PARSER.parse(source.encode()).root_node).get("command", [])
    return [
        Command(
            words_of(node),
            any(is_empty_tmux_assignment(child) for child in node.named_children),
            fed_by_redirects(node) + fed_by_a_pipe(node),
        )
        for node in found
    ]


def option_letters(argument: str, with_a_value: frozenset[str]) -> tuple[str, bool]:
    letters = ""
    for letter in argument[1:]:
        letters += letter
        if letter in with_a_value:
            return letters, argument.endswith(letter)
    return letters, False


def global_options(arguments: list[str]) -> tuple[set[str], list[str]]:
    letters: set[str] = set()
    index = 0
    while index < len(arguments) and arguments[index].startswith("-") and arguments[index] not in {"-", "--"}:
        found, takes_the_next = option_letters(arguments[index], OPTIONS_WITH_A_VALUE)
        letters |= set(found)
        index += 2 if takes_the_next else 1
    return letters, arguments[index + (index < len(arguments) and arguments[index] == "--") :]


def subcommands(arguments: list[str]) -> list[list[str]]:
    groups: list[list[str]] = [[]]
    for argument in arguments:
        if argument == ";":
            groups.append([])
        else:
            groups[-1].append(argument.removesuffix(";"))
            if argument.endswith(";") and argument != ";":
                groups.append([])
    return [group for group in groups if group] or [[]]


def prints_only(display: list[str]) -> bool:
    for argument in display:
        if not argument.startswith("-"):
            return False
        letters, _ = option_letters(argument, DISPLAY_OPTIONS_WITH_A_VALUE)
        if "p" in letters:
            return True
    return False


def is_read_only(subcommand: list[str]) -> bool:
    name = subcommand[0] if subcommand else ""
    if any(SHELL_IN_A_FORMAT in word for word in subcommand):
        return False
    return name in READ_ONLY or (name in DISPLAYS and prints_only(subcommand[1:]))


def acts_on_the_inherited_server(arguments: list[str]) -> bool:
    letters, rest = global_options(arguments)
    if letters & SERVER_OPTIONS or "V" in letters:
        return False
    return not all(is_read_only(group) for group in subcommands(rest))


def env_clears_tmux(arguments: list[str]) -> bool:
    for index, argument in enumerate(arguments):
        if argument in {"-i", "-"} or argument in {"TMUX=", "-uTMUX", "--unset=TMUX"}:
            return True
        if argument in {"-u", "--unset"} and arguments[index + 1 : index + 2] == ["TMUX"]:
            return True
    return False


def shell_script(arguments: list[str]) -> str | None:
    for index, argument in enumerate(arguments[:-1]):
        if argument.startswith("-") and "c" in argument[1:]:
            return arguments[index + 1]
    return None


def fed_names_bare_tmux(fed: list[str], arguments: list[str]) -> bool:
    text = "\n".join([*fed, " ".join(arguments)])
    return bool(TMUX_WORD.search(text)) and not SERVER_WORD.search(text)


def wrapped_program(name: str, arguments: list[str], command: Command) -> bool:
    start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS), None)
    if start is None:
        return False
    clears = command.clears_tmux or (name == "env" and env_clears_tmux(arguments[:start]))
    return is_bare_tmux(Command(arguments[start:], clears, command.fed))


def runs_bare_tmux_through(name: str, arguments: list[str], command: Command) -> bool:
    if name == "command" and LOOKUPS & set(arguments[:1]):
        return False
    if name == "xargs":
        return wrapped_program(name, arguments, command) or fed_names_bare_tmux(command.fed, arguments)
    return wrapped_program(name, arguments, command)


def shell_runs_bare_tmux(arguments: list[str], command: Command) -> bool:
    if (script := shell_script(arguments)) is not None:
        return has_bare_tmux(script)
    return any(has_bare_tmux(text) for text in command.fed)


def is_bare_tmux(command: Command) -> bool:
    if not command.words:
        return False
    name, arguments = Path(command.words[0]).name, command.words[1:]
    if name == "tmux":
        return not command.clears_tmux and acts_on_the_inherited_server(arguments)
    if name in WRAPPERS or name == "xargs":
        return runs_bare_tmux_through(name, arguments, command)
    if name == "eval":
        return has_bare_tmux(" ".join(arguments))
    return name in SHELLS and shell_runs_bare_tmux(arguments, command)


def has_bare_tmux(source: str) -> bool:
    return any(is_bare_tmux(command) for command in commands_in(source))


def launcher_command() -> str:
    script = shlex.quote(str(Path(__file__).resolve().with_name("launch.py")))
    return f"uv run --script --quiet {script} start NAME --brief BRIEF, then status NAME and close NAME"


def refusal() -> str:
    return (
        "Refused: tmux with neither -S nor -L acts on the tmux server named in $TMUX, the one this session runs in, "
        "which other agents' sessions share; on December 11, 2026 a kill-server there ended every one of them. "
        "Name a server you started yourself: tmux -S PATH, with a socket path you created, or tmux -L NAME. "
        "Reading it with tmux list-sessions or display-message -p is allowed. "
        f"To start, check or end an agent session, use the catalog's launcher: {launcher_command()}. "
        "The rest of your task still stands."
    )


def command_in(event: dict[str, Any]) -> str:
    tool_input: dict[str, Any] = event.get("tool_input") or {}
    command: str | list[str] = tool_input.get("command") or ""
    return command if isinstance(command, str) else shlex.join(map(str, command))


def record(command: str, *, refused: bool) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    line = {
        "script": str(Path(__file__).resolve()),
        "action": "command",
        "decision": "refused" if refused else "allowed",
        "name": "",
        "message": command,
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"refuse-bare-tmux could not add its decision to {RECORD} ({path}): {error}\n")


def main() -> int:
    command = command_in(json.load(sys.stdin))
    refused = bool(os.environ.get("TMUX")) and has_bare_tmux(command)
    record(command, refused=refused)
    if refused:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": refusal()}
        sys.stdout.write(json.dumps({"hookSpecificOutput": decision}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

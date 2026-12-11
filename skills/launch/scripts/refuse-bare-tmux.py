# /// script
# requires-python = ">=3.15"
# dependencies = ["tree-sitter==0.27.0", "tree-sitter-bash==0.25.1"]
# ///
import hashlib
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Final

import tree_sitter_bash
from tree_sitter import Language, Node, Parser, Query, QueryCursor

RECORD: Final = "LAUNCH_RECORD"
BASH: Final = Language(tree_sitter_bash.language())
PARSER: Final = Parser(BASH)
COMMANDS: Final = Query(BASH, "(command) @command")
SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash"})
WRAPPERS: Final = frozenset({"timeout", "env", "nohup", "nice", "time", "command", "exec", "xargs", "stdbuf", "sudo"})
PROGRAMS: Final = WRAPPERS | SHELLS | {"tmux", "eval"}
SERVER_OPTIONS: Final = frozenset({"-L", "-S"})
TMUX_OPTIONS_WITH_A_VALUE: Final = frozenset({"-c", "-f", "-L", "-S", "-T"})
NO_SERVER: Final = frozenset({"-V"})
LOOKUPS: Final = frozenset({"-v", "-V"})


def text_of(node: Node) -> str:
    return (node.text or b"").decode()


def unquoted(node: Node) -> list[str]:
    try:
        return shlex.split(text_of(node))
    except ValueError:
        return text_of(node).split()


def is_a_word(node: Node) -> bool:
    return node.type != "variable_assignment" and not node.type.endswith("redirect")


def commands_in(source: str) -> list[list[str]]:
    found = QueryCursor(COMMANDS).captures(PARSER.parse(source.encode()).root_node).get("command", [])
    return [[word for node in filter(is_a_word, command.named_children) for word in unquoted(node)] for command in found]


def tmux_options(arguments: list[str]) -> set[str]:
    options: set[str] = set()
    index = 0
    while index < len(arguments) and arguments[index].startswith("-") and arguments[index] != "--":
        flag = arguments[index][:2]
        options.add(flag)
        index += 2 if flag in TMUX_OPTIONS_WITH_A_VALUE and len(arguments[index]) == len(flag) else 1
    return options


def acts_on_the_inherited_server(arguments: list[str]) -> bool:
    options = tmux_options(arguments)
    return not options & SERVER_OPTIONS and not options & NO_SERVER


def shell_script(arguments: list[str]) -> str | None:
    for index, argument in enumerate(arguments[:-1]):
        if argument.startswith("-") and "c" in argument[1:]:
            return arguments[index + 1]
    return None


def bare_tmux_in_command(words: list[str]) -> bool:
    if not words:
        return False
    name, arguments = Path(words[0]).name, words[1:]
    if name == "command" and LOOKUPS & set(arguments[:1]):
        return False
    if name in WRAPPERS:
        start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS), None)
        return start is not None and bare_tmux_in_command(arguments[start:])
    if name == "tmux":
        return acts_on_the_inherited_server(arguments)
    script = shell_script(arguments) if name in SHELLS else " ".join(arguments) if name == "eval" else None
    return script is not None and has_bare_tmux(script)


def has_bare_tmux(source: str) -> bool:
    return any(bare_tmux_in_command(words) for words in commands_in(source))


def launcher_command() -> str:
    script = shlex.quote(str(Path(__file__).resolve().with_name("launch.py")))
    return f"python3 {script} start NAME --brief BRIEF, then status NAME and close NAME"


def refusal() -> str:
    return (
        "Refused: tmux with neither -S nor -L acts on the tmux server named in $TMUX, the one this session runs in, "
        "which other agents' sessions share; on December 11, 2026 a kill-server there ended every one of them. "
        "Name a server you started yourself: tmux -S PATH, with a socket path you created, or tmux -L NAME. "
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
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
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

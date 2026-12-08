# /// script
# requires-python = ">=3.15"
# dependencies = ["tree-sitter==0.27.0", "tree-sitter-bash==0.25.1"]
# ///
import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

import tree_sitter_bash
from tree_sitter import Language, Parser, Query, QueryCursor

RECORD = "WORKTREE_RECORD"
BASH = Language(tree_sitter_bash.language())
PARSER = Parser(BASH)
COMMANDS = Query(BASH, "(command) @command")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
WRAPPERS = frozenset({"timeout", "env", "nohup", "nice", "time", "command", "exec", "xargs", "stdbuf", "sudo"})
PROGRAMS = WRAPPERS | SHELLS | {"git", "eval"}
GIT_OPTIONS_WITH_A_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"})
GUARDED = frozenset({"add", "remove", "move"})
HELP = frozenset({"--help", "-h", "help"})


def split(command: str) -> list[str]:
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    return words[next((index for index, word in enumerate(words) if not ASSIGNMENT.fullmatch(word)), len(words)) :]


def commands_in(source: str) -> list[list[str]]:
    found = QueryCursor(COMMANDS).captures(PARSER.parse(source.encode()).root_node).get("command", [])
    return [split((command.text or b"").decode()) for command in found]


def git_subcommand(arguments: list[str]) -> list[str]:
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        index += 2 if arguments[index] in GIT_OPTIONS_WITH_A_VALUE else 1
    return arguments[index:]


def worktree_action(arguments: list[str]) -> str | None:
    subcommand = git_subcommand(arguments)
    if subcommand[:1] != ["worktree"] or HELP & set(subcommand):
        return None
    action = next(iter(subcommand[1:2]), None)
    return action if action in GUARDED else None


def shell_script(arguments: list[str]) -> str | None:
    flag = next((index for index, argument in enumerate(arguments) if argument.startswith("-") and "c" in argument[1:]), None)
    return arguments[flag + 1] if flag is not None and flag + 1 < len(arguments) else None


def command_actions(words: list[str]) -> list[str]:
    if not words:
        return []
    name, arguments = Path(words[0]).name, words[1:]
    if name in WRAPPERS:
        start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS), None)
        return [] if start is None else command_actions(arguments[start:])
    if name == "git":
        return [action] if (action := worktree_action(arguments)) else []
    script = shell_script(arguments) if name in SHELLS else " ".join(arguments) if name == "eval" else None
    return [] if script is None else raw_worktree_actions(script)


def raw_worktree_actions(source: str) -> list[str]:
    return [action for words in commands_in(source) for action in command_actions(words)]


def script_command() -> str:
    script = shlex.quote(str(Path(__file__).resolve().with_name("worktree.py")))
    return f"python3 {script} add TASK [--branch BRANCH], and later python3 {script} retire PATH"


def refusal(actions: list[str]) -> str | None:
    if not actions:
        return None
    why = (
        "git worktree remove deletes ignored files, such as a .env, and --force deletes uncommitted work, "
        "with no look at unpushed commits"
        if "remove" in actions
        else "a worktree made by hand can land anywhere, inside a checkout or outside the seat's worktree root"
    )
    return (
        f"Refused: git worktree {' and '.join(sorted(set(actions)))} by hand: {why}. "
        f"Use the catalog's worktree script instead: {script_command()}. "
        "It keeps worktrees under the seat's root and refuses to retire one that holds unsaved work, saying how to keep it. "
        "The rest of your task still stands: do this step with the script now."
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
        "command": command,
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"refuse-raw-worktree could not add its decision to {RECORD} ({path}): {error}\n")


def main() -> int:
    command = command_in(json.load(sys.stdin))
    reason = refusal(raw_worktree_actions(command))
    record(command, refused=reason is not None)
    if reason is not None:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        sys.stdout.write(json.dumps({"hookSpecificOutput": decision}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

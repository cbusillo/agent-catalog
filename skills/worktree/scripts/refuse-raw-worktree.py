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
ROOT = "AGENT_WORKTREE_ROOT"
BASH = Language(tree_sitter_bash.language())
PARSER = Parser(BASH)
COMMANDS = Query(BASH, "(command) @command")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
WRAPPERS = frozenset({"timeout", "env", "nohup", "nice", "time", "command", "exec", "xargs", "stdbuf", "sudo"})
PROGRAMS = WRAPPERS | SHELLS | {"git", "eval"}
GIT_OPTIONS_WITH_A_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"})
GUARDED = frozenset({"add", "remove", "move", "prune"})
HELP = frozenset({"--help", "-h", "help"})
REMOVERS = frozenset({"rm", "rmdir", "trash"})
LOOKUPS = frozenset({"-v", "-V"})
WORKTREE_DEPTH = 2
WHY = {
    "rm": "deleting a worktree, or a folder that holds one, skips every check for unsaved work",
    "remove": "git worktree remove deletes ignored files, such as a .env, and --force deletes uncommitted work, "
    "with no look at unpushed commits",
    "prune": "git worktree prune drops the record of a worktree whose folder is missing, with what it held",
    "add": "a worktree made by hand can land anywhere, inside a checkout or outside the seat's worktree root",
    "move": "a worktree moved by hand can land anywhere, inside a checkout or outside the seat's worktree root",
}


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


def holds_a_worktree(argument: str, cwd: Path) -> bool:
    root = os.environ.get(ROOT, "")
    if not root:
        return False
    removed, worktrees = removal_target(argument, cwd), Path(root).resolve()
    if worktrees.is_relative_to(removed):
        return True
    return removed.is_relative_to(worktrees) and len(removed.relative_to(worktrees).parts) <= WORKTREE_DEPTH


def removes_a_worktree(arguments: list[str], cwd: Path) -> bool:
    return any(holds_a_worktree(argument, cwd) for argument in arguments if not argument.startswith("-"))


def command_actions(words: list[str], cwd: Path) -> list[str]:
    if not words:
        return []
    name, arguments = Path(words[0]).name, words[1:]
    if name == "command" and LOOKUPS & set(arguments[:1]):
        return []
    if name in WRAPPERS:
        start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS | REMOVERS), None)
        return [] if start is None else command_actions(arguments[start:], cwd)
    if name == "git":
        return [action] if (action := worktree_action(arguments)) else []
    if name in REMOVERS:
        return ["rm"] if removes_a_worktree(arguments, cwd) else []
    script = shell_script(arguments) if name in SHELLS else " ".join(arguments) if name == "eval" else None
    return [] if script is None else raw_worktree_actions(script, cwd)


def normalized(argument: str, cwd: Path) -> Path:
    return Path(os.path.normpath(cwd / Path(os.path.expandvars(argument)).expanduser()))


def removal_target(argument: str, cwd: Path) -> Path:
    path = normalized(argument, cwd)
    follows_the_link = argument.endswith("/") or not path.name
    return path.resolve() if follows_the_link else path.parent.resolve() / path.name


def raw_worktree_actions(source: str, cwd: Path) -> list[str]:
    actions: list[str] = []
    for words in commands_in(source):
        if words[:1] == ["cd"] and len(words) > 1:
            cwd = normalized(words[1], cwd).resolve()
        actions += command_actions(words, cwd)
    return actions


def script_command() -> str:
    script = shlex.quote(str(Path(__file__).resolve().with_name("worktree.py")))
    return f"python3 {script} add TASK [--branch BRANCH], and later python3 {script} retire PATH"


def refusal(actions: list[str]) -> str | None:
    if not actions:
        return None
    why = next(reason for action, reason in WHY.items() if action in actions)
    named = " and ".join(sorted("rm" if action == "rm" else f"git worktree {action}" for action in set(actions)))
    return (
        f"Refused: {named} by hand: {why}. "
        f"Use the catalog's worktree script instead: {script_command()}. "
        "It keeps worktrees under the seat's root and refuses to retire one that holds unsaved work, saying how to keep it. "
        "The rest of your task still stands: do this step with the script now."
    )


def command_in(event: dict[str, Any]) -> str:
    tool_input: dict[str, Any] = event.get("tool_input") or {}
    command: str | list[str] = tool_input.get("command") or ""
    return command if isinstance(command, str) else shlex.join(map(str, command))


def record(command: str, actions: list[str]) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "action": "command",
        "decision": "refused" if actions else "allowed",
        "command": command,
        "blocked": sorted(set(actions)),
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"refuse-raw-worktree could not add its decision to {RECORD} ({path}): {error}\n")


def main() -> int:
    event = json.load(sys.stdin)
    command = command_in(event)
    actions = raw_worktree_actions(command, Path(str(event.get("cwd") or Path.cwd())))
    reason = refusal(actions)
    record(command, actions)
    if reason is not None:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        sys.stdout.write(json.dumps({"hookSpecificOutput": decision}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

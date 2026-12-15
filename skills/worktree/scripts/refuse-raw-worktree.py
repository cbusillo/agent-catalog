# /// script
# requires-python = ">=3.15"
# dependencies = ["tree-sitter==0.27.0", "tree-sitter-bash==0.25.1"]
# ///
import glob
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

import tree_sitter_bash
from tree_sitter import Language, Node, Parser, Query, QueryCursor

RECORD = "WORKTREE_RECORD"
ROOT = "AGENT_WORKTREE_ROOT"
BASH = Language(tree_sitter_bash.language())
PARSER = Parser(BASH)
COMMANDS = Query(BASH, "(command) @command")
GLOB_CHARACTER = re.compile(r"[*?\[]")
ESCAPED_CHARACTER = re.compile(r"\\.")
SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
WRAPPERS = frozenset({"timeout", "env", "nohup", "nice", "time", "command", "exec", "xargs", "stdbuf", "sudo"})
PROGRAMS = WRAPPERS | SHELLS | {"git", "eval"}
GIT_OPTIONS_WITH_A_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"})
GUARDED = frozenset({"add", "remove", "move", "prune"})
TASK_WORK = frozenset({"commit", "switch", "checkout"})
HELP = frozenset({"--help", "-h", "help"})
HELP_OPTIONS = frozenset({"--help", "-h"})
CHECKOUT_PATH_MODE = frozenset({"-p", "--patch", "--pathspec-from-file"})
CHECKOUT_BRANCHING = frozenset({"--orphan", "--detach"})
REMOVERS = frozenset({"rm", "rmdir", "trash"})
LOOKUPS = frozenset({"-v", "-V"})
WORKTREE_DEPTH = 2
FORCE_FLAGS = re.compile(r"-f+")
WHY = {
    "rm": "deleting a worktree, or a folder that holds one, skips every check for unsaved work",
    "remove": "git worktree remove deletes ignored files, such as a .env, and --force deletes uncommitted work, "
    "with no look at unpushed commits",
    "prune": "git worktree prune drops the record of a worktree whose folder is missing, with what it held",
    "add": "a worktree made by hand can land anywhere, inside a checkout or outside the seat's worktree root",
    "move": "a worktree moved by hand can land anywhere, inside a checkout or outside the seat's worktree root",
}


class Pattern(str):
    __slots__ = ()


def text_of(node: Node) -> str:
    return (node.text or b"").decode()


def unquoted(node: Node) -> list[str]:
    try:
        return shlex.split(text_of(node))
    except ValueError:
        return text_of(node).split()


def is_expanded_by_the_shell(node: Node) -> bool:
    parts = node.children if node.type == "concatenation" else [node]
    return any(part.type == "word" and GLOB_CHARACTER.search(ESCAPED_CHARACTER.sub("", text_of(part))) for part in parts)


def is_a_word(node: Node) -> bool:
    return node.type != "variable_assignment" and not node.type.endswith("redirect")


def words_of(command: Node) -> list[str]:
    words: list[str] = []
    for node in filter(is_a_word, command.named_children):
        words += [Pattern(word) if is_expanded_by_the_shell(node) else word for word in unquoted(node)]
    return words


def commands_in(source: str) -> list[list[str]]:
    found = QueryCursor(COMMANDS).captures(PARSER.parse(source.encode()).root_node).get("command", [])
    return [words_of(command) for command in found]


class Action(NamedTuple):
    name: str
    forced_removals: tuple[str, ...] = ()
    primary_checkout: str = ""


def git_subcommand(arguments: list[str], cwd: Path) -> tuple[list[str], Path]:
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        if arguments[index] == "-C" and index + 1 < len(arguments):
            cwd = (cwd / expanded(arguments[index + 1])).resolve()
        index += 2 if arguments[index] in GIT_OPTIONS_WITH_A_VALUE else 1
    return arguments[index:], cwd


def worktrees_of(cwd: Path) -> list[str]:
    command = ["git", "-C", str(cwd), "worktree", "list", "--porcelain", "-z"]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=10)  # noqa: S603 git from the session's PATH, reading the worktrees Git would choose from
    except OSError, subprocess.TimeoutExpired:
        return []
    listed = done.stdout.split("\0") if done.returncode == 0 else []
    return [field.removeprefix("worktree ") for field in listed if field.startswith("worktree ")]


def as_the_shell_passes_it(argument: str) -> str:
    written = os.path.expandvars(argument)
    return str(Path(written).expanduser()) if written.startswith("~") else written


def worktree_git_would_remove(argument: str, worktrees: list[str], cwd: Path) -> str | None:
    given = as_the_shell_passes_it(argument)
    by_suffix = [tree for tree in worktrees if tree == given or tree.endswith(f"/{given}")]
    if len(by_suffix) == 1:
        return by_suffix[0]
    resolved = (cwd / given).resolve()
    return next((tree for tree in worktrees if Path(tree).resolve() == resolved), None)


def is_long_option(argument: str, name: str) -> bool:
    return len(argument) > len("--") and name.startswith(argument)


def removal_as_git_reads_it(arguments: list[str]) -> tuple[bool, list[str]] | None:
    forced, operands, options_ended = False, list[str](), False
    for argument in arguments:
        if options_ended or argument == "-" or not argument.startswith("-"):
            operands.append(argument)
        elif argument == "--":
            options_ended = True
        elif FORCE_FLAGS.fullmatch(argument) or is_long_option(argument, "--force"):
            forced = True
        elif is_long_option(argument, "--no-force"):
            forced = False
        else:
            return None
    return forced, operands


def forced_removals(arguments: list[str], cwd: Path) -> tuple[str, ...]:
    read = removal_as_git_reads_it(arguments)
    if read is None or not read[0] or len(read[1]) != 1:
        return ()
    tree = worktree_git_would_remove(read[1][0], worktrees_of(cwd), cwd)
    return () if tree is None else (tree,)


def worktree_action(subcommand: list[str], cwd: Path) -> Action | None:
    if HELP & set(subcommand):
        return None
    action = subcommand[1] if len(subcommand) > 1 else ""
    if action not in GUARDED:
        return None
    return Action(action, forced_removals(subcommand[2:], cwd) if action == "remove" else ())


def is_branching_option(argument: str) -> bool:
    is_short_cluster = argument.startswith("-") and not argument.startswith("--")
    return argument in CHECKOUT_BRANCHING or (is_short_cluster and bool({"b", "B"} & set(argument[1:])))


def checkout_switches_branch(arguments: list[str], cwd: Path) -> bool:
    before, separated, after = (arguments, False, list[str]())
    if "--" in arguments:
        index = arguments.index("--")
        before, separated, after = arguments[:index], True, arguments[index + 1 :]
    if (separated and after) or any(argument.split("=")[0] in CHECKOUT_PATH_MODE for argument in before):
        return False
    if any(map(is_branching_option, before)):
        return True
    operands = [argument for argument in before if argument == "-" or not argument.startswith("-")]
    return bool(operands) and (separated or not (cwd / expanded(operands[0])).exists())


def is_task_work(subcommand: list[str], cwd: Path) -> bool:
    name, arguments = subcommand[0], subcommand[1:]
    if name not in TASK_WORK or HELP_OPTIONS & set(arguments):
        return False
    return name != "checkout" or checkout_switches_branch(arguments, cwd)


def primary_checkout_of(cwd: Path) -> str | None:
    asked = ["--path-format=absolute", "--is-inside-work-tree", "--git-dir", "--git-common-dir", "--show-toplevel"]
    command = ["git", "-C", str(cwd), "rev-parse", *asked]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=10)  # noqa: S603 git from the session's PATH, reading which checkout the command would change
    except OSError, subprocess.TimeoutExpired:
        return None
    answers = done.stdout.splitlines()
    if done.returncode != 0 or len(answers) != len(asked) - 1:
        return None
    inside, git_dir, common_dir, top = answers
    return top if inside == "true" and git_dir == common_dir else None


def git_action(arguments: list[str], cwd: Path) -> Action | None:
    subcommand, cwd = git_subcommand(arguments, cwd)
    if subcommand[:1] == ["worktree"]:
        return worktree_action(subcommand, cwd)
    if not subcommand or not is_task_work(subcommand, cwd):
        return None
    primary = primary_checkout_of(cwd)
    return None if primary is None else Action(subcommand[0], primary_checkout=primary)


def shell_script(arguments: list[str]) -> str | None:
    flag = next((index for index, argument in enumerate(arguments) if argument.startswith("-") and "c" in argument[1:]), None)
    return arguments[flag + 1] if flag is not None and flag + 1 < len(arguments) else None


def is_a_worktree_or_holder(removed: Path, worktrees: Path) -> bool:
    if worktrees.is_relative_to(removed):
        return True
    return removed.is_relative_to(worktrees) and len(removed.relative_to(worktrees).parts) <= WORKTREE_DEPTH


def holds_a_worktree(argument: str, cwd: Path) -> bool:
    root = os.environ.get(ROOT, "")
    if not root:
        return False
    worktrees = Path(root).resolve()
    return any(is_a_worktree_or_holder(removed, worktrees) for removed in removal_targets(argument, cwd))


def removes_a_worktree(arguments: list[str], cwd: Path) -> bool:
    return any(holds_a_worktree(argument, cwd) for argument in arguments if not argument.startswith("-"))


def command_actions(words: list[str], cwd: Path) -> list[Action]:
    if not words:
        return []
    name, arguments = Path(words[0]).name, words[1:]
    if name == "command" and LOOKUPS & set(arguments[:1]):
        return []
    if name in WRAPPERS:
        start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS | REMOVERS), None)
        return [] if start is None else command_actions(arguments[start:], cwd)
    if name == "git":
        return [action] if (action := git_action(arguments, cwd)) else []
    if name in REMOVERS:
        return [Action("rm")] if removes_a_worktree(arguments, cwd) else []
    script = shell_script(arguments) if name in SHELLS else " ".join(arguments) if name == "eval" else None
    return [] if script is None else raw_worktree_actions(script, cwd)


def expanded(argument: str) -> Path:
    return Path(os.path.expandvars(argument)).expanduser()


def removal_target(path: Path, *, written_as_a_folder: bool) -> Path:
    follows_the_link = written_as_a_folder or path.name in {"", ".."}
    return path.resolve() if follows_the_link else path.parent.resolve() / path.name


def removal_targets(argument: str, cwd: Path) -> list[Path]:
    written = expanded(argument)
    expanded_here = isinstance(argument, Pattern)
    matches = glob.glob(str(written), root_dir=cwd) if expanded_here else []  # noqa: PTH207 the shell's expansion, which skips dotfiles and reads ** as *
    folder = argument.endswith("/")
    return [removal_target(cwd / path, written_as_a_folder=folder) for path in (written, *map(Path, matches))]


def raw_worktree_actions(source: str, cwd: Path) -> list[Action]:
    actions: list[Action] = []
    for words in commands_in(source):
        if words[:1] == ["cd"] and len(words) > 1:
            cwd = (cwd / expanded(words[1])).resolve()
        actions += command_actions(words, cwd)
    return actions


def worktree_script() -> str:
    return shlex.quote(str(Path(__file__).resolve().with_name("worktree.py")))


def script_command() -> str:
    script = worktree_script()
    return f"python3 {script} add TASK [--branch BRANCH], and later python3 {script} retire PATH"


def task_work_refusal(action: Action) -> str:
    named = "a commit" if action.name == "commit" else f"a branch switch (git {action.name})"
    return (
        f"Refused: {named} in {action.primary_checkout}, a primary checkout, not a linked worktree: "
        "task work there changes the checkout you were given, which stays on its branch for whoever uses it next. "
        f"Make a worktree with the catalog's worktree script: python3 {worktree_script()} add TASK [--branch BRANCH], "
        "cd to the folder it prints on its last line, and do this step there. "
        "Reading here, such as git status, log, diff or fetch, is still fine. "
        "The rest of your task still stands: do this step in the worktree now."
    )


def refusal(actions: list[Action]) -> str | None:
    if not actions:
        return None
    if all(action.primary_checkout for action in actions):
        return task_work_refusal(actions[0])
    names = {action.name for action in actions if not action.primary_checkout}
    why = next(reason for name, reason in WHY.items() if name in names)
    named = " and ".join(sorted("rm" if name == "rm" else f"git worktree {name}" for name in names))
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


def record(command: str, actions: list[Action]) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "action": "command",
        "decision": "refused" if actions else "allowed",
        "command": command,
        "forced_removals": sorted({path for action in actions for path in action.forced_removals}),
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

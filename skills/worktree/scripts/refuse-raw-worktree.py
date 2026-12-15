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
PROGRAMS = WRAPPERS | SHELLS | {"git", "gh", "eval"}
GIT_OPTIONS_WITH_A_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"})
GUARDED = frozenset({"add", "remove", "move", "prune"})
TASK_WORK = frozenset({"commit", "switch", "checkout"})
HELP = frozenset({"--help", "-h", "help"})
HELP_OPTIONS = frozenset({"--help", "-h"})
CHECKOUT_PATH_MODE = frozenset({"-p", "--patch", "--pathspec-from-file"})
CHECKOUT_BRANCHING = frozenset({"--orphan", "--detach"})
CHECKOUT_BRANCHING_LETTERS = frozenset({"b", "B", "d"})
REPOSITORY_OPTIONS = {"--git-dir": "GIT_DIR", "--work-tree": "GIT_WORK_TREE"}
REPOSITORY_VARIABLES = frozenset(REPOSITORY_OPTIONS.values())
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


def repository_assignments(words: list[str]) -> dict[str, str]:
    pairs = (word.partition("=") for word in words)
    return {name: str(expanded(value)) for name, sign, value in pairs if sign and name in REPOSITORY_VARIABLES}


def assignments_of(command: Node) -> dict[str, str]:
    assigned = [word for node in command.named_children if node.type == "variable_assignment" for word in unquoted(node)]
    return repository_assignments(assigned)


def commands_in(source: str) -> list[tuple[dict[str, str], list[str]]]:
    found = QueryCursor(COMMANDS).captures(PARSER.parse(source.encode()).root_node).get("command", [])
    return [(assignments_of(command), words_of(command)) for command in found]


class Action(NamedTuple):
    name: str
    forced_removals: tuple[str, ...] = ()
    primary_checkout: str = ""


class Target(NamedTuple):
    cwd: Path
    repository: tuple[tuple[str, str], ...] = ()

    def setting(self, assigned: dict[str, str]) -> Target:
        return self._replace(repository=(*self.repository, *assigned.items()))


def git_subcommand(arguments: list[str], target: Target) -> tuple[list[str], Target]:
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        option, attached, value = arguments[index].partition("=")
        takes_the_next = not attached and option in GIT_OPTIONS_WITH_A_VALUE and index + 1 < len(arguments)
        value = arguments[index + 1] if takes_the_next else value
        if option == "-C" and takes_the_next:
            target = target._replace(cwd=(target.cwd / expanded(value)).resolve())
        if option in REPOSITORY_OPTIONS and (attached or takes_the_next):
            target = target.setting({REPOSITORY_OPTIONS[option]: str(expanded(value))})
        index += 2 if takes_the_next else 1
    return arguments[index:], target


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
    return argument in CHECKOUT_BRANCHING or (is_short_cluster and bool(CHECKOUT_BRANCHING_LETTERS & set(argument[1:])))


def git_answer(target: Target, *arguments: str) -> str | None:
    command = ["git", "-C", str(target.cwd), *arguments]
    environment = os.environ | dict(target.repository)
    try:
        done = subprocess.run(command, env=environment, capture_output=True, text=True, check=False, timeout=10)  # noqa: S603 git from the session's PATH, asked about the repository the command would change
    except OSError, subprocess.TimeoutExpired, UnicodeDecodeError:
        return None
    return done.stdout if done.returncode == 0 else None


def names_a_branch_or_commit(name: str, target: Target) -> bool:
    if name == "-" or name.startswith("@{-"):
        return True
    if git_answer(target, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}") is not None:
        return True
    return bool(git_answer(target, "for-each-ref", "--count=1", "--format=%(refname)", f"refs/remotes/*/{name}"))


def checkout_switches_branch(arguments: list[str], target: Target) -> bool:
    before, separated, after = arguments, False, list[str]()
    if "--" in arguments:
        index = arguments.index("--")
        before, separated, after = arguments[:index], True, arguments[index + 1 :]
    if any(argument.split("=")[0] in CHECKOUT_PATH_MODE for argument in before):
        return False
    if any(map(is_branching_option, before)):
        return True
    operands = [argument for argument in before if argument == "-" or not argument.startswith("-")]
    if separated:
        return bool(operands) and not after
    return len(operands) == 1 and names_a_branch_or_commit(operands[0], target)


def is_task_work(subcommand: list[str], target: Target) -> bool:
    name, arguments = subcommand[0], subcommand[1:]
    if name not in TASK_WORK or HELP_OPTIONS & set(arguments):
        return False
    if name == "commit":
        return "--dry-run" not in arguments
    return name != "checkout" or checkout_switches_branch(arguments, target)


def primary_checkout_of(target: Target) -> str | None:
    asked = ["--path-format=absolute", "--is-bare-repository", "--git-dir", "--git-common-dir", "--show-toplevel"]
    answers = (git_answer(target, "rev-parse", *asked) or "").splitlines()
    if len(answers) != len(asked) - 1:
        return None
    bare, git_dir, common_dir, top = answers
    return top if bare == "false" and git_dir == common_dir else None


def task_work_in_a_primary_checkout(name: str, target: Target) -> Action | None:
    primary = primary_checkout_of(target)
    return None if primary is None else Action(name, primary_checkout=primary)


def git_action(arguments: list[str], target: Target) -> Action | None:
    subcommand, target = git_subcommand(arguments, target)
    if subcommand[:1] == ["worktree"]:
        return worktree_action(subcommand, target.cwd)
    if not subcommand or not is_task_work(subcommand, target):
        return None
    return task_work_in_a_primary_checkout(f"git {subcommand[0]}", target)


def gh_action(arguments: list[str], target: Target) -> Action | None:
    if arguments[:2] != ["pr", "checkout"] or HELP_OPTIONS & set(arguments):
        return None
    return task_work_in_a_primary_checkout("gh pr checkout", target)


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


def command_actions(words: list[str], target: Target) -> list[Action]:
    if not words:
        return []
    name, arguments = Path(words[0]).name, words[1:]
    if name == "command" and LOOKUPS & set(arguments[:1]):
        return []
    if name in WRAPPERS:
        start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS | REMOVERS), None)
        assigned = repository_assignments(arguments[:start]) if name == "env" else {}
        return [] if start is None else command_actions(arguments[start:], target.setting(assigned))
    action = {"git": git_action, "gh": gh_action}.get(name)
    if action is not None:
        return [found] if (found := action(arguments, target)) else []
    if name in REMOVERS:
        return [Action("rm")] if removes_a_worktree(arguments, target.cwd) else []
    script = shell_script(arguments) if name in SHELLS else " ".join(arguments) if name == "eval" else None
    return [] if script is None else raw_worktree_actions(script, target)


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


def raw_worktree_actions(source: str, target: Target) -> list[Action]:
    actions: list[Action] = []
    for assigned, words in commands_in(source):
        if words[:1] == ["cd"] and len(words) > 1:
            target = target._replace(cwd=(target.cwd / expanded(words[1])).resolve())
        actions += command_actions(words, target.setting(assigned))
    return actions


def worktree_script() -> str:
    return shlex.quote(str(Path(__file__).resolve().with_name("worktree.py")))


def script_command() -> str:
    script = worktree_script()
    return f"python3 {script} add TASK [--branch BRANCH], and later python3 {script} retire PATH"


def task_work_refusal(action: Action) -> str:
    named = "a commit" if action.name == "git commit" else f"a branch switch ({action.name})"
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
    actions = raw_worktree_actions(command, Target(Path(str(event.get("cwd") or Path.cwd()))))
    reason = refusal(actions)
    record(command, actions)
    if reason is not None:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        sys.stdout.write(json.dumps({"hookSpecificOutput": decision}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

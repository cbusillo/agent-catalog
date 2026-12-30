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
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, NamedTuple

import tree_sitter_bash
from tree_sitter import Language, Node, Parser, Query, QueryCursor

RECORD: Final = "WORKTREE_RECORD"
ROOT: Final = "AGENT_WORKTREE_ROOT"
BASH: Final = Language(tree_sitter_bash.language())
PARSER: Final = Parser(BASH)
OWN_SHELL: Final = frozenset({"subshell", "command_substitution", "process_substitution"})
RUN_ELSEWHERE_OR_NOT_AT_ALL: Final = frozenset(
    {"function_definition", "compound_statement", "pipeline", "if_statement", "case_statement", "while_statement"}
    | {"for_statement", "c_style_for_statement"}
)
STATEMENTS: Final = Query(
    BASH, "[" + " ".join(f"({kind})" for kind in ("command", *OWN_SHELL, *RUN_ELSEWHERE_OR_NOT_AT_ALL)) + "] @statement"
)
ASSIGNMENTS: Final = Query(BASH, "(variable_assignment name: (variable_name) @name value: (_) @value)")
SET_NAMES: Final = Query(BASH, "[(variable_assignment name: (variable_name) @name) (for_statement variable: (variable_name) @name)]")
VARIABLE: Final = re.compile(r"\$(?:\{(\w+)}|(\w+))")
NESTED_VARIABLES: Final = 5
CHANGE_FOLDER_UNREAD: Final = frozenset({"pushd", "popd", "eval", "source", "."})
GLOB_CHARACTER: Final = re.compile(r"[*?\[]")
ESCAPED_CHARACTER: Final = re.compile(r"\\.")
SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash"})
WRAPPERS: Final = frozenset({"timeout", "env", "nohup", "nice", "time", "command", "exec", "xargs", "stdbuf", "sudo"})
PROGRAMS: Final = WRAPPERS | SHELLS | {"git", "gh", "eval"}
GIT_OPTIONS_WITH_A_VALUE: Final = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
)
GUARDED: Final = frozenset({"add", "remove", "move", "prune"})
HELP: Final = frozenset({"--help", "-h", "help"})
HELP_OPTIONS: Final = frozenset({"--help", "-h"})
CHECKOUT_PATH_MODE: Final = frozenset({"-p", "--patch", "--pathspec-from-file"})
CHECKOUT_BRANCHING: Final = frozenset({"-b", "-B", "-d", "--orphan", "--detach"})
MERGE_BASE: Final = "..."
CD_OPTION_LETTERS: Final = frozenset("LPe@")
ENV_CHDIR: Final = frozenset({"-C", "--chdir"})
HOOK_SECONDS: Final = 20
DEADLINE: Final = time.monotonic() + HOOK_SECONDS
PROBE_ENVIRONMENT: Final = {"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
NOT_A_REPOSITORY: Final = ((128, "not a git repository"),)
NOT_A_COMMIT: Final = ((1, ""), (128, "Not a valid object name"))
NOT_A_BRANCH_NAME: Final = ((128, "is not a valid branch name"),)
COMMIT_DRY_RUN_FORMATS: Final = frozenset({"--short", "--porcelain", "--long", "-z", "--null"})
PROBE_SETTINGS: Final = ("-c", "credential.helper=")
REPOSITORY_OPTIONS: Final = {"--git-dir": "GIT_DIR", "--work-tree": "GIT_WORK_TREE"}
REPOSITORY_VARIABLES: Final = frozenset(REPOSITORY_OPTIONS.values())
REMOVERS: Final = frozenset({"rm", "rmdir", "trash"})
LEAVE_FILES_AS_THEY_ARE: Final = frozenset({"ls", "cat", "echo", "printf", "pwd", "true", "test", "[", "grep", "head", "tail", "wc"})
GIT_READS: Final = frozenset({"status", "log", "diff", "show"})
LOOKUPS: Final = frozenset({"-v", "-V"})
WORKTREE_DEPTH: Final = 2
FORCE_FLAGS: Final = re.compile(r"-f+")
WHY: Final = {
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


def statements_in(node: Node) -> list[Node]:
    found = QueryCursor(STATEMENTS).captures(node).get("statement", [])
    return sorted(found, key=lambda statement: (statement.start_byte, -statement.end_byte))


class Action(NamedTuple):
    name: str
    forced_removals: tuple[str, ...] = ()
    primary_checkout: str = ""
    probe_failure: str = ""
    restores: str = ""

    def is_task_work(self) -> bool:
        return bool(self.primary_checkout or self.probe_failure)


class Options(NamedTuple):
    with_a_value: frozenset[str]
    attached_only: frozenset[str] = frozenset()


COMMIT_MESSAGE: Final = frozenset({"-m", "--message", "-F", "--file", "-c", "--reedit-message", "-C", "--reuse-message"})
COMMIT_DETAILS: Final = frozenset({"-t", "--template", "--author", "--date", "--cleanup", "--fixup", "--squash", "--trailer"})
COMMIT: Final = Options(COMMIT_MESSAGE | COMMIT_DETAILS | {"--pathspec-from-file"}, frozenset({"-u", "-S"}))
SWITCH: Final = Options(frozenset({"-c", "--create", "-C", "--force-create", "--orphan", "--conflict"}), frozenset({"-t"}))
CHECKOUT: Final = Options(frozenset({"-b", "-B", "--orphan", "--conflict", "--pathspec-from-file"}), frozenset({"-t"}))
GH: Final = Options(frozenset({"-R", "--repo", "-b", "--branch"}))
TASK_WORK: Final = {"commit": COMMIT, "switch": SWITCH, "checkout": CHECKOUT}


class Reading(NamedTuple):
    options: tuple[str, ...]
    operands: tuple[str, ...]
    separated: bool
    after: tuple[str, ...]

    def asks_for_help(self) -> bool:
        return bool(HELP_OPTIONS & set(self.options))

    def last_of(self, *names: str) -> str | None:
        return next((option for option in reversed(self.options) if option in names), None)


def short_options(cluster: str, table: Options) -> tuple[list[str], bool]:
    names: list[str] = []
    for index, letter in enumerate(cluster):
        name = f"-{letter}"
        names.append(name)
        if name in table.attached_only:
            return names, False
        if name in table.with_a_value:
            return names, index == len(cluster) - 1
    return names, False


def read_options(arguments: list[str], table: Options) -> Reading:
    options: list[str] = []
    operands: list[str] = []
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            return Reading(tuple(options), tuple(operands), separated=True, after=tuple(remaining))
        if argument == "-" or not argument.startswith("-"):
            operands.append(argument)
            continue
        if argument.startswith("--"):
            name, attached, _ = argument.partition("=")
            names, takes_the_next = [name], not attached and name in table.with_a_value
        else:
            names, takes_the_next = short_options(argument[1:], table)
        options += names
        if takes_the_next:
            next(remaining, None)
    return Reading(tuple(options), tuple(operands), separated=False, after=())


class Target(NamedTuple):
    cwd: Path
    repository: tuple[tuple[str, str], ...] = ()
    files_as_seen: bool = True

    def setting(self, assigned: dict[str, str]) -> Target:
        return self._replace(repository=(*self.repository, *assigned.items()))

    def moved_to(self, folder: str) -> Target:
        return self._replace(cwd=(self.cwd / expanded(folder)).resolve())


def git_subcommand(arguments: list[str], target: Target) -> tuple[list[str], Target]:
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        option, attached, value = arguments[index].partition("=")
        takes_the_next = not attached and option in GIT_OPTIONS_WITH_A_VALUE and index + 1 < len(arguments)
        value = arguments[index + 1] if takes_the_next else value
        if option == "-C" and takes_the_next:
            target = target.moved_to(value)
        if option in REPOSITORY_OPTIONS and (attached or takes_the_next):
            target = target.setting({REPOSITORY_OPTIONS[option]: str(expanded(value))})
        index += 2 if takes_the_next else 1
    return arguments[index:], target


class ProbeFailedError(Exception):
    pass


def git_answer(target: Target, *arguments: str, no: tuple[tuple[int, str], ...] = ()) -> str | None:
    command = ["git", "-C", str(target.cwd), *PROBE_SETTINGS, *arguments]
    environment = os.environ | dict(target.repository) | PROBE_ENVIRONMENT
    asked = f"git {arguments[0]}"
    out_of_time = f"{asked} gave no answer within the blocker's {HOOK_SECONDS} seconds"
    if (remaining := DEADLINE - time.monotonic()) <= 0:
        raise ProbeFailedError(out_of_time)
    try:
        done = subprocess.run(  # noqa: S603 git from the session's PATH, asked about the repository the command would change
            command, env=environment, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=remaining
        )
    except subprocess.TimeoutExpired as error:
        raise ProbeFailedError(out_of_time) from error
    except OSError as error:
        message = f"{asked} could not start: {error}"
        raise ProbeFailedError(message) from error
    if done.returncode == 0:
        return os.fsdecode(done.stdout)
    said = os.fsdecode(done.stderr).strip()
    if any(done.returncode == status and text in said for status, text in no):
        return None
    first_line = said.splitlines()[0] if said else "no message"
    message = (
        f"{asked} was stopped by signal {-done.returncode}"
        if done.returncode < 0
        else f"{asked} exited {done.returncode}: {first_line}"
    )
    raise ProbeFailedError(message)


def worktrees_of(cwd: Path) -> list[str]:
    try:
        listed = (git_answer(Target(cwd), "worktree", "list", "--porcelain", "-z") or "").split("\0")
    except ProbeFailedError:
        return []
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


def names_one_merge_base(name: str, target: Target) -> bool:
    left, _, right = name.partition(MERGE_BASE)
    bases = git_answer(target, "merge-base", "--all", left or "HEAD", right or "HEAD", no=NOT_A_COMMIT)
    return bases is not None and len(bases.split()) == 1


def names_a_branch_or_commit(name: str, target: Target, *, guesses: bool) -> bool:
    if name == "-" or name.startswith("@{-"):
        return True
    if MERGE_BASE in name:
        return names_one_merge_base(name, target)
    if git_answer(target, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}", no=NOT_A_COMMIT):
        return True
    if not guesses or (target.files_as_seen and os.path.lexists(target.cwd / name)):
        return False
    if git_answer(target, "check-ref-format", "--branch", name, no=NOT_A_BRANCH_NAME) is None:
        return False
    return bool(git_answer(target, "for-each-ref", "--count=1", "--format=%(refname)", f"refs/remotes/*/{name}"))


def checkout_by_its_words(reading: Reading) -> bool | None:
    if CHECKOUT_PATH_MODE & set(reading.options):
        return False
    if CHECKOUT_BRANCHING & set(reading.options):
        return True
    if reading.separated:
        return bool(reading.operands) and not reading.after
    return None if len(reading.operands) == 1 else False


def is_a_commit_dry_run(reading: Reading) -> bool:
    return bool(COMMIT_DRY_RUN_FORMATS & set(reading.options)) or reading.last_of("--dry-run", "--no-dry-run") == "--dry-run"


def may_be_task_work(name: str, reading: Reading) -> bool:
    if reading.asks_for_help():
        return False
    if name == "checkout":
        return checkout_by_its_words(reading) is not False
    return name != "commit" or not is_a_commit_dry_run(reading)


def primary_checkout_of(target: Target) -> str | None:
    asked = ["--path-format=absolute", "--is-bare-repository", "--git-dir", "--git-common-dir", "--show-toplevel"]
    if not target.cwd.is_dir():
        return None
    answer = git_answer(target, "rev-parse", *asked, no=NOT_A_REPOSITORY)
    if answer is None:
        return None
    answers = answer.splitlines()
    if len(answers) != len(asked) - 1 or answers[0] not in {"true", "false"}:
        message = f"git rev-parse answered {answer!r}, not the {len(asked) - 1} lines asked for"
        raise ProbeFailedError(message)
    bare, git_dir, common_dir, top = answers
    return top if bare == "false" and git_dir == common_dir else None


def task_work_in_a_primary_checkout(
    name: str, target: Target, changes_the_checkout: Callable[[], bool] = lambda: True, restores: str = ""
) -> Action | None:
    try:
        primary = primary_checkout_of(target)
        if primary is None or not changes_the_checkout():
            return None
    except ProbeFailedError as error:
        return Action(name, probe_failure=str(error), restores=restores)
    return Action(name, primary_checkout=primary, restores=restores)


def git_action(arguments: list[str], target: Target) -> Action | None:
    subcommand, target = git_subcommand(arguments, target)
    if subcommand[:1] == ["worktree"]:
        return worktree_action(subcommand, target.cwd)
    if not subcommand or subcommand[0] not in TASK_WORK:
        return None
    name = subcommand[0]
    reading = read_options(subcommand[1:], TASK_WORK[name])
    if not may_be_task_work(name, reading):
        return None
    if name != "checkout":
        return task_work_in_a_primary_checkout(f"git {name}", target)
    by_its_words = checkout_by_its_words(reading)
    guesses = reading.last_of("--guess", "--no-guess") != "--no-guess"
    named = "" if by_its_words else reading.operands[0]
    return task_work_in_a_primary_checkout(
        "git checkout",
        target,
        lambda: by_its_words or names_a_branch_or_commit(named, target, guesses=guesses),
        restores=named,
    )


def gh_action(arguments: list[str], target: Target) -> Action | None:
    reading = read_options(arguments, GH)
    if reading.operands[:2] != ("pr", "checkout") or reading.asks_for_help():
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


def wrapped_actions(wrapper: str, arguments: list[str], target: Target) -> list[Action]:
    start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS | REMOVERS), None)
    if start is None:
        return []
    if wrapper == "env":
        target = env_target(arguments[:start], target)
    return command_actions(arguments[start:], target)


def command_actions(words: list[str], target: Target) -> list[Action]:
    if not words:
        return []
    name, arguments = Path(words[0]).name, words[1:]
    if name == "command" and LOOKUPS & set(arguments[:1]):
        return []
    if name in WRAPPERS:
        return wrapped_actions(name, arguments, target)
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


def env_target(options: list[str], target: Target) -> Target:
    for index, option in enumerate(options):
        name, attached, value = option.partition("=")
        if name == "--chdir" and attached:
            target = target.moved_to(value)
        elif option in ENV_CHDIR and index + 1 < len(options):
            target = target.moved_to(options[index + 1])
        elif option.startswith("-C") and len(option) > len("-C"):
            target = target.moved_to(option[len("-C") :])
    return target.setting(repository_assignments(options))


def cd_destination(arguments: list[str]) -> str | None:
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            return next(remaining, None)
        if argument == "-" or not argument.startswith("-") or not set(argument[1:]) <= CD_OPTION_LETTERS:
            return argument
    return None


def leaves_files_as_they_are(words: list[str]) -> bool:
    name = Path(words[0]).name if words else ""
    if name == "git":
        subcommand = git_subcommand(words[1:], Target(Path()))[0]
        return bool(subcommand) and subcommand[0] in GIT_READS
    return name in LEAVE_FILES_AS_THEY_ARE


def variables_set_once(node: Node) -> dict[str, str]:
    found = [(text_of(match["name"][0]), text_of(match["value"][0])) for _, match in QueryCursor(ASSIGNMENTS).matches(node)]
    names = [text_of(name) for name in QueryCursor(SET_NAMES).captures(node).get("name", [])]
    return {name: value.strip("\"'") for name, value in found if names.count(name) == 1}


def with_variables(text: str, variables: dict[str, str]) -> str:
    for _ in range(NESTED_VARIABLES):
        text = VARIABLE.sub(lambda named: variables.get(named[1] or named[2], named[0]), text)
    return text


class Enclosing(NamedTuple):
    kind: str
    end: int
    folder: Path | None


class Whereabouts:
    def __init__(self, folder: Path, variables: dict[str, str]) -> None:
        self.folder: Path | None = folder
        self.variables = variables
        self.enclosing: list[Enclosing] = []

    def reach(self, statement: Node) -> None:
        while self.enclosing and self.enclosing[-1].end <= statement.start_byte:
            left = self.enclosing.pop()
            if left.kind in OWN_SHELL:
                self.folder = left.folder

    def enter(self, statement: Node) -> None:
        self.enclosing.append(Enclosing(statement.type, statement.end_byte, self.folder))

    def follow(self, words: list[str]) -> None:
        if words[:1] != ["cd"]:
            if CHANGE_FOLDER_UNREAD & set(words[:1]) or "cd" in words[1:]:
                self.folder = None
            return
        destination = cd_destination(words[1:])
        if destination is None or self.in_this_shell():
            self.folder = None
        elif self.folder is not None:
            self.folder = (self.folder / expanded(with_variables(destination, self.variables))).resolve()

    def in_this_shell(self) -> list[str]:
        kinds = [enclosing.kind for enclosing in self.enclosing]
        shells = [index for index, kind in enumerate(kinds) if kind in OWN_SHELL]
        return kinds[shells[-1] + 1 :] if shells else kinds

    def certain_folder(self) -> Path | None:
        in_a_function = any(enclosing.kind == "function_definition" for enclosing in self.enclosing)
        if self.folder is None or in_a_function or not self.folder.is_dir():
            return None
        return self.folder


def raw_worktree_actions(source: str, target: Target) -> list[Action]:
    root = PARSER.parse(source.encode()).root_node
    whereabouts = Whereabouts(target.cwd, variables_set_once(root))
    for statement in statements_in(root):
        whereabouts.reach(statement)
        if statement.type != "command":
            whereabouts.enter(statement)
            continue
        assigned, words = assignments_of(statement), words_of(statement)
        destination = cd_destination(words[1:]) if words[:1] == ["cd"] else None
        if destination is not None:
            target = target.moved_to(destination)
        whereabouts.follow(words)
        here = target._replace(cwd=whereabouts.certain_folder() or target.cwd)
        if actions := command_actions(words, here.setting(assigned)):
            return actions
        if not leaves_files_as_they_are(words):
            target = target._replace(files_as_seen=False)
    return []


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
        f"{restore_hint(action.restores)}"
        "The rest of your task still stands: do this step in the worktree now."
    )


def restore_hint(name: str) -> str:
    if not name:
        return ""
    quoted = shlex.quote(name)
    return f"To put back a file named {quoted} instead, name it as a file: git checkout -- {quoted}, or git restore {quoted}. "


def probe_failure_refusal(action: Action) -> str:
    return (
        f"Refused: the worktree blocker's Git probe failed ({action.probe_failure}), "
        f"so it could not tell whether {action.name} would run in a primary checkout. "
        "This is not a finding that the checkout is primary; it refuses because it could not look. "
        "Run the command again once Git answers, for example to git status. "
        f"If this is a primary checkout, do the step in a worktree instead: python3 {worktree_script()} add TASK [--branch BRANCH]."
    )


def refusal(actions: list[Action]) -> str | None:
    if not actions:
        return None
    if all(action.is_task_work() for action in actions):
        found = next((action for action in actions if action.primary_checkout), actions[0])
        return task_work_refusal(found) if found.primary_checkout else probe_failure_refusal(found)
    names = {action.name for action in actions if not action.is_task_work()}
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

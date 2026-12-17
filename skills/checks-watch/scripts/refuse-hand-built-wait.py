# /// script
# requires-python = ">=3.15"
# dependencies = ["tree-sitter==0.27.0", "tree-sitter-bash==0.25.1"]
# ///
import json
import os
import re
import shlex
import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import dropwhile
from pathlib import Path
from typing import Any, Final, NamedTuple, TypeGuard

import tree_sitter_bash
from tree_sitter import Language, Node, Parser

RECORD: Final = "CHECKS_WATCH_BLOCKER_RECORD"
PARSER: Final = Parser(Language(tree_sitter_bash.language()))
SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash"})
FETCHERS: Final = frozenset({"curl", "wget", "http", "https"})
WRAPPER_OPTIONS_WITH_A_VALUE: Final = {
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-P", "-L", "-U", "-a", "--argv0"}),
    "nohup": frozenset[str](),
    "nice": frozenset({"-n", "--adjustment"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "command": frozenset[str](),
    "exec": frozenset({"-a"}),
    "xargs": frozenset({"-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-S", "-s"})
    | frozenset({"--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars", "--process-slot-var"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "watch": frozenset({"-n", "--interval", "-q", "--equexit"}),
}
SPLIT_STRING: Final = frozenset({"-S", "--split-string"})
LOOKUP_ONLY: Final = frozenset({"-v", "-V"})
ENVIRONMENT_ASSIGNMENT: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
LOOPS: Final = frozenset({"while_statement", "for_statement", "c_style_for_statement"})
PULL_REQUEST_READS: Final = frozenset({"view", "checks", "status", "list"})
HELP: Final = frozenset({"--help", "-h", "help"})
PULL_REQUEST_ENDPOINT: Final = re.compile(
    r"(?:^|/)repos/[^/?#]+/[^/?#]+/"
    r"(?:pulls|check-runs|check-suites|statuses|commits/[^/?#]+/(?:check-runs|check-suites|status|statuses))(?:[/?#]|$)"
)
READ_OPTIONS_WITH_A_VALUE: Final = frozenset("adinNptu")
EXCLUSIVE_ARMS: Final = frozenset({"elif_clause", "else_clause"})
GRAPHQL_READ: Final = re.compile(r"pullRequest|statusCheckRollup|checkSuites|checkRuns")
SHELL_SCRIPT_FLAG: Final = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
PIN: Final = "--match-head-commit"
REPO: Final = "--repo"
HELP_FLAG: Final = "--help"
DISABLE_AUTO: Final = "--disable-auto"
MERGE: Final = ("pr", "merge")
GH_SHORT_FLAGS: Final = {"-R": REPO, "-h": HELP_FLAG, "-t": "--subject", "-b": "--body", "-F": "--body-file", "-A": "--author-email"}
GH_VALUED_FLAGS: Final = frozenset({REPO, PIN, "--subject", "--body", "--body-file", "--author-email"})
ON_WORDS: Final = frozenset({"1", "t", "T", "true", "TRUE", "True"})
SHELL_EXPANSION: Final = re.compile(r"[$`]")
ESCAPED_CHARACTER: Final = re.compile(rb"\\[\s\S]")
ESCAPED_IN_DOUBLE_QUOTES: Final = re.compile(r"\\([$`\"\\])")
LITERAL_BACKSLASHES: Final = frozenset({"raw_string", "ansi_c_string", "heredoc_body", "comment"})


class GhCommand(NamedTuple):
    words: tuple[str, ...]
    flags: dict[str, str]


@dataclass(frozen=True)
class Effect:
    reads_pull_request: bool = False
    watches_checks: bool = False
    sleeps: bool = False
    waits: bool = False
    hand_built_wait: bool = False
    unpinned_merge: str = ""


@dataclass(frozen=True)
class Finding:
    waits: bool
    reads_pull_request: bool
    watches_checks: bool
    hand_built_wait: bool
    unpinned_merge: str = ""


def nodes(root: Node) -> Iterator[Node]:
    yield root
    for child in root.children:
        yield from nodes(child)


def word(node: Node) -> str:
    text = (node.text or b"").decode()
    if node.type in {"command_name", "concatenation"}:
        return "".join(map(word, node.children))
    if node.type == "string":
        return ESCAPED_IN_DOUBLE_QUOTES.sub(r"\1", text[1:-1])
    if node.type == "raw_string":
        return text[1:-1]
    if node.type == "ansi_c_string":
        return text[2:-1]
    return re.sub(r"\\(.)", r"\1", text) if node.type == "word" else text


def words_of(command: Node) -> list[str]:
    name = command.child_by_field_name("name")
    return [word(node) for node in (name, *command.children_by_field_name("argument")) if node is not None]


def first_command(node: Node | None) -> list[str]:
    found = next((child for child in nodes(node) if child.type == "command"), None) if node else None
    return words_of(found) if found else []


def iterates_over_lines(loop: Node) -> bool:
    return loop.type == "while_statement" and first_command(loop.child_by_field_name("condition"))[:1] == ["read"]


def read_targets(arguments: list[str]) -> set[str]:
    targets: set[str] = set()
    option = ""
    for argument in arguments:
        if option:
            targets |= {argument} if option == "a" else set()
            option = ""
        elif argument.startswith("-") and len(argument) > 1:
            option = argument[-1] if argument[-1] in READ_OPTIONS_WITH_A_VALUE else ""
        else:
            targets.add(argument)
    return targets or {"REPLY"}


def header_variables(loop: Node) -> set[str]:
    if iterates_over_lines(loop):
        return read_targets(first_command(loop.child_by_field_name("condition"))[1:])
    variable = loop.child_by_field_name("variable") or loop.child_by_field_name("initializer")
    return {assigned_name(variable)} if variable else set()


def assigned_name(node: Node) -> str:
    name = node.child_by_field_name("name")
    return word(name if node.type == "variable_assignment" and name else node)


def loop_variables(loop: Node) -> set[str]:
    named = header_variables(loop)
    assignments = [node for node in nodes(loop) if node.type == "variable_assignment"]
    while derived := {assigned_name(node) for node in assignments if uses_any(node, named)} - named:
        named |= derived
    return named


def is_inside(node: Node, loop: Node) -> bool:
    return loop.start_byte <= node.start_byte and node.end_byte <= loop.end_byte


def uses_any(command: Node, variables: set[str]) -> bool:
    text = (command.text or b"").decode()
    return any(re.search(rf"\$\{{?{re.escape(name)}\b", text) for name in variables)


def rereads_a_pull_request(loop: Node, reads: list[Node]) -> bool:
    inner = [read for read in reads if is_inside(read, loop)]
    if not inner:
        return False
    if loop.type == "while_statement" and not iterates_over_lines(loop):
        return True
    variables = loop_variables(loop)
    return any(not uses_any(read, variables) for read in inner)


def sleeps_before_a_read(effects: list[tuple[Node, Effect]], loops: list[Node], reads: list[Node]) -> bool:
    sleeps = [node for node, effect in effects if effect.sleeps and is_outside_loops(node, loops)]
    return any(
        read.start_byte > sleep.start_byte and not run_in_exclusive_arms(sleep, read)
        for sleep in sleeps
        for read in reads
        if is_outside_loops(read, loops)
    )


def arm(branching: Node, node: Node) -> str | None:
    after_then = False
    for child in branching.children:
        after_then = after_then or child.type == "then"
        if is_inside(node, child):
            return str(child.start_byte) if child.type in EXCLUSIVE_ARMS else ("then" if after_then else None)
    return None


def run_in_exclusive_arms(first: Node, second: Node) -> bool:
    branching = first.parent
    while branching is not None:
        if branching.type == "if_statement" and is_inside(second, branching):
            arms = (arm(branching, first), arm(branching, second))
            if None not in arms and arms[0] != arms[1]:
                return True
        branching = branching.parent
    return False


def is_outside_loops(node: Node, loops: list[Node]) -> bool:
    return not any(is_inside(node, loop) for loop in loops)


def shell_script(arguments: list[str]) -> str | None:
    flag = next((index for index, argument in enumerate(arguments) if SHELL_SCRIPT_FLAG.fullmatch(argument)), None)
    return arguments[flag + 1] if flag is not None and flag + 1 < len(arguments) else None


def short_flags(cluster: str, rest: Iterator[str]) -> Iterator[tuple[str, str]]:
    for index, letter in enumerate(cluster):
        name, after = GH_SHORT_FLAGS.get(f"-{letter}", f"-{letter}"), cluster[index + 1 :]
        if after.startswith("="):
            yield name, after[1:]
            return
        if name in GH_VALUED_FLAGS:
            yield name, after or next(rest, "")
            return
        yield name, "true"


def long_flag(argument: str, rest: Iterator[str]) -> tuple[str, str]:
    name, equals, value = argument.partition("=")
    if equals:
        return name, value
    return name, next(rest, "") if name in GH_VALUED_FLAGS else "true"


def gh_command(arguments: list[str] | tuple[str, ...]) -> GhCommand:
    words: list[str] = []
    flags: dict[str, str] = {}
    rest = iter(arguments)
    for argument in rest:
        if argument == "--":
            words.extend(rest)
        elif argument.startswith("--"):
            name, value = long_flag(argument, rest)
            flags[name] = value
        elif argument.startswith("-") and argument != "-":
            flags.update(short_flags(argument[1:], rest))
        else:
            words.append(argument)
    return GhCommand(tuple(words), flags)


def is_on(command: GhCommand, flag: str) -> bool:
    return command.flags.get(flag) in ON_WORDS


def asks_for_help(command: GhCommand) -> bool:
    return is_on(command, HELP_FLAG) or command.words[:1] == ("help",)


def is_a_merge(command: GhCommand) -> bool:
    return command.words[:2] == MERGE and not asks_for_help(command) and not is_on(command, DISABLE_AUTO)


def pin_problem(command: GhCommand) -> str:
    pin = command.flags.get(PIN, "")
    if not pin:
        return f"gh pr merge without a commit in {PIN} can merge a head nobody handed off"
    if SHELL_EXPANSION.search(pin):
        return f"{PIN} {pin} is filled in by the shell only as the command runs, so nothing can check the commit it names first"
    return ""


def gh_effect(arguments: list[str]) -> Effect:
    command = gh_command(arguments)
    if asks_for_help(command):
        return Effect()
    if is_a_merge(command):
        return Effect(unpinned_merge=pin_problem(command))
    group, action = [*command.words, "", ""][:2]
    if group == "pr" and action in PULL_REQUEST_READS:
        return Effect(reads_pull_request=True, watches_checks=action == "checks" and is_on(command, "--watch"))
    if group == "api":
        return Effect(
            reads_pull_request=any(PULL_REQUEST_ENDPOINT.search(item) or GRAPHQL_READ.search(item) for item in arguments[1:])
        )
    return Effect()


def wrapper_option(argument: str, following: list[str], valued: frozenset[str]) -> tuple[str, str | None, int]:
    if argument.startswith("--"):
        name, equals, value = argument.partition("=")
        if equals or name not in valued:
            return name, value if equals else None, 1
        return name, following[0] if following else "", 2
    for index, letter in enumerate(argument[1:], start=2):
        if f"-{letter}" in valued:
            attached = argument[index:]
            return f"-{letter}", attached or (following[0] if following else ""), 1 if attached else 2
    return argument, None, 1


def split_string(value: str) -> list[str]:
    try:
        return shlex.split(value)
    except ValueError:
        return value.split()


def wrapped_command(name: str, arguments: list[str]) -> list[str]:
    valued, position, split = WRAPPER_OPTIONS_WITH_A_VALUE[name], 0, list[str]()
    while position < len(arguments) and arguments[position].startswith("-"):
        argument = arguments[position]
        if argument == "--":
            position += 1
            break
        if argument == "-" and name != "env":
            break
        if name == "command" and argument in LOOKUP_ONLY:
            return []
        option, value, step = wrapper_option(argument, arguments[position + 1 :], valued)
        if name == "env" and option in SPLIT_STRING and value is not None:
            split += split_string(value)
        position += step
    operands = split + arguments[position:]
    if name == "env":
        operands = list(dropwhile(ENVIRONMENT_ASSIGNMENT.match, operands))
    return operands[1:] if name == "timeout" else operands


def wrapped_effect(name: str, arguments: list[str]) -> Effect:
    wrapped = wrapped_command(name, arguments)
    if name != "watch":
        return command_effect(wrapped)
    inner = script_effect(" ".join(wrapped))
    return replace(inner, sleeps=False, waits=True, hand_built_wait=inner.reads_pull_request)


def program_effect(name: str, arguments: list[str]) -> Effect:
    if name == "sleep":
        return Effect(sleeps=True, waits=True)
    if name == "gh":
        return gh_effect(arguments)
    if HELP & set(arguments):
        return Effect()
    if name in FETCHERS:
        return Effect(reads_pull_request=any(map(PULL_REQUEST_ENDPOINT.search, arguments)))
    return Effect()


def inner_script(name: str, arguments: list[str]) -> str | None:
    if name in SHELLS:
        return shell_script(arguments)
    return " ".join(arguments) if name == "eval" else None


def script_effect(script: str) -> Effect:
    found = finding_in(script)
    return Effect(
        found.reads_pull_request,
        found.watches_checks,
        waits=found.waits,
        hand_built_wait=found.hand_built_wait,
        unpinned_merge=found.unpinned_merge,
    )


def command_effect(words: list[str]) -> Effect:
    if not words:
        return Effect()
    name, arguments = Path(words[0]).name, words[1:]
    if name in WRAPPER_OPTIONS_WITH_A_VALUE:
        return wrapped_effect(name, arguments)
    script = inner_script(name, arguments)
    return program_effect(name, arguments) if script is None else script_effect(script)


def literal_spans(source: str) -> list[tuple[int, int]]:
    tree = nodes(PARSER.parse(source.encode()).root_node)
    return [(node.start_byte, node.end_byte) for node in tree if node.type in LITERAL_BACKSLASHES]


def without_line_continuations(source: str) -> bytes:
    literal, encoded = literal_spans(source), source.encode()
    continued = [
        found.start()
        for found in ESCAPED_CHARACTER.finditer(encoded)
        if found.group() == b"\\\n" and not any(start <= found.start() < end for start, end in literal)
    ]
    for start in reversed(continued):
        encoded = encoded[:start] + encoded[start + 2 :]
    return encoded


def finding_in(source: str) -> Finding:
    tree = list(nodes(PARSER.parse(without_line_continuations(source)).root_node))
    effects = [(node, command_effect(words_of(node))) for node in tree if node.type == "command"]
    loops = [node for node in tree if node.type in LOOPS]
    reads = [node for node, effect in effects if effect.reads_pull_request]
    hand_built = (
        any(effect.hand_built_wait for _, effect in effects)
        or any(rereads_a_pull_request(loop, reads) for loop in loops)
        or sleeps_before_a_read(effects, loops, reads)
    )
    waits = any(effect.waits for _, effect in effects) or any(
        loop.type == "while_statement" and not iterates_over_lines(loop) for loop in loops
    )
    watches = any(effect.watches_checks for _, effect in effects)
    unpinned = next((effect.unpinned_merge for _, effect in effects if effect.unpinned_merge), "")
    return Finding(waits, bool(reads), watches, hand_built, unpinned)


def watch_command() -> str:
    watch = Path(__file__).resolve().with_name("watch.py")
    return f"python3 {shlex.quote(str(watch))} [<number> | <url> | <branch>] [-R OWNER/REPO] [--timeout 30m]"


def ready_command() -> str:
    ready = Path(__file__).resolve().with_name("ready.py")
    return f"python3 {shlex.quote(str(ready))} [<number> | <url> | <branch>] [-R OWNER/REPO]"


def merge_refusal(problem: str) -> str:
    return (
        f"Refused: {problem}. "
        f"Run Ready on the head you will merge, right before merging: {ready_command()}. "
        f"Then merge only the SHA it handed off, written out in the command itself: gh pr merge URL --merge {PIN} SHA, "
        "or --squash or --rebase where the repository merges that way. GitHub refuses it if the head has moved."
    )


def refusal(found: Finding) -> str | None:
    if found.unpinned_merge:
        return merge_refusal(found.unpinned_merge)
    fix = (
        f"Wait with the catalog's checks watch instead, run once and left to end by itself: {watch_command()}. "
        "It waits for the pull request's newest head after a push and reports passed, failed or UNKNOWN for it. "
        "To read the checks once without waiting, run gh pr checks on its own."
    )
    if found.watches_checks:
        return f"Refused: gh pr checks --watch can report the old head's checks right after a push. {fix}"
    if found.hand_built_wait:
        why = "it reads the pull request again in a loop, or after sleeping"
        return f"Refused: this command waits for a pull request by hand: {why}. {fix}"
    return None


def is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def command_in(event: dict[str, Any]) -> str:
    tool_input: dict[str, Any] = event.get("tool_input") or {}
    command: object = tool_input.get("command")
    if is_list(command):
        return shlex.join(map(str, command))
    return command if isinstance(command, str) else ""


def record(command: str, found: Finding, *, refused: bool) -> None:
    path = os.environ.get(RECORD)
    if not path:
        return
    script = Path(__file__).resolve()
    line = {
        "script": str(script),
        "decision": "refused" if refused else "allowed",
        "waits": found.waits,
        "reads_pull_request": found.reads_pull_request,
        "watches_checks": found.watches_checks,
        "command": command,
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"refuse-hand-built-wait could not add its decision to {RECORD} ({path}): {error}\n")


def main() -> int:
    command = command_in(json.load(sys.stdin))
    found = finding_in(command)
    reason = refusal(found)
    record(command, found, refused=reason is not None)
    if reason is not None:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        sys.stdout.write(json.dumps({"hookSpecificOutput": decision}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

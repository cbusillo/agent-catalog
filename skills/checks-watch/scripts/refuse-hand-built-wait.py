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
XARGS_REPLACES: Final = frozenset({"-I", "-J"})
LOOKUP_ONLY: Final = frozenset({"-v", "-V"})
ENVIRONMENT_ASSIGNMENT: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
LOOPS: Final = frozenset({"while_statement", "for_statement", "c_style_for_statement"})
PULL_REQUEST_READS: Final = frozenset({"view", "checks", "status", "list"})
HELP: Final = frozenset({"--help", "-h", "help"})
PULL_REQUEST_ENDPOINT: Final = re.compile(
    r"(?:^|/)repos/[^/?#]+/[^/?#]+/"
    r"(?:pulls|check-runs|check-suites|statuses|commits/[^/?#]+/(?:check-runs|check-suites|status|statuses))(?:[/?#]|$)"
)
GRAPHQL_READ: Final = re.compile(r"pullRequest|statusCheckRollup|checkSuites|checkRuns")
SHELL_SCRIPT_FLAG: Final = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
PIN: Final = "--match-head-commit"
REPO: Final = "--repo"
HELP_FLAG: Final = "--help"
EXIT_STATUS: Final = "--exit-status"
DISABLE_AUTO: Final = "--disable-auto"
MERGE: Final = ("pr", "merge")
RUN_WATCH: Final = ("run", "watch")
PASSES_ON_ITS_LAST_STATUS: Final = frozenset({"program", "subshell", "compound_statement", "pipeline", "list"})
CHANGES_NO_STATUS: Final = frozenset({";", "\n", ")", "}", "comment"})
GH_SHORT_FLAGS: Final = {"-R": REPO, "-h": HELP_FLAG, "-t": "--subject", "-b": "--body", "-F": "--body-file", "-A": "--author-email"}
GH_VALUED_FLAGS: Final = frozenset({REPO, PIN, "--subject", "--body", "--body-file", "--author-email"})
ON_WORDS: Final = frozenset({"1", "t", "T", "true", "TRUE", "True"})
WRITTEN_OUT_COMMIT: Final = re.compile(r"[0-9a-fA-F]{4,64}")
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
    waits: bool = False
    hand_built_wait: bool = False
    unpinned_merge: str = ""
    rereads_pull_request: bool = False
    hides_a_run_result: bool = False
    ends_with_a_run_result: bool = False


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


def reads_input_line_by_line(loop: Node) -> bool:
    conditions = [node for node in loop.children_by_field_name("condition") if node.is_named]
    return (
        loop.children[0].type == "while"
        and len(conditions) == 1
        and conditions[0].type == "command"
        and words_of(conditions[0])[:1] == ["read"]
    )


def is_a_wait_loop(node: Node) -> bool:
    return node.type == "while_statement" and not reads_input_line_by_line(node)


def is_inside(node: Node, loop: Node) -> bool:
    return loop.start_byte <= node.start_byte and node.end_byte <= loop.end_byte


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


def pin_problem(command: GhCommand, replaced: frozenset[str]) -> str:
    pin = command.flags.get(PIN, "")
    if not pin:
        return f"gh pr merge without a commit in {PIN} can merge a head nobody handed off"
    if token := next((token for token in sorted(replaced) if token in pin), ""):
        return (
            f"{PIN} {pin} holds {token}, which xargs replaces with what it reads as the command runs, "
            "so nothing can check first which head it lets land"
        )
    if not WRITTEN_OUT_COMMIT.fullmatch(pin):
        return (
            f"{PIN} {pin} is not a commit SHA written out in hexadecimal, 4 to 64 characters, "
            "so nothing can check first which head it lets land; a pin the shell or another program fills in is refused too"
        )
    return ""


def gh_effect(arguments: list[str], replaced: frozenset[str]) -> Effect:
    command = gh_command(arguments)
    if asks_for_help(command):
        return Effect()
    if is_a_merge(command):
        return Effect(unpinned_merge=pin_problem(command, replaced))
    if command.words[:2] == RUN_WATCH:
        gives_the_result = is_on(command, EXIT_STATUS)
        return Effect(hides_a_run_result=not gives_the_result, ends_with_a_run_result=gives_the_result)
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


def wrapped_command(name: str, arguments: list[str]) -> tuple[list[str], frozenset[str]]:
    valued, operands, replaced = WRAPPER_OPTIONS_WITH_A_VALUE[name], list(arguments), set[str]()
    while operands and operands[0].startswith("-") and (operands[0] != "-" or name == "env"):
        argument = operands.pop(0)
        if argument == "--":
            break
        if name == "command" and argument in LOOKUP_ONLY:
            return [], frozenset()
        option, value, step = wrapper_option(argument, operands, valued)
        del operands[: step - 1]
        if name == "xargs" and option in XARGS_REPLACES and value:
            replaced.add(value)
        if name == "env" and option in SPLIT_STRING and value is not None:
            operands[:0] = split_string(value)
    if name == "env":
        operands = list(dropwhile(ENVIRONMENT_ASSIGNMENT.match, operands))
    return operands[1:] if name == "timeout" else operands, frozenset(replaced)


def wrapped_effect(name: str, arguments: list[str], replaced: frozenset[str]) -> Effect:
    wrapped, replaced_here = wrapped_command(name, arguments)
    if name != "watch":
        return command_effect(wrapped, replaced | replaced_here)
    inner = without_a_run_result(effect_of(" ".join(wrapped), replaced))
    return replace(inner, waits=True, rereads_pull_request=inner.reads_pull_request)


def without_a_run_result(effect: Effect) -> Effect:
    hides = effect.hides_a_run_result or effect.ends_with_a_run_result
    return replace(effect, hides_a_run_result=hides, ends_with_a_run_result=False)


def only_sends_output_to_files(redirected: Node) -> bool:
    return all(node.type == "file_redirect" for node in redirected.children_by_field_name("redirect"))


def failure_reaches_the_end(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return True
    if parent.type == "redirected_statement":
        return only_sends_output_to_files(parent) and failure_reaches_the_end(parent)
    after = [sibling.type for sibling in parent.children[parent.children.index(node) + 1 :]]
    runs_after = [kind for kind in after if kind not in CHANGES_NO_STATUS]
    only_after_success = parent.type == "list" and runs_after[:1] == ["&&"]
    passes_on = parent.type in PASSES_ON_ITS_LAST_STATUS and (not runs_after or only_after_success)
    return passes_on and failure_reaches_the_end(parent)


def program_effect(name: str, arguments: list[str], replaced: frozenset[str]) -> Effect:
    if name == "sleep":
        return Effect(waits=True)
    if name == "gh":
        return gh_effect(arguments, replaced)
    if HELP & set(arguments):
        return Effect()
    if name in FETCHERS:
        return Effect(reads_pull_request=any(map(PULL_REQUEST_ENDPOINT.search, arguments)))
    return Effect()


def inner_script(name: str, arguments: list[str]) -> str | None:
    if name in SHELLS:
        return shell_script(arguments)
    return " ".join(arguments) if name == "eval" else None


def command_effect(words: list[str], replaced: frozenset[str]) -> Effect:
    if not words:
        return Effect()
    name, arguments = Path(words[0]).name, words[1:]
    if name in WRAPPER_OPTIONS_WITH_A_VALUE:
        return wrapped_effect(name, arguments, replaced)
    script = inner_script(name, arguments)
    return program_effect(name, arguments, replaced) if script is None else effect_of(script, replaced)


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


def effect_of(source: str, replaced: frozenset[str]) -> Effect:
    tree = list(nodes(PARSER.parse(without_line_continuations(source)).root_node))
    found = [(node, command_effect(words_of(node), replaced)) for node in tree if node.type == "command"]
    effects = [(node, effect if failure_reaches_the_end(node) else without_a_run_result(effect)) for node, effect in found]
    loops = [node for node in tree if node.type in LOOPS]
    wait_loops = [loop for loop in loops if is_a_wait_loop(loop)]
    reads = [node for node, effect in effects if effect.reads_pull_request]
    hand_built = any(effect.hand_built_wait for _, effect in effects) or any(
        is_inside(read, loop) for loop in wait_loops for read in reads
    )
    rereads = (
        len(reads) > 1
        or any(effect.rereads_pull_request for _, effect in effects)
        or any(is_inside(read, loop) for loop in loops for read in reads)
    )
    waits = any(effect.waits for _, effect in effects) or bool(wait_loops)
    watches = any(effect.watches_checks for _, effect in effects)
    hides_a_run = any(effect.hides_a_run_result for _, effect in effects)
    ends_with_a_run = any(effect.ends_with_a_run_result for _, effect in effects)
    unpinned = next((effect.unpinned_merge for _, effect in effects if effect.unpinned_merge), "")
    return Effect(bool(reads), watches, waits, hand_built, unpinned, rereads, hides_a_run, ends_with_a_run)


def watch_command() -> str:
    watch = Path(__file__).resolve().with_name("watch.py")
    return f"python3 {shlex.quote(str(watch))} [<number> | <url> | <branch>] [-R OWNER/REPO] [--timeout 30m]"


def merged_command() -> str:
    return f"python3 {shlex.quote(str(Path(__file__).resolve().with_name('watch.py')))} URL --merged"


def ready_command() -> str:
    ready = Path(__file__).resolve().with_name("ready.py")
    return f"python3 {shlex.quote(str(ready))} [<number> | <url> | <branch>] [-R OWNER/REPO]"


def merge_refusal(problem: str) -> str:
    return (
        f"Refused: {problem}. "
        f"Run Ready on the head you will merge, right before merging: {ready_command()}. "
        f"Then merge only the SHA it handed off, written out in the command itself: gh pr merge URL --merge {PIN} SHA, "
        "or --squash or --rebase where the repository merges that way. GitHub refuses it if the head has moved. "
        f"Once it is merged, follow the base branch's own run to its end: {merged_command()}."
    )


def run_watch_refusal() -> str:
    return (
        "Refused: this gh run watch can end well when the run failed: it lacks --exit-status, or something around it hides that. "
        f"After a merge, follow the base branch's own run with the catalog's checks watch: {merged_command()}, "
        "or with a commit's SHA in place of URL. It says passed, failed with the line that shows why, or UNKNOWN. "
        f"For a pull request's checks: {watch_command()}. "
        "To read a run once, use gh run view. For a run neither follows, such as one started by hand, "
        "end the command with gh run watch RUN_ID --exit-status, with no pipe, ; or || after it: "
        "its exit status is then the run's own result."
    )


def refusal(found: Effect) -> str | None:
    if found.unpinned_merge:
        return merge_refusal(found.unpinned_merge)
    if found.hides_a_run_result:
        return run_watch_refusal()
    fix = (
        f"Wait with the catalog's checks watch instead, run once and left to end by itself: {watch_command()}. "
        "It waits for the pull request's newest head after a push and reports passed, failed or UNKNOWN for it. "
        "To read the checks once without waiting, run gh pr checks on its own."
    )
    if found.watches_checks:
        return f"Refused: gh pr checks --watch can report the old head's checks right after a push. {fix}"
    if found.hand_built_wait:
        why = "it reads the pull request again in a while or until loop"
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


def record(command: str, found: Effect, *, refused: bool) -> None:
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
        "hand_built_wait": found.hand_built_wait,
        "rereads_pull_request": found.rereads_pull_request,
        "command": command,
    }
    try:
        with Path(path).open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as error:
        sys.stderr.write(f"refuse-hand-built-wait could not add its decision to {RECORD} ({path}): {error}\n")


def main() -> int:
    command = command_in(json.load(sys.stdin))
    found = effect_of(command, frozenset())
    reason = refusal(found)
    record(command, found, refused=reason is not None)
    if reason is not None:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        sys.stdout.write(json.dumps({"hookSpecificOutput": decision}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

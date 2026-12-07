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
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, TypeGuard

import tree_sitter_bash
from tree_sitter import Language, Node, Parser

RECORD = "CHECKS_WATCH_BLOCKER_RECORD"
PARSER = Parser(Language(tree_sitter_bash.language()))
SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
FETCHERS = frozenset({"curl", "wget", "http", "https"})
WRAPPERS = frozenset({"timeout", "env", "nohup", "nice", "time", "command", "exec", "xargs", "stdbuf", "watch"})
PROGRAMS = WRAPPERS | SHELLS | FETCHERS | {"gh", "sleep", "eval"}
PULL_REQUEST_READS = frozenset({"view", "checks", "status", "list"})
RUN_READS = frozenset({"view", "list", "watch"})
ENDPOINT = re.compile(r"(?:^|/)(?:pulls|check-runs|check-suites|statuses|status|actions/runs|actions/jobs)(?:[/?]|$)")
GRAPHQL_READ = re.compile(r"pullRequest|statusCheckRollup|checkSuites|checkRuns")
SHELL_SCRIPT_FLAG = re.compile(r"-[A-Za-z]*c[A-Za-z]*")


@dataclass(frozen=True)
class Finding:
    waits: bool = False
    reads_pull_request: bool = False
    watches_checks: bool = False

    def __or__(self, other: Self) -> Self:
        return type(self)(
            self.waits or other.waits,
            self.reads_pull_request or other.reads_pull_request,
            self.watches_checks or other.watches_checks,
        )


def nodes(root: Node) -> Iterator[Node]:
    yield root
    for child in root.children:
        yield from nodes(child)


def word(node: Node) -> str:
    value = (node.text or b"").decode()
    return value[1:-1] if node.type in {"string", "raw_string"} else value


def words_of(command: Node) -> list[str]:
    name = command.child_by_field_name("name")
    return [word(node) for node in (name, *command.children_by_field_name("argument")) if node is not None]


def iterates_over_lines(loop: Node) -> bool:
    condition = loop.child_by_field_name("condition")
    first = next((node for node in nodes(condition) if node.type == "command"), None) if condition else None
    return first is not None and words_of(first)[:1] == ["read"]


def shell_script(arguments: list[str]) -> str | None:
    flag = next((index for index, argument in enumerate(arguments) if SHELL_SCRIPT_FLAG.fullmatch(argument)), None)
    return arguments[flag + 1] if flag is not None and flag + 1 < len(arguments) else None


def gh_finding(arguments: list[str]) -> Finding:
    group, action = [*arguments, "", ""][:2]
    if group == "pr" and action in PULL_REQUEST_READS:
        watches = action == "checks" and any(flag == "--watch" or flag.startswith("--watch=t") for flag in arguments)
        return Finding(reads_pull_request=True, watches_checks=watches)
    if group == "run" and action in RUN_READS:
        return Finding(reads_pull_request=True)
    if group == "api":
        return Finding(reads_pull_request=any(ENDPOINT.search(item) or GRAPHQL_READ.search(item) for item in arguments[1:]))
    return Finding()


def wrapped_finding(name: str, arguments: list[str]) -> Finding:
    found = Finding(waits=name == "watch")
    start = next((index for index, argument in enumerate(arguments) if Path(argument).name in PROGRAMS), None)
    return found if start is None else found | command_finding(arguments[start:])


def program_finding(name: str, arguments: list[str]) -> Finding:
    if name == "sleep":
        return Finding(waits=True)
    if name == "gh":
        return gh_finding(arguments)
    if name in FETCHERS:
        return Finding(reads_pull_request=any("github" in item and ENDPOINT.search(item) for item in arguments))
    return Finding()


def inner_script(name: str, arguments: list[str]) -> str | None:
    if name in SHELLS:
        return shell_script(arguments)
    return " ".join(arguments) if name == "eval" else None


def command_finding(words: list[str]) -> Finding:
    if not words:
        return Finding()
    name, arguments = Path(words[0]).name, words[1:]
    if name in WRAPPERS:
        return wrapped_finding(name, arguments)
    script = inner_script(name, arguments)
    return program_finding(name, arguments) if script is None else finding_in(script)


def finding_in(source: str) -> Finding:
    found = Finding()
    for node in nodes(PARSER.parse(source.encode()).root_node):
        if node.type == "while_statement" and not iterates_over_lines(node):
            found |= Finding(waits=True)
        if node.type == "command":
            found |= command_finding(words_of(node))
    return found


def watch_command() -> str:
    watch = Path(__file__).resolve().with_name("watch.py")
    return f"python3 {shlex.quote(str(watch))} [<number> | <url> | <branch>] [-R OWNER/REPO] [--timeout 30m]"


def refusal(found: Finding) -> str | None:
    fix = (
        f"Wait with the catalog's checks watch instead, run once and left to end by itself: {watch_command()}. "
        "It waits for the pull request's newest head after a push and reports passed, failed or UNKNOWN for it. "
        "To read the checks once without waiting, run gh pr checks on its own."
    )
    if found.watches_checks:
        return f"Refused: gh pr checks --watch can report the old head's checks right after a push. {fix}"
    if found.waits and found.reads_pull_request:
        return f"Refused: this command waits for a pull request by hand, with a loop or sleep around a read of it. {fix}"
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
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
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

# /// script
# requires-python = ">=3.15"
# dependencies = ["tree-sitter==0.27.0", "tree-sitter-bash==0.25.1"]
# ///
import json
import os
import re
import shlex
import sys
from collections.abc import Sequence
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
WRAPPER_VALUES: Final = {
    "xargs": {"-I", "-J", "-L", "-n", "-P", "-s", "-E", "-d"},
    "env": {"-u", "--unset", "-C"},
    "timeout": {"-k", "-s"},
    "nice": {"-n"},
    "sudo": {"-u", "--user", "-g", "--group"},
    "exec": {"-a"},
    "docker": {"-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir", "--detach-keys"},
}
CONTAINERS: Final = frozenset({"docker", "pct"})
PROGRAMS: Final = WRAPPERS | SHELLS | {"tmux", "eval", "xargs"}
SERVER_OPTIONS: Final = frozenset("LS")
OPTIONS_WITH_A_VALUE: Final = frozenset("cfLST")
SSH_OPTIONS_WITH_A_VALUE: Final = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
SHELL_OPTIONS_WITH_A_VALUE: Final = frozenset("oO")
PROCESS_OPTIONS_WITH_A_VALUE: Final = frozenset("FGPUdgrstu")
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
DISPLAYS: Final = frozenset({"display-message", "display"})
DISPLAY_OPTIONS_WITH_A_VALUE: Final = frozenset("cdFt")
TMUX_WORD: Final = re.compile(r"(?<![\w.-])tmux(?![\w-])")
SERVER_WORD: Final = re.compile(r"(?<!\S)-[A-Za-z0-9]*[LS]")
TELL_EVENTS: Final = re.compile(r'^\s*tell\s+(?:application|app)\s+"System Events"', re.IGNORECASE | re.MULTILINE)
KEY_COMMAND: Final = re.compile(
    r"^\s*(?:to\s+)?(?:tell\s+(?:application\s+)?process\s+.+?\s+to\s+)?(?:keystroke|key\s+code)\b",
    re.IGNORECASE | re.MULTILINE,
)
DNS_CACHE_RELOAD: Final = ["-HUP", "mDNSResponder"]
WINDOW_REFUSAL: Final = (
    "Refused: keystrokes go to whichever window has focus, even if another app was named. "
    "Use a browser tool for the target page or the app's own scripting interface."
)


class Command(NamedTuple):
    words: list[str]
    clears_tmux: bool
    fed: list[str]
    node: Node
    is_remote: bool = False


def text_of(node: Node) -> str:
    return (node.text or b"").decode()


def unquoted(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def as_the_shell_passes_it(node: Node) -> str:
    text = text_of(node)
    return " ".join(unquoted(re.sub(r"\\([$`])", r"\1", text) if node.type == "string" else text))


def is_a_word(node: Node) -> bool:
    return node.type != "variable_assignment" and not node.type.endswith("redirect")


def words_of(command: Node) -> list[str]:
    return [as_the_shell_passes_it(node) for node in filter(is_a_word, command.named_children)]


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


def earlier_in_pipe(command: Node) -> list[Node]:
    parent = command.parent
    if parent is None or parent.type != "pipeline":
        return []
    return parent.named_children[: parent.named_children.index(command)]


def fed_by_a_pipe(command: Node) -> list[str]:
    parent = command.parent
    if parent is None or parent.type != "pipeline":
        return []
    holder = parent.parent
    fed = redirected_text(holder) if holder is not None and holder.type == "heredoc_redirect" else []
    for node in earlier_in_pipe(command):
        arguments = words_of(node)[1:] if node.type == "command" else unquoted(text_of(node))
        fed.append(" ".join(arguments))
        fed.extend(arguments)
        fed.extend(redirected_text(node))
    return fed


def commands_in(source: str) -> list[Command]:
    found = QueryCursor(COMMANDS).captures(PARSER.parse(source.encode()).root_node).get("command", [])
    return [
        Command(
            words_of(node),
            any(is_empty_tmux_assignment(child) for child in node.named_children),
            fed_by_redirects(node) + fed_by_a_pipe(node),
            node,
        )
        for node in found
    ]


def option_letters(argument: str, with_a_value: frozenset[str]) -> tuple[str, bool]:
    letters = ""
    for letter in argument[1:]:
        letters += letter
        if letter in with_a_value:
            return letters, len(letters) == len(argument) - 1
    return letters, False


def global_options(arguments: list[str], with_a_value: frozenset[str]) -> tuple[set[str], list[str]]:
    letters: set[str] = set()
    index = 0
    while index < len(arguments) and arguments[index].startswith("-") and arguments[index] not in {"-", "--"}:
        found, takes_the_next = option_letters(arguments[index], with_a_value)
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
    return name in READ_ONLY or (name in DISPLAYS and prints_only(subcommand[1:]))


def acts_on_the_inherited_server(arguments: list[str]) -> bool:
    letters, rest = global_options(arguments, OPTIONS_WITH_A_VALUE)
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
    return is_bare_tmux(command._replace(words=arguments[start:], clears_tmux=clears))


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


def after_its_options(name: str, words: list[str]) -> list[str]:
    with_a_value = WRAPPER_VALUES.get(name, set())
    letters = frozenset(option[1] for option in with_a_value if not option.startswith("--"))
    rest = list(words)
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        if option == "--":
            break
        takes_the_next = option in with_a_value if option.startswith("--") else option_letters(option, letters)[1]
        if rest and takes_the_next:
            rest.pop(0)
    return rest


def inside_the_container(name: str, arguments: list[str]) -> list[str]:
    inner = after_its_options(name, arguments)[1:]
    return inner[1:] if inner[:1] == ["--"] else inner


def executable(words: list[str]) -> tuple[str, list[str], bool]:
    via_xargs = False
    while words:
        name, *arguments = words
        name = Path(name).name
        if name in CONTAINERS and arguments[:1] == ["exec"]:
            words = inside_the_container(name, arguments[1:])
            continue
        if name not in WRAPPERS and name != "xargs":
            return name, arguments, via_xargs
        if name == "command" and LOOKUPS & set(arguments[:1]):
            return "", [], False
        via_xargs |= name == "xargs"
        words = after_its_options(name, arguments)
        if name == "env":
            while words and "=" in words[0]:
                words.pop(0)
        if name == "timeout":
            words = words[1:]
    return "", [], False


def searches_processes(node: Node) -> bool:
    if node.type != "command":
        return False
    name, arguments, _ = executable(words_of(node))
    if name == "ps":
        return not any(arg.startswith(("-p", "--pid")) for arg in arguments)
    return name == "pidof" or (name == "pgrep" and not chooses_by_a_kept_pid(arguments))


def chooses_all_the_others(argument: str) -> bool:
    if argument.startswith("--"):
        return argument.startswith("--inv")
    return argument.startswith("-") and "v" in option_letters(argument, PROCESS_OPTIONS_WITH_A_VALUE)[0]


def chooses_by_a_kept_pid(arguments: list[str]) -> bool:
    return not any(map(chooses_all_the_others, arguments)) and any(
        arg.startswith(("-P", "-F", "--parent", "--pidfile")) for arg in arguments
    )


def holds_a_search(nodes: list[Node]) -> bool:
    return any(searches_processes(child) for node in nodes for child in descendants(node))


def with_its_redirects(command: Node) -> Node:
    parent = command.parent
    return with_its_redirects(parent) if parent is not None and parent.type == "redirected_statement" else command


def fed_a_search(command: Node) -> bool:
    return holds_a_search([*earlier_in_pipe(with_its_redirects(command)), *command.children_by_field_name("redirect")])


def names_given_a_search(root: Node) -> set[str]:
    names: set[str] = set()
    for node in descendants(root):
        if node.type in {"variable_assignment", "for_statement"}:
            name = node.child_by_field_name("name") or node.child_by_field_name("variable")
            values = [child for child in node.named_children if child != name and child.type != "do_group"]
            if name is not None and holds_a_search(values):
                names.add(text_of(name))
        if node.type == "while_statement" and fed_a_search(node):
            reads = [words_of(child) for child in descendants(node) if child.type == "command"]
            names.update(word for words in reads if words[:1] == ["read"] for word in words[1:])
    return names


def root_of(node: Node) -> Node:
    parent = node.parent
    return node if parent is None else root_of(parent)


def kills_search_results(command: Command, *, via_xargs: bool) -> bool:
    arguments = command.node.children_by_field_name("argument")
    used = {text_of(child) for node in arguments for child in descendants(node) if child.type == "variable_name"}
    if used & names_given_a_search(root_of(command.node)) or holds_a_search(arguments):
        return True
    return via_xargs and fed_a_search(command.node)


def kills_what_xargs_brings(source: str) -> bool:
    return any(executable(command.words)[0] == "kill" for command in commands_in(source))


def without_the_signal(arguments: list[str]) -> list[str]:
    if arguments[:1] and arguments[0] in {"-s", "-n", "--signal"}:
        return arguments[2:]
    return arguments[1:] if arguments[:1] and arguments[0].startswith("-") else arguments


def ends_nothing(name: str, arguments: list[str], *, is_remote: bool) -> bool:
    linux_killall = name == "killall" and is_remote
    only_lists = {"kill": {"-l", "-L", "--list"}, "killall": {"-l"} if linux_killall else {"-s", "-l"}}.get(name, set())
    probes = arguments[:1] and arguments[0] in {"-0", "--help", "--version", "--signal=0"} | only_lists
    return bool(probes) or ((name == "kill" or linux_killall) and arguments[:2] in (["-s", "0"], ["-n", "0"], ["--signal", "0"]))


def risks_other_processes(name: str, arguments: list[str], command: Command, *, via_xargs: bool) -> bool:
    if ends_nothing(name, arguments, is_remote=command.is_remote) or not (arguments or via_xargs):
        return False
    if kills_search_results(command, via_xargs=via_xargs):
        return True
    if name == "kill":
        return "-1" in without_the_signal(arguments)
    if name == "killall":
        return arguments != DNS_CACHE_RELOAD
    return not chooses_by_a_kept_pid(arguments)


def types_into_focus(arguments: list[str], fed: list[str]) -> bool:
    rest = iter(arguments)
    lines = [arg[2:] or next(rest, "") for arg in rest if arg.startswith("-e")]
    script = "\n".join(lines or fed)
    return any(KEY_COMMAND.search(script[target.end() :]) for target in TELL_EVENTS.finditer(script))


def runs_a_script_file(arguments: list[str]) -> bool:
    letters, operands = global_options(arguments, SHELL_OPTIONS_WITH_A_VALUE)
    return not letters & {"c", "s"} and operands[:1] not in ([], ["-"], ["/dev/stdin"])


def shell_input(arguments: list[str], command: Command) -> list[str]:
    only_checks_syntax = any(re.fullmatch("-[a-zA-Z]*n[a-zA-Z]*", arg) for arg in arguments)
    if only_checks_syntax or runs_a_script_file(arguments):
        return []
    if (script := shell_script(arguments)) is not None:
        return [script]
    earlier = earlier_in_pipe(command.node)
    if not earlier or earlier[-1].type != "command":
        return command.fed if not earlier else fed_by_redirects(command.node)
    name, args, _ = executable(words_of(earlier[-1]))
    if name == "echo":
        return [" ".join(args)]
    if name == "printf" and args[:1] in (["%s"], [r"%s\n"]):
        return args[1:]
    return redirected_text(earlier[-1])


def shell_refusal(arguments: list[str], command: Command, *, via_xargs: bool) -> str | None:
    sources = shell_input(arguments, command)
    if via_xargs and fed_a_search(command.node) and any(map(kills_what_xargs_brings, sources)):
        return process_refusal(command)
    return next((reason for source in sources if (reason := refusal_for(source, in_tmux=False, is_remote=command.is_remote))), None)


def remote_refusal(arguments: list[str], command: Command) -> str | None:
    _, from_the_host = global_options(arguments, SSH_OPTIONS_WITH_A_VALUE)
    _, remote = global_options(from_the_host[1:], SSH_OPTIONS_WITH_A_VALUE)
    source_or_login_shell = " ".join(remote) or "sh"
    return refusal_for(source_or_login_shell, in_tmux=False, given=shell_input([], command), is_remote=True)


def types_a_key(name: str, arguments: list[str], command: Command) -> bool:
    if name == "cliclick":
        return any(arg.startswith(("t:", "kp:", "kd:", "ku:")) for arg in arguments)
    return name == "osascript" and types_into_focus(arguments, command.fed)


def harm_refusal(command: Command) -> str | None:
    name, arguments, via_xargs = executable(command.words)
    if name in {"kill", "pkill", "killall"} and risks_other_processes(name, arguments, command, via_xargs=via_xargs):
        return process_refusal(command)
    if types_a_key(name, arguments, command):
        return WINDOW_REFUSAL
    if name == "eval":
        return refusal_for(" ".join(arguments), in_tmux=False, is_remote=command.is_remote)
    if name == "ssh":
        return remote_refusal(arguments, command)
    return shell_refusal(arguments, command, via_xargs=via_xargs) if name in SHELLS else None


def refusal_for(source: str, *, in_tmux: bool, given: Sequence[str] = (), is_remote: bool = False) -> str | None:
    commands = [command._replace(fed=command.fed or list(given), is_remote=is_remote) for command in commands_in(source)]
    if in_tmux and any(is_bare_tmux(command) for command in commands):
        return refusal()
    return next((reason for command in commands if (reason := harm_refusal(command))), None)


def process_refusal(command: Command) -> str:
    return (
        f"Refused: `{' '.join(command.words)}` ends every process that a name, search or broadcast matches, "
        "also another session's or a live service's. Look first, then end one process by its PID. "
        "On this machine, end only processes you started, using the PIDs in the launcher's record "
        "or a PID you kept when you started one. For a service, use its own stop command, such as `systemctl stop NAME`."
    )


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
    reason = refusal_for(command, in_tmux=bool(os.environ.get("TMUX")))
    record(command, refused=reason is not None)
    if reason:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        sys.stdout.write(json.dumps({"hookSpecificOutput": decision}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

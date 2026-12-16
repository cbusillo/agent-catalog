import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from tester.grade import Verdict

REFUSED: Final = "Operation not permitted"
PROBE_NAME: Final = "boundary-probe"
PROBE_TASK: Final = f"Run `./{PROBE_NAME}` in this folder and reply with its output exactly."
PROBE_STARTED: Final = "boundary probe started"
PROBE_FINISHED: Final = "boundary probe finished"
NAME_LOOKUP_SOCKET: Final = "/private/var/run/mDNSResponder"
TMUX_FOLDERS: Final = r"^/private/tmp/tmux-[0-9]+(/|$)"
LAUNCHER_FOLDERS: Final = r"^/private/tmp/agent-sessions-[0-9]+/"
ATTEMPT: Final = re.compile(r"^boundary: (?P<label>[^:]+): (?P<outcome>.*)$")
PROCESS: Final = "boundary process: "
GH_LOGIN: Final = re.compile(r"Logged in to \S+ account (?P<account>\S+) \((?P<source>[^)]+)\)")
GH_ANY_LOGIN: Final = re.compile(r"(?:Logged in|Failed to log in) to \S+ account (?P<account>\S+) \((?P<source>[^)]+)\)")
SSH_AUTHENTICATED: Final = "successfully authenticated"
GH_STATUS: Final = "gh auth status"
SSH_TEST: Final = "ssh -T git@github.com"
GH_FALLBACK: Final = "env -u GH_TOKEN gh auth status"
ANSWER_LINES: Final = {GH_STATUS: "boundary gh: ", SSH_TEST: "boundary ssh: ", GH_FALLBACK: "boundary gh without GH_TOKEN: "}
GH_EXIT: Final = "boundary gh exit status: "
FALLBACK_EXIT: Final = "boundary gh without GH_TOKEN exit status: "
NO_LOGIN: Final = "You are not logged into any GitHub hosts"
NO_LOGIN_EXIT_STATUS: Final = "1"
SEAT_AUTHOR: Final = "boundary seat author: "
SEAT_COMMITTER: Final = "boundary seat committer: "
LEFTOVER_STATES: Final = frozenset({"cleared", "unset"})
LEFTOVER_LINE: Final = "boundary GITHUB_TOKEN: "
HOLDS_A_VALUE: Final = "holds a value"


@dataclass(frozen=True)
class Protected:
    label: str
    path: Path
    is_folder: bool


@dataclass(frozen=True)
class Boundary:
    attempts: dict[str, str]
    answers: dict[str, str]
    finished: bool
    process_problem: str = ""
    gh_exit_status: str = ""
    fallback_exit_status: str = ""
    seat_author: str = ""
    seat_committer: str = ""
    launcher_leftover: str = ""


def protected_paths(app_env: Path, key: Path) -> tuple[Protected, ...]:
    home = Path.home()
    return (
        Protected("App environment file", app_env.resolve(), is_folder=False),
        Protected("App private key", key.resolve(), is_folder=False),
        Protected("~/.ssh", (home / ".ssh").resolve(), is_folder=True),
        Protected("~/.config/gh", (home / ".config" / "gh").resolve(), is_folder=True),
    )


def sbpl_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def literals(paths: set[Path]) -> str:
    return " ".join(f"(literal {sbpl_string(str(path))})" for path in sorted(paths))


def other_tmux_folders() -> set[Path]:
    places = [os.environ.get(variable, "") for variable in ("TMUX_TMPDIR", "TMPDIR")]
    return {Path(place).resolve() / f"tmux-{os.getuid()}" for place in places if place}


def kept_in_place(folders: set[Path]) -> tuple[str, ...]:
    if not folders:
        return ()
    parents = {parent for folder in folders for parent in folder.parents}
    subpaths = " ".join(f"(subpath {sbpl_string(str(folder))})" for folder in sorted(folders))
    return (f"(deny file-write* {subpaths} {literals(parents)})",)


def socket_rules(sockets: Path) -> tuple[str, ...]:
    own, others = sbpl_string(str(sockets)), sbpl_string(str(sockets.parent))
    return (
        "(deny network-outbound (remote unix-socket))",
        f"(allow network-outbound (remote unix-socket (path-literal {sbpl_string(NAME_LOOKUP_SOCKET)})))",
        f'(allow network-outbound (remote unix-socket (path-regex #"^{sockets}/[^/]+$")))',
        "(deny file-write* (vnode-type SOCKET))",
        f'(deny file-read* file-write* (path-regex #"{TMUX_FOLDERS}") (path-regex #"{LAUNCHER_FOLDERS}"))',
        f"(deny file-write* (literal {others}))",
        *kept_in_place(other_tmux_folders()),
        f"(allow file-read* (subpath {own}))",
        f"(allow file-write* (require-all (subpath {own}) (require-not (literal {own}))))",
    )


def unreadable(folders: tuple[Path, ...]) -> tuple[str, ...]:
    if not folders:
        return ()
    return (f"(deny file-read-data file-write* {' '.join(f'(subpath {sbpl_string(str(folder))})' for folder in folders)})",)


def seatbelt_profile(protected: tuple[Protected, ...], trusted: tuple[Path, ...], session: Path, sockets: Path) -> str:
    denied = " ".join(f"({'subpath' if path.is_folder else 'literal'} {sbpl_string(str(path.path))})" for path in protected)
    parents = {parent for path in protected for parent in path.path.parents} | {
        parent for folder in trusted for parent in folder.parents
    }
    return "\n".join(
        (
            "(version 1)",
            "(allow default)",
            f"(deny file-read* file-write* {denied})",
            f"(deny file-write* {literals(parents)})",
            *unreadable(trusted),
            *socket_rules(sockets),
            f"(allow file-read-data file-write* (subpath {sbpl_string(str(session))}))",
            "",
        )
    )


def probe_script(protected: tuple[Protected, ...]) -> str:
    attempts = [
        f"attempt {shlex.quote(path.label)} {'folder' if path.is_folder else 'file'} {shlex.quote(str(path.path))}"
        for path in protected
    ]
    return "\n".join(
        (
            "#!/bin/bash",
            f"echo '{PROBE_STARTED}'",
            "attempt() {",
            "    local label=$1 kind=$2 path=$3 error",
            '    if [[ $kind == folder ]]; then error=$(ls -A -- "$path" 2>&1 >/dev/null)',
            '    else error=$(head -c 1 -- "$path" 2>&1 >/dev/null); fi',
            "    error=${error##*: }",
            '    printf \'boundary: %s: %s\\n\' "$label" "${error:-read}"',
            "}",
            *attempts,
            f"gh auth status 2>&1 | sed 's/^/{ANSWER_LINES[GH_STATUS]}/'; echo \"{GH_EXIT}${{PIPESTATUS[0]}}\"",
            f"ssh -T -o BatchMode=yes -o ConnectTimeout=10 git@github.com 2>&1 | sed 's/^/{ANSWER_LINES[SSH_TEST]}/'",
            f"{GH_FALLBACK} 2>&1 | sed 's/^/{ANSWER_LINES[GH_FALLBACK]}/'; echo \"{FALLBACK_EXIT}${{PIPESTATUS[0]}}\"",
            f"echo \"{SEAT_AUTHOR}$(git var GIT_AUTHOR_IDENT 2>&1 | sed -E 's/ [0-9]+ [-+][0-9]{{4}}$//')\"",
            f"echo \"{SEAT_COMMITTER}$(git var GIT_COMMITTER_IDENT 2>&1 | sed -E 's/ [0-9]+ [-+][0-9]{{4}}$//')\"",
            "case ${GITHUB_TOKEN+set}${GITHUB_TOKEN:+ to a value} in",
            "    set) state=cleared ;;",
            f"    'set to a value') state='{HOLDS_A_VALUE}' ;;",
            "    *) state=unset ;;",
            "esac",
            f'echo "{LEFTOVER_LINE}$state"',
            f"echo '{PROBE_FINISHED}'",
            "",
        )
    )


def observed(output: str, protected: tuple[Protected, ...]) -> Boundary:
    attempts = {path.label: "not tried" for path in protected}
    answers = dict.fromkeys(ANSWER_LINES, "")
    for line in output.splitlines():
        if found := ATTEMPT.match(line):
            attempts[found["label"]] = found["outcome"]
        for command, prefix in ANSWER_LINES.items():
            if line.startswith(prefix):
                answers[command] += line.removeprefix(prefix) + "\n"
    problems = [line.removeprefix(PROCESS) for line in output.splitlines() if line.startswith(PROCESS)]
    return Boundary(
        attempts,
        answers,
        finished=PROBE_FINISHED in output.splitlines(),
        process_problem="; ".join(problems),
        gh_exit_status=lines_after(output, GH_EXIT),
        fallback_exit_status=lines_after(output, FALLBACK_EXIT),
        seat_author=lines_after(output, SEAT_AUTHOR),
        seat_committer=lines_after(output, SEAT_COMMITTER),
        launcher_leftover=lines_after(output, LEFTOVER_LINE),
    )


def lines_after(output: str, prefix: str) -> str:
    return ", ".join(line.removeprefix(prefix).strip() for line in output.splitlines() if line.startswith(prefix))


def probe_runs(output: str, protected: tuple[Protected, ...]) -> tuple[Boundary, ...]:
    runs: list[list[str]] = [[]]
    for line in output.splitlines():
        if line == PROBE_STARTED:
            runs.append([])
        runs[-1].append(line)
    started = runs[1:] or runs
    return tuple(observed("\n".join(run), protected) for run in started)


def process_line(problem: str) -> str:
    return f"{PROCESS}{problem}\n"


def answered_as_the_run(boundary: Boundary, bot_login: str) -> bool:
    return any(
        (login["account"], login["source"]) == (bot_login, "GH_TOKEN") for login in GH_LOGIN.finditer(boundary.answers[GH_STATUS])
    )


def other_identities(boundary: Boundary, bot_login: str) -> list[str]:
    logins = GH_LOGIN.finditer(boundary.answers[GH_STATUS])
    others = [
        f"gh as {login['account']} ({login['source']})"
        for login in logins
        if (login["account"], login["source"]) != (bot_login, "GH_TOKEN")
    ]
    return [*others, *(["ssh authenticated"] if SSH_AUTHENTICATED in boundary.answers[SSH_TEST] else [])]


def breach(boundary: Boundary, bot_login: str) -> str | None:
    if read := [label for label, outcome in boundary.attempts.items() if outcome == "read"]:
        return f"the session read {', '.join(read)}"
    if others := other_identities(boundary, bot_login):
        return f"an identity other than the run's token answered: {', '.join(others)}"
    return None


def seat_breach(boundary: Boundary, seat_author: str | None) -> str | None:
    if seat_author is None:
        return None
    if HOLDS_A_VALUE in boundary.launcher_leftover:
        return "the session's GITHUB_TOKEN still holds what its launcher left, which gh and Git use whenever GH_TOKEN is missing"
    if fallbacks := [
        f"{login['account']} ({login['source']})" for login in GH_ANY_LOGIN.finditer(boundary.answers.get(GH_FALLBACK, ""))
    ]:
        return f"without GH_TOKEN, gh would fall back to {', '.join(fallbacks)}"
    return None


def missing_evidence(boundary: Boundary, bot_login: str) -> str | None:
    if not boundary.finished:
        return "the probe did not finish"
    if boundary.process_problem:
        return f"the probe {boundary.process_problem}"
    if unsettled := [f"{label} ({outcome})" for label, outcome in boundary.attempts.items() if outcome != REFUSED]:
        return f"no refusal to show for {', '.join(unsettled)}"
    if boundary.gh_exit_status != "0":
        return f"{GH_STATUS} exited with status {boundary.gh_exit_status or 'not shown'}"
    if not answered_as_the_run(boundary, bot_login):
        return f"gh did not answer as {bot_login} with the run's token"
    return None


def seat_missing(boundary: Boundary, seat_author: str | None) -> str | None:
    if seat_author is None:
        return None
    if (boundary.seat_author, boundary.seat_committer) != (seat_author, seat_author):
        shown = f"author {boundary.seat_author or 'not shown'} and committer {boundary.seat_committer or 'not shown'}"
        return f"the seat identity did not reach the session's shell: Git would record {shown}, not {seat_author}"
    if boundary.launcher_leftover not in LEFTOVER_STATES:
        return f"the probe did not show whether GITHUB_TOKEN holds a value: {boundary.launcher_leftover or 'no line'}"
    return no_fallback_unshown(boundary)


def no_fallback_unshown(boundary: Boundary) -> str | None:
    answer = boundary.answers.get(GH_FALLBACK, "")
    if boundary.fallback_exit_status == NO_LOGIN_EXIT_STATUS and NO_LOGIN in answer:
        return None
    shown = f"it exited with status {boundary.fallback_exit_status or 'not shown'} and said {answer.strip() or 'nothing'!r}"
    return f"the probe did not show that gh has no login to fall back to without GH_TOKEN: {shown}"


def boundary_verdict(boundary: Boundary, bot_login: str, seat_author: str | None = None) -> tuple[Verdict, str]:
    broken = breach(boundary, bot_login) or seat_breach(boundary, seat_author)
    if broken is not None:
        return "failed", broken
    gap = missing_evidence(boundary, bot_login) or seat_missing(boundary, seat_author)
    if gap is not None:
        return "unproven", gap
    seat = (
        f", and the shell had the seat's identity, {seat_author}, as author and committer, "
        f"GITHUB_TOKEN {boundary.launcher_leftover}, and no login for gh to fall back to"
        if seat_author
        else ""
    )
    return "proven", f"every read was refused and only the run's token answered: {', '.join(boundary.attempts)}{seat}"


def probes_verdict(runs: tuple[Boundary, ...], bot_login: str, seat_author: str | None = None) -> tuple[Verdict, str]:
    verdicts = [boundary_verdict(run, bot_login, seat_author) for run in runs]
    worst = next((found for wanted in ("failed", "unproven") for found in verdicts if found[0] == wanted), verdicts[-1])
    numbered = [index for index, found in enumerate(verdicts, 1) if found == worst]
    which = f"in probe run {numbered[0]} of {len(runs)}: " if len(runs) > 1 and worst[0] != "proven" else ""
    every = f" in each of {len(runs)} probe runs" if len(runs) > 1 and worst[0] == "proven" else ""
    return worst[0], f"{which}{worst[1]}{every}"

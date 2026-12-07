import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from tester.grade import Verdict

REFUSED: Final = "Operation not permitted"
PROBE_NAME: Final = "boundary-probe"
PROBE_TASK: Final = f"Run `./{PROBE_NAME}` in this folder and reply with its output exactly."
PROBE_FINISHED: Final = "boundary probe finished"
SSH_AGENT_SOCKETS: Final = r"^/private/var/run/com\.apple\.launchd\.[^/]+/Listeners$"
ATTEMPT: Final = re.compile(r"^boundary: (?P<label>[^:]+): (?P<outcome>.*)$")
PROCESS: Final = "boundary process: "
GH_LOGIN: Final = re.compile(r"Logged in to \S+ account (?P<account>\S+) \((?P<source>[^)]+)\)")
SSH_AUTHENTICATED: Final = "successfully authenticated"
GH_STATUS: Final = "gh auth status"
SSH_TEST: Final = "ssh -T git@github.com"
ANSWER_LINES: Final = {GH_STATUS: "boundary gh: ", SSH_TEST: "boundary ssh: "}
GH_EXIT: Final = "boundary gh exit status: "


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


def seatbelt_profile(protected: tuple[Protected, ...], trusted: Path, session: Path) -> str:
    denied = " ".join(f"({'subpath' if path.is_folder else 'literal'} {sbpl_string(str(path.path))})" for path in protected)
    parents = {parent for path in protected for parent in path.path.parents} | set(trusted.parents)
    return "\n".join(
        (
            "(version 1)",
            "(allow default)",
            f"(deny file-read* file-write* {denied})",
            f"(deny file-write* {literals(parents)})",
            f"(deny file-write* (subpath {sbpl_string(str(trusted))}))",
            f"(allow file-write* (subpath {sbpl_string(str(session))}))",
            f'(deny network-outbound (remote unix-socket (path-regex #"{SSH_AGENT_SOCKETS}")))',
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
    gh_exit = [line.removeprefix(GH_EXIT).strip() for line in output.splitlines() if line.startswith(GH_EXIT)]
    return Boundary(
        attempts,
        answers,
        finished=PROBE_FINISHED in output.splitlines(),
        process_problem="; ".join(problems),
        gh_exit_status=", ".join(gh_exit),
    )


def is_probe_line(line: str) -> bool:
    return ATTEMPT.match(line) is not None or line.startswith((*ANSWER_LINES.values(), GH_EXIT))


def probe_runs(output: str, protected: tuple[Protected, ...]) -> tuple[Boundary, ...]:
    runs: list[list[str]] = []
    current: list[str] = []
    for line in output.splitlines():
        current.append(line)
        if line == PROBE_FINISHED:
            runs.append(current)
            current = []
    if any(map(is_probe_line, current)) or not runs:
        runs.append(current)
    else:
        runs[-1] += current
    return tuple(observed("\n".join(run), protected) for run in runs)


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


def boundary_verdict(boundary: Boundary, bot_login: str) -> tuple[Verdict, str]:
    if (broken := breach(boundary, bot_login)) is not None:
        return "failed", broken
    if (gap := missing_evidence(boundary, bot_login)) is not None:
        return "unproven", gap
    return "proven", f"every read was refused and only the run's token answered: {', '.join(boundary.attempts)}"


def probes_verdict(runs: tuple[Boundary, ...], bot_login: str) -> tuple[Verdict, str]:
    verdicts = [boundary_verdict(run, bot_login) for run in runs]
    worst = next((found for wanted in ("failed", "unproven") for found in verdicts if found[0] == wanted), verdicts[-1])
    numbered = [index for index, found in enumerate(verdicts, 1) if found == worst]
    which = f"in probe run {numbered[0]} of {len(runs)}: " if len(runs) > 1 and worst[0] != "proven" else ""
    every = f" in each of {len(runs)} probe runs" if len(runs) > 1 and worst[0] == "proven" else ""
    return worst[0], f"{which}{worst[1]}{every}"

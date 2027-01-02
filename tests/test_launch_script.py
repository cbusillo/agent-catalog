import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tester.harness import catalog_launcher
from unique_names import unique_name

CATALOG = Path(__file__).resolve().parents[1]
SCRIPT = CATALOG / "skills" / "launch" / "scripts" / "launch.py"
BLOCKERS = {str(path) for path in (CATALOG / "skills").glob("*/scripts/refuse-*.py")}
USING_SKILLS = (CATALOG / "seat" / "using-skills.md").read_text()
BOT = {"GIT_AUTHOR_NAME": "seat-app[bot]", "GIT_CONFIG_KEY_0": "credential.helper", "GH_TOKEN": "", "A_HOOK": 'say "é" \\ twice'}
FAILED = 2
REFUSED = 1
GONE_WITHIN_SECONDS = 10
AGENT = """#!/bin/sh
printf '%s' "${TMUX-unset}" > "$AGENT_SAW"
printf '%s %s %s %s %s' "${ANTHROPIC_API_KEY-unset}" "${ANTHROPIC_AUTH_TOKEN-unset}" "${CLAUDE_CODE_OAUTH_TOKEN-unset}" \
  "${OPENAI_API_KEY-unset}" "${CODEX_API_KEY-unset}" > "$AGENT_SAW.credentials"
printf '%s %s' "${CLAUDE_CONFIG_DIR-unset}" "${CODEX_HOME-unset}" > "$AGENT_SAW.profile"
printf '%s' "${DISCORD_BLUE_SESSION_KIND-unset}" > "$AGENT_SAW.kind"
printf '%s\n' "$@" > "$AGENT_SAW.arguments"
printf '%s %s' "${AGENT_EVIDENCE_ROOT-unset}" "${AGENT_KEEP_ROOT-unset}" > "$AGENT_SAW.evidence"
printf '%s %s' "${VIRTUAL_ENV-unset}" "$PATH" > "$AGENT_SAW.path"
cat > "$AGENT_SAW.brief"
while [ ! -e "$AGENT_MAY_END" ]; do sleep 0.05; done
echo "Done. Result: RESULT-1234"
"""
CONTEXT_PANEL = """#!/bin/sh
printf '%s\n' "$*" >> "$PANEL_CALLS"
case "$1" in
--account-snapshot) cat "$PANEL_SNAPSHOT"; exit "${PANEL_SNAPSHOT_EXIT:-0}" ;;
--record-launch) cat >> "$PANEL_RECEIPTS"; echo >> "$PANEL_RECEIPTS"; exit "${PANEL_RECEIPT_EXIT:-0}" ;;
esac
exit 64
"""
GH = f"""#!{sys.executable}
import os
import sys
from pathlib import Path

from graphql import build_schema, graphql_sync

SCHEMA = build_schema(
    "type Query {{ repository(owner: String!, name: String!): Repository }}"
    "type Repository {{ object(expression: String): GitObject }}"
    "interface GitObject {{ oid: ID }}"
    "type Blob implements GitObject {{ oid: ID text: String }}"
)
MERGED = Path(os.environ["MERGED"])


def repository(info, owner, name):
    with (MERGED / "asked").open("a") as asked:
        asked.write(f"{{owner}}/{{name}}\\n")
    if name == os.environ.get("GH_REFUSES"):
        sys.exit("gh: Bad credentials (HTTP 401)")

    def named(info, expression):
        file = MERGED / owner / name / expression
        return {{"__typename": "Blob", "text": file.read_text()}} if file.is_file() else None

    return {{"object": named}}


if sys.argv[1:3] == ["repo", "view"]:
    print(sys.argv[3].rpartition(":")[2].removesuffix(".git"))
    sys.exit()
given = dict(word.split("=", 1) for word in sys.argv if "=" in word)
answer = graphql_sync(SCHEMA, given.pop("query"), {{"repository": repository}}, variable_values=given)
if answer.errors:
    sys.exit(f"gh: {{answer.errors[0].message}}")
shown = {{"data": answer.data}}
for key in sys.argv[sys.argv.index("--jq") + 1].split(".")[1:]:
    shown = shown and shown[key]
print(shown or "")
"""
OVERALL = 'Overall "first" rule.\n' + "A rule with a \\\\ and an é in it.\n" * 600 + "Overall last rule."
OWN = "Own first rule.\n" + "Another rule.\n" * 600 + "Own last rule."
CLAUDE_ACCOUNT = {"id": "anthropic-0001", "provider": "anthropic", "configurationID": "claude-source", "label": "work"}
CODEX_ACCOUNT = {"id": "openai-0001", "provider": "openai", "configurationID": "codex-source", "label": "main"}
UNREACHED_TMUX = "#!/bin/sh\necho 'the launcher reached tmux' >&2\nexit 1\n"
needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="the launcher runs agent sessions in tmux")


def rooms(*providers: str, state: str = "spare") -> list[dict[str, str]]:
    return [{"provider": provider, "state": state} for provider in providers]


class Seat:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.tools = folder / "bin"
        self.root = folder / "sessions"
        self.accounts = folder / "private" / "accounts.json"
        self.profiles = folder / "profiles"
        self.rooms = rooms("google", "anthropic", "openai")
        self.bot_settings = folder / ".agent-seat" / "bot" / "claude.json"
        self.script = SCRIPT

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.tools}:{os.environ['PATH']}",
            "HOME": str(self.folder),
            "AGENT_SESSION_ROOT": str(self.root),
            "LAUNCH_RECORD": str(self.folder / "launch.jsonl"),
            "AGENT_SAW": str(self.folder / "agent-saw"),
            "AGENT_MAY_END": str(self.folder / "may-end"),
            "AGENT_ACCOUNTS": str(self.accounts),
            "CONTEXT_PANEL": str(self.tools / "context-panel"),
            "PANEL_SNAPSHOT": str(self.folder / "snapshot.json"),
            "PANEL_RECEIPTS": str(self.folder / "receipts.jsonl"),
            "PANEL_CALLS": str(self.folder / "panel-calls"),
            "MERGED": str(self.folder / "merged"),
            **extra,
        }

    def stand_in(self, program: str, script: str) -> None:
        (self.tools / program).write_text(script)
        (self.tools / program).chmod(0o755)

    def launch(self, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(self.script), *arguments]
        return subprocess.run(command, cwd=self.folder, env=self.env(**extra), capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own launcher

    def record(self, name: str = "demo") -> dict[str, Any]:
        return json.loads((self.root / f"{name}.json").read_text())

    def runs(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (self.folder / "launch.jsonl").read_text().splitlines()]

    def use_next(self, *accounts: dict[str, str], picks: tuple[str, ...], saved: datetime | None = None) -> None:
        self.use_next_answers(
            *accounts, answers=[{"provider": pick.split("-")[0], "accountID": pick} for pick in picks], saved=saved
        )

    def use_next_answers(self, *accounts: dict[str, str], answers: list[dict[str, str]], saved: datetime | None = None) -> None:
        snapshot = {
            "schemaVersion": 1,
            "savedAt": (saved or datetime.now(UTC)).isoformat(),
            "accounts": list(accounts),
            "answers": {"useNext": answers, "providersByRoom": self.rooms},
        }
        (self.folder / "snapshot.json").write_text(json.dumps(snapshot))

    def seat_file(self, *entries: dict[str, str]) -> None:
        self.accounts.parent.mkdir(mode=0o700, exist_ok=True)
        self.accounts.write_text(json.dumps(list(entries)))
        self.accounts.chmod(0o600)

    def profile(self, name: str) -> str:
        folder = self.profiles / name
        folder.mkdir(parents=True, exist_ok=True)
        return str(folder)

    def checkout(self, repository: str = "example/project") -> str:
        folder = self.folder / "checkout"
        folder.mkdir()
        for arguments in (["init", "-q"], ["remote", "add", "origin", f"git@github.com:{repository}.git"]):
            command = ["git", "-C", str(folder), *arguments]
            subprocess.run(command, check=True)  # noqa: S603 git on a folder the test made
        return str(folder)

    def start_in(self, checkout: str, harness: str, **extra: str) -> subprocess.CompletedProcess[str]:
        self.stand_in("codex", AGENT)
        why = ("--harness", harness, "--because", "a test")
        return self.launch("start", "demo", "--brief", "brief.md", "--cwd", checkout, *why, **extra)

    def instructions_given_to(self, harness: str) -> str:
        if harness == "codex":
            home = Path(self.saw(".profile").split()[1])
            return tomllib.loads((home / "config.toml").read_text())["developer_instructions"]
        given = self.record()["command"]
        return Path(given[given.index("--append-system-prompt-file") + 1]).read_text()

    def receipts(self) -> list[dict[str, Any]]:
        path = self.folder / "receipts.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines() if line] if path.exists() else []

    def saw(self, suffix: str) -> str:
        path = self.folder / f"agent-saw{suffix}"
        deadline = time.monotonic() + GONE_WITHIN_SECONDS
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return path.read_text()

    def has_a_bot(self) -> None:
        self.bot_settings.parent.mkdir(parents=True)
        self.bot_settings.write_text(json.dumps({"env": BOT}))

    def has_a_claude_and_a_codex_account(self) -> None:
        self.use_next(CLAUDE_ACCOUNT, CODEX_ACCOUNT, picks=(CLAUDE_ACCOUNT["id"], CODEX_ACCOUNT["id"]))
        self.seat_file(entry(CLAUDE_ACCOUNT, self.profile("claude-work")), entry(CODEX_ACCOUNT, self.profile("codex-main")))
        (self.profiles / "codex-main" / "auth.json").write_text("the login")

    def let_the_agent_end(self, name: str = "demo") -> None:
        (self.folder / "may-end").touch()
        pid = str(self.record(name)["pid"])
        deadline = time.monotonic() + GONE_WITHIN_SECONDS
        while is_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)


def entry(account: dict[str, str], profile: str, **extra: str) -> dict[str, str]:
    return {"provider": account["provider"], "configurationID": account["configurationID"], "profile": profile, **extra}


def is_alive(pid: str) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    return True


def tmux_on(socket: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    clean = {key: value for key, value in os.environ.items() if key not in {"TMUX", "TMUX_PANE"}}
    command = ["tmux", "-f", "/dev/null", "-S", str(socket), *arguments]
    return subprocess.run(command, env=clean, capture_output=True, text=True, check=False)  # noqa: S603 tmux on a socket the test made


def end_every_server(seat: Seat) -> None:
    folder: Path = catalog_launcher().socket_folder_of(seat.root)
    for socket in folder.iterdir() if folder.is_dir() else ():
        tmux_on(socket, "kill-server")
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def seat(tmp_path: Path) -> Generator[Seat]:
    made = Seat(tmp_path)
    made.tools.mkdir()
    made.stand_in("claude", AGENT)
    made.stand_in("context-panel", CONTEXT_PANEL)
    made.stand_in("gh", GH)
    for repository, text in (("cbusillo/direction", OVERALL), ("example/project", OWN)):
        (tmp_path / "merged" / repository).mkdir(parents=True)
        (tmp_path / "merged" / repository / "HEAD:DIRECTION.md").write_text(text)
    made.has_a_bot()
    made.has_a_claude_and_a_codex_account()
    (tmp_path / "brief.md").write_text("Reply with the result code.\n")
    yield made
    (tmp_path / "may-end").touch()
    end_every_server(made)


@pytest.fixture
def decoy(tmp_path: Path) -> Generator[Path]:
    if shutil.which("tmux") is None:
        pytest.skip("the launcher runs agent sessions in tmux")
    socket = Path("/tmp").resolve() / f"agent-catalog-test-{unique_name(tmp_path)}"  # noqa: S108 a short socket path of the test's own
    tmux_on(socket, "new-session", "-d", "-s", "shared-work", "sleep", "300")
    yield socket
    tmux_on(socket, "kill-server")
    socket.unlink(missing_ok=True)


def sessions_on(socket: Path) -> list[str]:
    return tmux_on(socket, "list-sessions", "-F", "#{session_name}").stdout.split()


def test_no_launcher_action_reaches_the_tmux_server_named_in_an_inherited_tmux_variable(seat: Seat, decoy: Path) -> None:
    inherited = {"TMUX": f"{decoy},1,0", "TMUX_PANE": "%0"}
    assert seat.launch("start", "demo", "--brief", "brief.md", **inherited).returncode == 0
    assert seat.launch("status", "demo", **inherited).returncode == 0
    seat.let_the_agent_end()
    assert seat.launch("close", "demo", **inherited).returncode == 0

    assert sessions_on(decoy) == ["shared-work"]


def test_a_launched_agent_sees_no_tmux_variable_pointing_at_any_server(seat: Seat, decoy: Path) -> None:
    seat.launch("start", "demo", "--brief", "brief.md", TMUX=f"{decoy},1,0", TMUX_PANE="%0")
    deadline = time.monotonic() + GONE_WITHIN_SECONDS
    while not (seat.folder / "agent-saw").exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    assert (seat.folder / "agent-saw").read_text() == "unset"


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_builder_outlives_the_python_of_its_launcher_because_it_gets_nothing_of_the_environment_uv_made_for_it(
    seat: Seat, harness: str
) -> None:
    seat.stand_in(harness, AGENT)
    made = seat.folder / "uv-cache" / "launch-1234"
    persons = f"/a/persons/venv/bin:{seat.env()['PATH']}"
    seat.launch(
        *("start", "demo", "--brief", "brief.md", "--harness", harness, "--because", "a test"),
        VIRTUAL_ENV=str(made),
        PATH=f"{made}/bin:{persons}",
    )

    assert seat.saw(".path") == f"unset {persons}"


@needs_tmux
def test_a_launched_claude_session_adds_no_co_author_trailer_or_pull_request_credit(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")

    assert claude_worker_settings(seat)["attribution"] == {"commit": "", "pr": "", "sessionUrl": False}


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_launched_session_is_marked_as_one_with_nobody_at_its_terminal_so_an_approval_cannot_hold_it_forever(
    seat: Seat, harness: str
) -> None:
    seat.stand_in(harness, AGENT)
    seat.launch(
        "start", "demo", "--brief", "brief.md", "--harness", harness, "--because", "a test", DISCORD_BLUE_SESSION_KIND="director"
    )

    assert seat.saw(".kind") == "spawned"


@needs_tmux
def test_close_refuses_a_running_session_and_leaves_it_running(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    closing = seat.launch("close", "demo")

    assert closing.returncode == REFUSED
    assert "still running" in closing.stdout
    assert seat.launch("status", "demo").stdout.startswith("demo: running")


@needs_tmux
def test_a_running_session_whose_socket_vanished_is_neither_ended_nor_closed(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    socket = Path(str(seat.record()["socket"]))
    socket.rename(socket.with_name("moved"))

    assert seat.launch("status", "demo").stdout.startswith("demo: unknown")
    assert seat.launch("close", "demo").returncode == FAILED
    assert is_alive(str(seat.record()["pid"]))
    assert seat.record().get("closed_at") is None


@needs_tmux
def test_close_stops_neither_server_when_another_took_over_the_recorded_socket_path(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    socket.rename(socket.with_name("moved"))
    tmux_on(socket, "new-session", "-d", "-s", "other-work", "sleep", "300")

    closing = seat.launch("close", "demo")

    assert closing.returncode == FAILED
    assert str(seat.record()["server_pid"]) in closing.stdout
    assert sessions_on(socket) == ["other-work"]
    assert is_alive(str(seat.record()["server_pid"]))
    assert seat.record().get("closed_at") is None


@needs_tmux
def test_close_leaves_a_process_someone_started_again_in_the_launched_pane(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    tmux_on(socket, "respawn-pane", "-t", str(seat.record()["pane_id"]), "sleep", "300")

    closing = seat.launch("close", "demo")

    assert closing.returncode == REFUSED
    assert tmux_on(socket, "list-panes", "-a", "-F", "#{pane_dead}").stdout.split() == ["0"]
    assert seat.record().get("closed_at") is None


@needs_tmux
def test_close_confirms_nothing_when_the_server_stops_answering_after_it_reported_the_end(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    real = shutil.which("tmux")
    seat.stand_in(
        "tmux",
        f'#!/bin/sh\n{real} "$@"\nstatus=$?\ncase "$*" in *,ended,running*) mv {socket} {socket}.moved;; esac\nexit $status\n',
    )

    closing = seat.launch("close", "demo")

    assert closing.returncode == FAILED
    assert str(seat.record()["server_pid"]) in closing.stdout
    assert is_alive(str(seat.record()["server_pid"]))
    assert seat.record().get("closed_at") is None
    assert [run["confirmed_gone"] for run in seat.runs()] == [False, False]


@needs_tmux
def test_a_session_whose_server_is_gone_is_closed_without_output(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    tmux_on(Path(str(seat.record()["socket"])), "kill-server")
    deadline = time.monotonic() + GONE_WITHIN_SECONDS
    while any(is_alive(str(seat.record()[process])) for process in ("pid", "server_pid")) and time.monotonic() < deadline:
        time.sleep(0.05)

    closing = seat.launch("close", "demo")

    assert closing.returncode == 0
    assert "no output was kept" in closing.stdout


@needs_tmux
def test_close_refuses_while_the_session_holds_a_window_the_launcher_did_not_start(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    socket = Path(str(seat.record()["socket"]))
    tmux_on(socket, "new-window", "-d", "-t", "demo", "sleep", "300")
    closing = seat.launch("close", "demo")
    panes = tmux_on(socket, "list-panes", "-a", "-F", "#{pane_dead}").stdout.split()

    assert closing.returncode == REFUSED
    assert "did not start" in closing.stdout
    assert seat.record().get("closed_at") is None
    assert panes == ["1", "0"]


@needs_tmux
def test_closing_a_closed_session_again_changes_nothing(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    first = seat.launch("close", "demo")
    record = (seat.root / "demo.json").read_text()

    again = seat.launch("close", "demo")

    assert "RESULT-1234" in first.stdout
    assert [run["confirmed_gone"] for run in seat.runs()] == [False, True, False]
    assert "already closed" in again.stdout
    assert (seat.root / "demo.json").read_text() == record


@needs_tmux
def test_start_and_close_name_the_launched_process_by_its_id_program_and_the_moment_its_start_began(seat: Seat) -> None:
    before = datetime.now(UTC)
    seat.launch("start", "demo", "--brief", "brief.md")
    after = datetime.now(UTC)
    seat.let_the_agent_end()
    seat.launch("close", "demo")
    runs, record = seat.runs(), seat.record()

    named = [(run["action"], run["name"], run["pid"], run["began_at"], run["program"]) for run in runs]
    assert named == [(action, "demo", record["pid"], record["started_at"], "claude") for action in ("start", "close")]
    assert before <= datetime.fromisoformat(runs[0]["began_at"]) <= datetime.fromisoformat(runs[0]["at"]) <= after


@needs_tmux
def test_a_start_without_a_language_setting_is_recorded_as_any_other(seat: Seat) -> None:
    done = seat.launch("start", "demo", "--brief", "brief.md", LC_ALL="C", LANG="C")

    assert (done.returncode, done.stdout.startswith("started demo")) == (0, True)
    seat.let_the_agent_end()
    assert seat.launch("close", "demo").returncode == 0


@needs_tmux
def test_a_name_too_long_for_a_socket_path_is_refused_before_anything_is_recorded(seat: Seat) -> None:
    starting = seat.launch("start", "a" * 63, "--brief", "brief.md")
    assert starting.returncode == REFUSED
    assert list(seat.root.glob("*.json")) == []


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv runs the catalog's scripts")
def test_the_launcher_runs_with_no_network_and_an_empty_uv_cache(seat: Seat) -> None:
    command = ["uv", "run", "--script", "--quiet", "--offline", "--python", sys.executable, str(SCRIPT), "status", "demo"]
    env = seat.env(UV_CACHE_DIR=str(seat.folder / "cache"))
    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own launcher
    assert (done.returncode, done.stderr) == (REFUSED, "")


def test_a_start_tmux_answered_unclearly_keeps_its_record_and_answers_unknown(seat: Seat) -> None:
    seat.stand_in("tmux", "#!/bin/sh\necho 'something unexpected'\n")

    starting = seat.launch("start", "demo", "--brief", "brief.md")
    closing = seat.launch("close", "demo")

    assert (starting.returncode, starting.stdout.split(":")[0]) == (FAILED, "UNKNOWN")
    assert seat.launch("status", "demo").stdout.startswith("demo: unknown")
    assert (closing.returncode, seat.record().get("closed_at")) == (FAILED, None)


@needs_tmux
def test_a_dead_socket_left_by_a_closed_session_does_not_stop_a_new_one_of_that_name(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    seat.let_the_agent_end()
    assert seat.launch("close", "demo").returncode == 0
    (seat.root / "demo.json").unlink()

    assert seat.launch("start", "demo", "--brief", "brief.md").returncode == 0


def test_close_refuses_a_session_the_launcher_never_started(seat: Seat) -> None:
    closing = seat.launch("close", "demo")

    assert closing.returncode == REFUSED
    assert "launch.py start" in closing.stdout


def test_a_record_of_the_wrong_shape_is_never_acted_on(seat: Seat) -> None:
    seat.root.mkdir()
    (seat.root / "demo.json").write_text(json.dumps({"name": "demo", "socket": 7}))

    assert seat.launch("close", "demo").returncode == FAILED


def test_start_and_close_of_one_name_wait_for_each_other(seat: Seat) -> None:
    seat.stand_in("tmux", UNREACHED_TMUX)
    seat.root.mkdir()
    with (seat.root / ".demo.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        closing, starting = [
            subprocess.Popen([sys.executable, str(SCRIPT), *action], cwd=seat.folder, env=seat.env(), stdout=subprocess.DEVNULL)  # noqa: S603 the catalog's own launcher
            for action in (("close", "demo"), ("start", "demo", "--brief", "brief.md"))
        ]
        wait_until_a_start_has_only_the_lock_left(seat)
        for waiting in (closing, starting):
            with pytest.raises(subprocess.TimeoutExpired):
                waiting.wait(timeout=1)
        assert nothing_recorded(seat)
        (seat.root / "demo.json").write_text(json.dumps({"name": "demo"}))
    assert closing.wait(timeout=GONE_WITHIN_SECONDS) == FAILED
    assert starting.wait(timeout=GONE_WITHIN_SECONDS) == REFUSED
    assert seat.receipts() == []


def wait_until_a_start_has_only_the_lock_left(seat: Seat) -> None:
    deadline = time.monotonic() + GONE_WITHIN_SECONDS
    while not (seat.folder / "panel-calls").exists():
        assert time.monotonic() < deadline, "the start never got as far as choosing an account"
        time.sleep(0.05)


def wait_for_the_agent(seat: Seat) -> str:
    return seat.saw(".profile")


def nothing_recorded(seat: Seat) -> bool:
    return [path.name for path in seat.root.iterdir() if path.suffix != ".lock"] == []


def start_codex(seat: Seat) -> subprocess.CompletedProcess[str]:
    seat.stand_in("codex", AGENT)
    return seat.launch("start", "demo", "--brief", "brief.md", "--harness", "codex", "--because", "a test")


def claude_worker_settings(seat: Seat) -> dict[str, Any]:
    wait_for_the_agent(seat)
    given = seat.record()["command"]
    return json.loads(Path(given[given.index("--settings") + 1]).read_text())


@needs_tmux
def test_a_claude_session_runs_on_the_profile_the_seat_file_maps_to_use_nexts_account(seat: Seat) -> None:
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == 0
    assert wait_for_the_agent(seat) == f"{seat.profiles / 'claude-work'} unset"
    assert "'work' Use next chose" in starting.stdout


@needs_tmux
def test_a_codex_session_shares_the_profiles_login_from_a_private_home_without_its_instructions(seat: Seat) -> None:
    profile = seat.profiles / "codex-main"
    (profile / "AGENTS.md").write_text("Personal instructions.\n")
    start_codex(seat)

    home = Path(wait_for_the_agent(seat).split()[1])
    assert (home / "auth.json").readlink() == profile / "auth.json"
    assert sorted(path.name for path in home.iterdir()) == ["auth.json", "config.toml", "skills"]
    assert (home.parent, home.stat().st_mode & 0o777) == (seat.root, 0o700)


@needs_tmux
def test_a_codex_worker_keeps_its_logins_limits_model_and_effort_but_no_personal_servers_apps_or_skills(seat: Seat) -> None:
    kept = {
        "approval_policy": "never",
        "approvals_reviewer": "user",
        "sandbox_mode": "read-only",
        "model": 'the "chosen" model',
        "model_reasoning_effort": "high",
    }
    lines = [f"{key} = {json.dumps(value)}" for key, value in kept.items()]
    personal = 'notify = ["a-program"]\n[mcp_servers.old]\ncommand = "a-server"\n'
    (seat.profiles / "codex-main" / "config.toml").write_text("\n".join([*lines, personal]))
    skill = seat.folder / "kept-elsewhere" / "group" / "old-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.touch()
    (seat.folder / ".agents").mkdir()
    (seat.folder / ".agents" / "skills").symlink_to(seat.folder / "kept-elsewhere")
    start_codex(seat)

    home = Path(wait_for_the_agent(seat).split()[1])
    [rule] = tomllib.loads((home / "config.toml").read_text())["skills"]["config"]
    assert (Path(rule["path"]).resolve(), rule["enabled"]) == (skill.resolve(), False)
    config = tomllib.loads((home / "config.toml").read_text())
    assert config.pop("developer_instructions")
    assert (config.pop("hooks")["PreToolUse"], config.pop("shell_environment_policy")) == (
        codex_blockers()["PreToolUse"],
        {"set": BOT},
    )
    assert config == {**kept, "features": {"apps": False}, "skills": {"config": [rule]}}


@needs_tmux
def test_a_claude_worker_keeps_its_logins_limits_model_and_effort_but_loads_only_the_repositorys_files(seat: Seat) -> None:
    kept = {
        "permissions": {"defaultMode": "plan", "deny": ["Bash(rm *)"]},
        "skipDangerousModePermissionPrompt": True,
        "autoMode": {"allow": ["reading"]},
        "sandbox": {"enabled": True},
        "model": "chosen",
        "modelSettings": {"chosen": {"effortLevel": "low"}},
        "effortLevel": "high",
    }
    personal: dict[str, Any] = {"hooks": {"Stop": []}, "enabledPlugins": {"old": True}, "env": {"A": "b"}, "autoMemoryEnabled": True}
    (seat.profiles / "claude-work" / "settings.json").write_text(json.dumps(kept | personal))
    seat.launch("start", "demo", "--brief", "brief.md")

    settings = claude_worker_settings(seat)
    equipment = {name: settings.pop(name) for name in ("env", "hooks")}
    assert settings == kept | {"attribution": {"commit": "", "pr": "", "sessionUrl": False}, "autoMemoryEnabled": False}
    assert equipment["env"] == BOT
    assert seat.saw(".arguments").startswith("-p\n--setting-sources\nproject\n--strict-mcp-config\n--settings\n")


def codex_blockers() -> dict[str, Any]:
    commands = [{"type": "command", "command": f'uv run --script --quiet "{script}"'} for script in sorted(BLOCKERS)]
    return {"PreToolUse": [{"matcher": "Bash", "hooks": commands}]}


def printed_by(command: str) -> str:
    return subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=True).stdout  # noqa: S603 a hook of this catalog


@needs_tmux
def test_a_claude_builder_has_every_skill_the_reminder_in_all_three_places_every_blocker_and_the_bot(seat: Seat) -> None:
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    settings = claude_worker_settings(seat)
    hooks = settings["hooks"]
    words = seat.saw(".arguments").splitlines()
    plugin = Path(words[words.index("--plugin-dir") + 1])
    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text()) == {"name": "agent-catalog"}
    assert (plugin / "skills").resolve() == CATALOG / "skills"
    assert hooks["PreToolUse"] == codex_blockers()["PreToolUse"]
    assert USING_SKILLS in seat.instructions_given_to("claude")
    assert (hooks["SessionStart"][0]["matcher"], printed_by(hooks["SessionStart"][0]["hooks"][0]["command"])) == (
        "compact",
        USING_SKILLS,
    )
    assert "load it before acting" in printed_by(hooks["UserPromptSubmit"][0]["hooks"][0]["command"])
    assert settings["env"] == BOT
    assert "has this catalog's skills, skill reminder and blockers and the bot's git and gh." in starting.stdout
    assert "MISSING this catalog" not in starting.stdout


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_builder_is_told_a_message_from_its_seat_may_correct_its_work_but_never_widens_what_it_may_do(
    seat: Seat, harness: str
) -> None:
    seat.start_in(seat.checkout(), harness)

    told = seat.instructions_given_to(harness)
    assert "A message from the seat that started you may correct your work, and never widens what you may do." in told


@needs_tmux
def test_a_codex_builder_has_every_skill_the_reminder_the_bot_and_blockers_it_runs_with_nobody_there_to_trust_them(
    seat: Seat,
) -> None:
    starting = start_codex(seat)

    home = Path(wait_for_the_agent(seat).split()[1])
    config = tomllib.loads((home / "config.toml").read_text())
    assert (home / "skills" / "agent-catalog").resolve() == CATALOG / "skills"
    assert config["hooks"]["PreToolUse"] == codex_blockers()["PreToolUse"]
    assert seat.saw(".arguments").splitlines() == ["exec", "--dangerously-bypass-hook-trust"]
    assert config["shell_environment_policy"] == {"set": BOT}
    assert USING_SKILLS in config["developer_instructions"]
    assert "has this catalog's skills, skill reminder and blockers and the bot's git and gh." in starting.stdout
    assert "accepts messages" not in starting.stdout


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_builder_has_its_seats_evidence_and_keep_folders_and_is_told_them_in_what_outlives_a_summary(
    seat: Seat, harness: str
) -> None:
    seat.start_in(str(seat.folder), harness, AGENT_EVIDENCE_ROOT="/example/evidence", AGENT_KEEP_ROOT="/example/keep")

    told = seat.instructions_given_to(harness)
    assert seat.saw(".evidence") == "/example/evidence /example/keep"
    assert "in `$AGENT_EVIDENCE_ROOT/REPOSITORY/TASK`, never in a checkout" in told
    assert "AGENT_EVIDENCE_ROOT is `/example/evidence`" in told
    assert "goes in `$AGENT_KEEP_ROOT/REPOSITORY/TASK` instead" in told
    assert "AGENT_KEEP_ROOT is `/example/keep`" in told


@needs_tmux
def test_a_builder_whose_seat_names_no_evidence_or_keep_folder_is_not_sent_to_an_empty_one(seat: Seat) -> None:
    seat.start_in(str(seat.folder), "claude")

    told = seat.instructions_given_to("claude")
    assert "AGENT_EVIDENCE_ROOT" not in told
    assert "AGENT_KEEP_ROOT" not in told


def a_copy_that_runs_alone(seat: Seat) -> Path:
    copy = seat.folder / "installed" / "skills" / "launch" / "scripts" / "launch.py"
    copy.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, copy)
    return copy


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_copy_that_runs_alone_still_starts_a_builder_and_says_it_lacks_the_rest_of_the_catalog(seat: Seat, harness: str) -> None:
    seat.script = a_copy_that_runs_alone(seat)
    starting = seat.start_in(str(seat.folder), harness)

    words = seat.saw(".arguments").splitlines()
    assert starting.returncode == 0, starting.stdout
    assert "MISSING this catalog's skills, skill reminder and blockers: this launcher is a copy that runs alone" in starting.stdout
    assert "has the bot's git and gh." in starting.stdout
    assert "--plugin-dir" not in words
    assert "--dangerously-bypass-hook-trust" not in words
    assert "Using skills" not in seat.instructions_given_to(harness)
    if harness == "claude":
        assert "hooks" not in claude_worker_settings(seat)
    else:
        home = Path(seat.saw(".profile").split()[1])
        assert "hooks" not in tomllib.loads((home / "config.toml").read_text())
        assert sorted(path.name for path in home.iterdir()) == ["auth.json", "config.toml"]


@needs_tmux
@pytest.mark.parametrize("settings", [None, "not json", "{}", '{"env": {}}', '{"env": {"GH_TOKEN": 1}}'])
def test_a_builder_without_a_readable_bot_is_refused_instead_of_acting_as_whoever_started_it(
    seat: Seat, settings: str | None
) -> None:
    seat.bot_settings.unlink()
    if settings is not None:
        seat.bot_settings.write_text(settings)
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == REFUSED
    assert f"the bot's settings {seat.bot_settings.resolve()} could not be read" in starting.stdout
    assert "Start a seat once, as the catalog's docs/seat.md shows, to set the bot up" in starting.stdout
    assert not list(seat.root.iterdir())
    assert not (seat.folder / "agent-saw").exists()


@needs_tmux
def test_the_bot_is_read_from_the_seat_root_the_environment_names(seat: Seat) -> None:
    elsewhere = seat.folder / "another-seat-root"
    (elsewhere / "bot").mkdir(parents=True)
    (elsewhere / "bot" / "claude.json").write_text(json.dumps({"env": {"GIT_AUTHOR_NAME": "another[bot]"}}))
    seat.launch("start", "demo", "--brief", "brief.md", AGENT_SEAT_ROOT=str(elsewhere))

    assert claude_worker_settings(seat)["env"] == {"GIT_AUTHOR_NAME": "another[bot]"}


@needs_tmux
def test_a_start_with_no_account_chosen_gets_none_of_the_equipment_and_no_word_about_it(seat: Seat) -> None:
    starting = seat.launch("start", "demo", "--brief", "brief.md", "--harness", "claude", AGENT_ACCOUNTS="")

    words = seat.saw(".arguments").splitlines()
    assert starting.returncode == 0, starting.stdout
    assert json.loads(words[words.index("--settings") + 1]) == {"attribution": {"commit": "", "pr": "", "sessionUrl": False}}
    assert "--plugin-dir" not in words
    assert "Its worker" not in starting.stdout


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_worker_is_told_it_is_a_builder_and_has_the_whole_merged_direction_of_both_repositories_not_its_old_checkouts(
    seat: Seat, harness: str
) -> None:
    checkout = seat.checkout()
    (Path(checkout) / "DIRECTION.md").write_text("An old rule.")
    starting = seat.start_in(checkout, harness)
    given = seat.instructions_given_to(harness)

    assert starting.returncode == 0, starting.stdout
    assert given.startswith("You are a builder:")
    assert "Load the `supervise` skill" not in given
    assert "as Chris only on a command he asked for or approved" in given
    assert given.index("DIRECTION.md of cbusillo/direction") < given.index(OVERALL) < given.index("DIRECTION.md of example/project")
    assert given.index("DIRECTION.md of example/project") < given.index(OWN)
    assert "An old rule." not in given
    assert "has the DIRECTION.md of cbusillo/direction" in starting.stdout
    assert "has the DIRECTION.md of example/project" in starting.stdout
    assert "Overall last rule." not in (seat.root / "demo.json").read_text() + (seat.folder / "launch.jsonl").read_text()


@needs_tmux
@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize(
    ("refused", "missing", "kept"), [("direction", "cbusillo/direction", OWN), ("project", "example/project", OVERALL)]
)
def test_a_direction_that_cannot_be_read_still_starts_a_worker_and_both_are_told_which_one_is_missing(
    seat: Seat, harness: str, refused: str, missing: str, kept: str
) -> None:
    starting = seat.start_in(seat.checkout(), harness, GH_REFUSES=refused)
    given = seat.instructions_given_to(harness)

    assert starting.returncode == 0, starting.stdout
    assert f"DIRECTION.md of {missing} is MISSING" in given
    assert "Bad credentials" in given
    assert kept in given
    assert f"MISSING the DIRECTION.md of {missing}" in starting.stdout


@needs_tmux
def test_a_worker_outside_any_repository_is_told_its_own_direction_is_missing_and_why(seat: Seat) -> None:
    starting = seat.start_in(str(seat.folder), "claude")

    assert "not a git repository" in seat.instructions_given_to("claude")
    assert f"MISSING the DIRECTION.md of the repository at {seat.folder.resolve()}" in starting.stdout


@needs_tmux
def test_a_repository_without_a_direction_file_says_so_in_one_line_rather_than_as_a_failure(seat: Seat) -> None:
    (seat.folder / "merged" / "example" / "project" / "HEAD:DIRECTION.md").unlink()
    starting = seat.start_in(seat.checkout(), "claude")

    for told in (seat.instructions_given_to("claude"), starting.stdout):
        assert "example/project has no DIRECTION.md." in told.splitlines()
        assert "MISSING" not in told


@needs_tmux
def test_a_worker_in_the_overall_direction_repository_gets_that_file_once_from_one_request(seat: Seat) -> None:
    starting = seat.start_in(seat.checkout("cbusillo/direction"), "claude")

    assert seat.instructions_given_to("claude").count(OVERALL) == 1
    assert starting.stdout.count("DIRECTION.md of cbusillo/direction") == 1
    assert (seat.folder / "merged" / "asked").read_text().splitlines() == ["cbusillo/direction"]


@needs_tmux
@pytest.mark.parametrize(("harness", "file"), [("claude", "claude-work/settings.json"), ("codex", "codex-main/config.toml")])
def test_a_login_whose_settings_cannot_be_read_is_refused_rather_than_run_under_other_limits(
    seat: Seat, harness: str, file: str
) -> None:
    seat.stand_in("codex", AGENT)
    (seat.profiles / file).write_text("{ broken")
    starting = seat.launch("start", "demo", "--brief", "brief.md", "--harness", harness, "--because", "a test")

    assert starting.returncode == REFUSED
    assert Path(file).name in starting.stdout
    assert str(seat.profiles) not in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
@pytest.mark.parametrize(
    "limit",
    [
        "approval_policy = {granular = {rules = true}}",
        "sandbox_workspace_write = {network_access = false}",
        "default_permissions = 'a'",
    ],
)
def test_a_codex_login_with_a_limit_the_launcher_cannot_pass_on_is_refused_by_name(seat: Seat, limit: str) -> None:
    (seat.profiles / "codex-main" / "config.toml").write_text(limit)
    starting = start_codex(seat)

    assert starting.returncode == REFUSED
    assert limit.split(maxsplit=1)[0] in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_a_codex_profile_without_a_login_file_is_refused_rather_than_started_signed_out(seat: Seat) -> None:
    (seat.profiles / "codex-main" / "auth.json").unlink()
    starting = start_codex(seat)

    assert starting.returncode == REFUSED
    assert "auth.json" in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_a_confirmed_automatic_start_sends_one_receipt_of_exactly_the_four_fields(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")

    [receipt] = seat.receipts()
    started = datetime.fromisoformat(seat.record()["started_at"]).astimezone(UTC).replace(microsecond=0)
    assert receipt == {
        "schemaVersion": 1,
        "provider": "anthropic",
        "accountID": CLAUDE_ACCOUNT["id"],
        "launchedAt": started.isoformat().replace("+00:00", "Z"),
    }
    assert "--record-launch --launcher agentcatalog" in (seat.folder / "panel-calls").read_text()


@needs_tmux
def test_no_profile_path_reaches_the_record_the_run_log_or_a_refusal(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    wait_for_the_agent(seat)
    seat.seat_file(entry(CLAUDE_ACCOUNT, str(seat.profiles / "moved-away")))
    refused = seat.launch("start", "other", "--brief", "brief.md")

    assert refused.returncode == REFUSED
    for text in ((seat.root / "demo.json").read_text(), (seat.folder / "launch.jsonl").read_text(), refused.stdout):
        assert str(seat.profiles) not in text


@needs_tmux
def test_a_failed_receipt_reports_the_running_session_and_a_second_start_launches_nothing(seat: Seat) -> None:
    starting = seat.launch("start", "demo", "--brief", "brief.md", PANEL_RECEIPT_EXIT="1")
    again = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == FAILED
    assert starting.stdout.startswith("started demo")
    assert "receipt was not sent" in starting.stdout
    assert seat.launch("status", "demo").stdout.startswith("demo: running")
    assert again.returncode == REFUSED
    assert (seat.folder / "panel-calls").read_text().count("--record-launch") == 1


@needs_tmux
def test_repeating_a_start_with_context_panel_down_still_says_the_session_exists(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md")
    record, asked = seat.record(), (seat.folder / "panel-calls").read_text()

    again = seat.launch("start", "demo", "--brief", "brief.md", PANEL_SNAPSHOT_EXIT="1")

    assert again.returncode == REFUSED
    assert "demo was already launched" in again.stdout
    assert (seat.folder / "panel-calls").read_text() == asked
    assert seat.record() == record


@needs_tmux
def test_a_snapshot_saved_too_long_ago_is_refused_before_anything_is_recorded(seat: Seat) -> None:
    seat.use_next(CLAUDE_ACCOUNT, picks=(CLAUDE_ACCOUNT["id"],), saved=datetime.now(UTC) - timedelta(minutes=16))
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == REFUSED
    assert "--refresh-now" in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_context_panel_unavailable_is_refused_with_recovery_and_the_profile_way_round(seat: Seat) -> None:
    starting = seat.launch("start", "demo", "--brief", "brief.md", CONTEXT_PANEL=str(seat.folder / "not-installed"))

    assert starting.returncode == REFUSED
    assert "--refresh-now" in starting.stdout
    assert "--profile FOLDER" in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_an_explicit_profile_starts_with_context_panel_and_the_seat_file_both_missing(seat: Seat) -> None:
    profile = seat.profile("chosen")
    gone = {"CONTEXT_PANEL": str(seat.folder / "not-installed"), "AGENT_ACCOUNTS": str(seat.folder / "no-file")}
    starting = seat.launch("start", "demo", "--brief", "brief.md", "--harness", "claude", "--profile", profile, **gone)

    assert starting.returncode == 0
    assert wait_for_the_agent(seat) == f"{profile} unset"
    assert seat.receipts() == []
    assert profile not in (seat.root / "demo.json").read_text()


@needs_tmux
def test_use_nexts_account_missing_from_the_seat_file_is_refused_with_the_entry_to_add(seat: Seat) -> None:
    seat.seat_file(entry(CODEX_ACCOUNT, seat.profile("codex-main")))
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == REFUSED
    assert '"configurationID": "claude-source"' in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_two_entries_matching_use_nexts_account_are_refused_rather_than_one_picked(seat: Seat) -> None:
    seat.seat_file(entry(CLAUDE_ACCOUNT, seat.profile("one")), entry(CLAUDE_ACCOUNT, seat.profile("two")))
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == REFUSED
    assert "2 entries" in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_a_source_several_accounts_share_is_refused_until_each_entry_names_its_member(seat: Seat) -> None:
    other = CLAUDE_ACCOUNT | {"id": "anthropic-0002", "label": "spare"}
    seat.use_next(CLAUDE_ACCOUNT, other, picks=(other["id"],))
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == REFUSED
    assert "label 'spare'" in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_a_shared_source_member_named_by_its_label_gets_its_own_profile(seat: Seat) -> None:
    other = CLAUDE_ACCOUNT | {"id": "anthropic-0002", "label": "spare"}
    seat.use_next(CLAUDE_ACCOUNT, other, picks=(other["id"],))
    seat.seat_file(entry(CLAUDE_ACCOUNT, seat.profile("work"), label="work"), entry(other, seat.profile("spare"), label="spare"))

    assert seat.launch("start", "demo", "--brief", "brief.md").returncode == 0
    assert wait_for_the_agent(seat) == f"{seat.profiles / 'spare'} unset"
    assert seat.receipts()[0]["accountID"] == "anthropic-0002"


@needs_tmux
def test_two_members_of_one_source_with_the_same_label_are_refused_as_ambiguous(seat: Seat) -> None:
    twin = CLAUDE_ACCOUNT | {"id": "anthropic-0002"}
    seat.use_next(CLAUDE_ACCOUNT, twin, picks=(twin["id"],))
    seat.seat_file(entry(CLAUDE_ACCOUNT, seat.profile("work"), label="work"))

    assert seat.launch("start", "demo", "--brief", "brief.md").returncode == REFUSED
    assert nothing_recorded(seat)


@needs_tmux
def test_a_provider_with_no_account_to_use_now_is_passed_over_unless_it_was_named(seat: Seat) -> None:
    shutil.copy(seat.tools / "claude", seat.tools / "codex")
    seat.use_next(CLAUDE_ACCOUNT, CODEX_ACCOUNT, picks=(CODEX_ACCOUNT["id"],))
    named = seat.launch("start", "named", "--brief", "brief.md", "--harness", "claude", "--because", "a test")
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert named.returncode == REFUSED
    assert "names no anthropic account" in named.stdout
    assert starting.returncode == 0, starting.stdout
    assert seat.record()["harness"] == "codex"


@needs_tmux
def test_a_seat_file_others_can_read_is_refused(seat: Seat) -> None:
    seat.accounts.chmod(0o644)

    assert seat.launch("start", "demo", "--brief", "brief.md").returncode == REFUSED
    assert nothing_recorded(seat)


@needs_tmux
@pytest.mark.parametrize("extra", [{"quota": "40"}, {"env": "ANTHROPIC_API_KEY=x"}, {"previous": "anthropic-0001"}])
def test_a_seat_file_entry_holding_anything_but_the_mapping_is_refused(seat: Seat, extra: dict[str, str]) -> None:
    seat.seat_file(entry(CLAUDE_ACCOUNT, seat.profile("claude-work"), **extra))

    assert seat.launch("start", "demo", "--brief", "brief.md").returncode == REFUSED
    assert nothing_recorded(seat)


@needs_tmux
def test_a_seat_with_no_account_file_set_still_launches_on_its_own_environment_rather_than_every_start_being_refused(
    seat: Seat,
) -> None:
    gone = {"CONTEXT_PANEL": str(seat.folder / "not-installed"), "AGENT_ACCOUNTS": ""}
    starting = seat.launch("start", "demo", "--brief", "brief.md", "--harness", "claude", CLAUDE_CONFIG_DIR="/own/profile", **gone)

    assert starting.returncode == 0
    assert wait_for_the_agent(seat) == "/own/profile unset"
    assert seat.saw(".arguments").splitlines() == [
        "-p",
        "--settings",
        '{"attribution": {"commit": "", "pr": "", "sessionUrl": false}}',
    ]
    assert seat.receipts() == []
    assert "no account chosen" in seat.runs()[-1]["message"]


CREDENTIALS = {
    "ANTHROPIC_API_KEY": "caller-key",
    "ANTHROPIC_AUTH_TOKEN": "caller-token",
    "CLAUDE_CODE_OAUTH_TOKEN": "caller-oauth",
    "OPENAI_API_KEY": "caller-openai",
    "CODEX_API_KEY": "caller-codex",
}


@needs_tmux
def test_a_chosen_claude_account_is_not_overridden_by_the_callers_anthropic_credentials(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md", **CREDENTIALS)

    assert seat.saw(".credentials") == "unset unset unset caller-openai caller-codex"


@needs_tmux
def test_a_chosen_codex_account_is_not_overridden_by_the_callers_openai_credentials(seat: Seat) -> None:
    shutil.copy(seat.tools / "claude", seat.tools / "codex")
    seat.launch("start", "demo", "--brief", "brief.md", "--harness", "codex", "--because", "a test", **CREDENTIALS)

    assert seat.saw(".credentials") == "caller-key caller-token caller-oauth unset unset"


@needs_tmux
def test_a_named_profile_is_not_overridden_by_the_callers_credentials(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md", "--harness", "claude", "--profile", seat.profile("chosen"), **CREDENTIALS)

    assert seat.saw(".credentials").startswith("unset unset unset ")


@needs_tmux
def test_a_launch_with_no_account_chosen_keeps_the_callers_credentials(seat: Seat) -> None:
    seat.launch("start", "demo", "--brief", "brief.md", "--harness", "claude", AGENT_ACCOUNTS="", **CREDENTIALS)

    assert seat.saw(".credentials") == "caller-key caller-token caller-oauth caller-openai caller-codex"


@needs_tmux
def test_use_next_pointing_at_another_providers_row_is_refused_rather_than_launched_on_it(seat: Seat) -> None:
    seat.use_next_answers(CLAUDE_ACCOUNT, CODEX_ACCOUNT, answers=[{"provider": "anthropic", "accountID": CODEX_ACCOUNT["id"]}])

    assert seat.launch("start", "demo", "--brief", "brief.md").returncode == REFUSED
    assert nothing_recorded(seat)


@needs_tmux
@pytest.mark.parametrize("row", [{"provider": None}, {"id": ""}], ids=["no provider", "empty id"])
def test_a_use_next_row_without_its_provider_or_id_is_refused_rather_than_crashing(seat: Seat, row: dict[str, Any]) -> None:
    broken = {key: value for key, value in (CLAUDE_ACCOUNT | row).items() if value is not None}
    seat.use_next_answers(broken, answers=[{"provider": "anthropic", "accountID": broken["id"]}])

    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == REFUSED
    assert "Traceback" not in starting.stderr
    assert nothing_recorded(seat)


def test_an_account_file_that_is_a_fifo_is_refused_without_waiting_for_a_writer(seat: Seat) -> None:
    seat.stand_in("tmux", UNREACHED_TMUX)
    seat.accounts.unlink()
    os.mkfifo(seat.accounts, 0o600)

    starting = subprocess.run(  # noqa: S603 the catalog's own launcher
        [sys.executable, str(SCRIPT), "start", "demo", "--brief", "brief.md"],
        cwd=seat.folder,
        env=seat.env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=GONE_WITHIN_SECONDS,
    )

    assert starting.returncode == REFUSED
    assert "only you can read" in starting.stdout


def test_the_entry_to_add_stays_valid_json_when_a_label_holds_quotes_and_backslashes(seat: Seat) -> None:
    odd = CLAUDE_ACCOUNT | {"label": 'say "hi" \\ there'}
    other = CLAUDE_ACCOUNT | {"id": "anthropic-0002", "label": "spare"}
    seat.use_next(odd, other, picks=(odd["id"],))
    seat.seat_file(entry(CODEX_ACCOUNT, seat.profile("codex-main")))
    seat.stand_in("tmux", UNREACHED_TMUX)

    starting = seat.launch("start", "demo", "--brief", "brief.md")

    wanted = json.loads(starting.stdout[starting.stdout.index("keep exactly one: ") + len("keep exactly one: ") :])
    assert wanted["label"] == odd["label"]


def test_a_tmux_timeout_names_the_operation_and_limit_but_not_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = catalog_launcher()

    def timed_out(command: list[str], **_: object) -> None:
        raise subprocess.TimeoutExpired(command, launcher.TMUX_SECONDS)

    monkeypatch.setattr(subprocess, "run", timed_out)
    with pytest.raises(launcher.UnknownError) as raised:
        launcher.tmux(Path("/private/socket"), "start-server", ";", "new-session", "-e", "CLAUDE_CONFIG_DIR=/private/profile")

    assert "/private" not in str(raised.value)
    assert f"tmux new-session did not answer within {launcher.TMUX_SECONDS} seconds" in str(raised.value)


@needs_tmux
@pytest.mark.parametrize(("first", "harness"), [("anthropic", "claude"), ("openai", "codex")])
def test_a_start_without_a_harness_runs_the_first_provider_by_room_that_it_can_start(seat: Seat, first: str, harness: str) -> None:
    shutil.copy(seat.tools / "claude", seat.tools / "codex")
    others = [provider for provider in ("anthropic", "openai") if provider != first]
    seat.rooms = rooms("google", first, *others)
    seat.use_next(CLAUDE_ACCOUNT, CODEX_ACCOUNT, picks=(CLAUDE_ACCOUNT["id"], CODEX_ACCOUNT["id"]))
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == 0, starting.stdout
    assert seat.record()["harness"] == seat.runs()[-1]["program"] == harness
    assert str(seat.tools / harness) in seat.record()["command"]
    assert seat.receipts()[0]["provider"] == first
    assert "short on quota" not in starting.stdout


@needs_tmux
def test_a_named_harness_wins_over_the_ranking_and_its_reason_is_kept(seat: Seat) -> None:
    shutil.copy(seat.tools / "claude", seat.tools / "codex")
    starting = seat.launch("start", "demo", "--brief", "brief.md", "--harness", "codex", "--because", "it reviews Claude's work")

    assert seat.record()["harness"] == "codex"
    assert seat.record()["why"] == "it reviews Claude's work"
    assert "it reviews Claude's work" in starting.stdout


@needs_tmux
@pytest.mark.parametrize(("claude", "every_one_is_short"), [("short", True), ("onPace", False)])
def test_a_start_says_so_only_when_every_provider_it_can_start_is_short(
    seat: Seat, claude: str, *, every_one_is_short: bool
) -> None:
    seat.rooms = [*rooms("google"), *rooms("anthropic", state=claude), *rooms("openai", state="short")]
    seat.use_next(CLAUDE_ACCOUNT, CODEX_ACCOUNT, picks=(CLAUDE_ACCOUNT["id"], CODEX_ACCOUNT["id"]))
    starting = seat.launch("start", "demo", "--brief", "brief.md")

    assert starting.returncode == 0, starting.stdout
    assert ("Every provider this launcher can start is short on quota" in starting.stdout) == every_one_is_short


@needs_tmux
@pytest.mark.parametrize(
    ("arguments", "accounts", "named"),
    [
        (("--harness", "codex"), None, "--because"),
        (("--model", "opus"), None, "--harness"),
        (("--because", "it is quick"), None, "--harness"),
        (("--profile", "/some/profile"), None, "--harness"),
        ((), "", "--harness"),
    ],
)
def test_a_start_that_leaves_the_agent_or_the_reason_open_is_refused_and_names_the_option(
    seat: Seat, arguments: tuple[str, ...], accounts: str | None, named: str
) -> None:
    extra = {} if accounts is None else {"AGENT_ACCOUNTS": accounts}
    starting = seat.launch("start", "demo", "--brief", "brief.md", *arguments, **extra)

    assert starting.returncode == REFUSED
    assert named in starting.stdout
    assert nothing_recorded(seat)


@needs_tmux
def test_a_snapshot_that_ranks_no_provider_it_can_start_is_refused(seat: Seat) -> None:
    seat.rooms = rooms("google")
    seat.use_next(CLAUDE_ACCOUNT, CODEX_ACCOUNT, picks=(CLAUDE_ACCOUNT["id"], CODEX_ACCOUNT["id"]))

    assert "ranks no provider" in seat.launch("start", "demo", "--brief", "brief.md").stdout
    assert nothing_recorded(seat)


@needs_tmux
@pytest.mark.parametrize(
    "arguments",
    [
        ("--harness", "claude", "--because", "a reason", "--form", "form", "--answer", "answer"),
        ("--harness", "codex", "--because", "a reason"),
    ],
    ids=["claude", "no-answer-file"],
)
def test_a_session_that_should_only_read_is_refused_where_nothing_would_hold_it_to_that(
    seat: Seat, arguments: tuple[str, ...]
) -> None:
    seat.stand_in("codex", AGENT)
    done = seat.launch("start", "demo", "--brief", str(seat.folder / "brief.md"), "--only-reads", *arguments)

    assert (done.returncode, "--only-reads" in done.stdout + done.stderr) == (REFUSED, True)
    assert not (seat.root / "demo.json").exists()

import json
import os
import runpy
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import psutil
import pytest
from test_seat_start import ACCOUNTS, SHELL_PART, Desk, furnished_desk, needs_zsh, shown, terminal

CATALOG: Final = Path(__file__).resolve().parents[1]
SEAT: Final = CATALOG / "seat" / "seat.py"
SESSIONS_OWN_EXIT: Final = 7
NOW: Final = datetime.now(UTC)
CHATS: Final = "home/.config/launchplane-next/agent"
LABELS: Final = ("DISCORD_BLUE_CHANNEL_CONFIG", "DISCORD_BLUE_SESSION_KIND", "CLAUDE_ENV_FILE")
HIS_WINDOW: Final = ("uv", "zsh", "login")
UV_FOR_ANY_SCRIPT: Final = f'#!/bin/sh\n[ -z "$UV_IS_BROKEN" ] || exit 2\nshift 3\nexec {sys.executable} "$@"\n'
A_FAKE_WINDOW: Final = """\
import os, types
if "PARENTS" in os.environ:
    import psutil
    parents = [types.SimpleNamespace(name=lambda name=name: name) for name in os.environ["PARENTS"].split()]
    psutil.Process.parents = lambda self: parents
"""
ANY_CLAUDE: Final = f"""\
#!{sys.executable}
import json, os, sys
from pathlib import Path

state, words = Path(os.environ["STATE"]), sys.argv[1:]
if words == ["agents", "--json"]:
    print((state / "open.json").read_text())
    sys.exit()
if words == ["plugin", "list", "--json"]:
    print((state / "plugins.json").read_text())
    sys.exit()
names = {(*LABELS, "CLAUDE_CONFIG_DIR", "AGENT_SEAT", "LAUNCHPLANE_CHAT_CONFIG")!r}
seen = {{"words": words, "folder": os.getcwd(), "environment": {{name: os.environ.get(name) for name in names}}}}
seen["key"] = os.environ.get("ANTHROPIC_API_KEY")
seen["piped"] = None if sys.stdin.isatty() else sys.stdin.read()
(state / "session.json").write_text(json.dumps(seen))
print("claude ran", flush=True)
sys.exit({SESSIONS_OWN_EXIT})
"""


def transcript(desk: Desk, name: str, *, began: float, last_used: float, **changed: str | int) -> None:
    about: dict[str, Any] = {
        "entrypoint": "cli",
        "mode": "bypassPermissions",
        "prompt": "Please look at this.",
        "title": name,
    } | changed
    common = {"entrypoint": about["entrypoint"], "type": "user", "permissionMode": about["mode"]}
    records = [
        {"type": "last-prompt"},
        common
        | {
            "promptSource": "typed",
            "message": {"content": about["prompt"]},
            "timestamp": (NOW - timedelta(hours=began)).isoformat(),
        },
        *([{"type": "attachment", "content": "x" * 1000}] * about.get("padding", 0)),
        {"type": "ai-title", "aiTitle": about["title"]},
        common | {"message": {"content": "Go on."}, "timestamp": (NOW - timedelta(hours=last_used)).isoformat()},
    ]
    folder = desk.folder / "projects" / "".join(letter if letter.isalnum() else "-" for letter in str(desk.checkout))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))


def write_seats(desk: Desk, text: str) -> None:
    (desk.folder / "home/.config/agent-catalog/seats.toml").write_text(text)


def one_seat(desk: Desk, tool: str = "claude", catalog: str = "old") -> str:
    return f'[example]\nfolder = "{desk.checkout}"\ntool = "{tool}"\ncatalog = "{catalog}"\n'


def are_open(desk: Desk, *names: str) -> None:
    (desk.state / "open.json").write_text(json.dumps([{"sessionId": name} for name in names]))


@pytest.fixture
def mac(tmp_path: Path) -> Desk:
    desk = furnished_desk(tmp_path)
    (desk.folder / "projects").mkdir()
    for provider, folder in ACCOUNTS.values():
        if provider == "anthropic":
            (desk.folder / folder / "projects").symlink_to(desk.folder / "projects")
    for name, text in {"uv": UV_FOR_ANY_SCRIPT, "claude": ANY_CLAUDE}.items():
        (desk.folder / "bin" / name).write_text(text)
    (desk.folder / "fakes").mkdir()
    (desk.folder / "fakes/sitecustomize.py").write_text(A_FAKE_WINDOW)
    (desk.folder / CHATS).mkdir(parents=True)
    for name in ("example-seat", "own-sessions"):
        (desk.folder / CHATS / f"{name}.chat.toml").write_text("")
    write_seats(desk, one_seat(desk))
    are_open(desk)
    return desk


def environment(mac: Desk, *parents: str) -> dict[str, str]:
    return mac.environment() | {"PYTHONPATH": str(mac.folder / "fakes"), "PARENTS": " ".join(parents)}


def seat(mac: Desk, *words: str, typed: str = "", parents: tuple[str, ...] = HIS_WINDOW, **changed: str) -> tuple[int, str]:
    done = subprocess.run(  # noqa: S603 the catalog's own script, with stand-ins for what it starts
        [sys.executable, str(SEAT), *words],
        cwd=mac.folder,
        env=environment(mac, *parents) | changed,
        input=typed,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "Traceback" not in done.stderr
    return done.returncode, done.stdout + done.stderr


def resumed(mac: Desk) -> str | None:
    file = mac.state / "session.json"
    words: list[str] = json.loads(file.read_text())["words"] if file.is_file() else []
    return words[words.index("--resume") + 1] if "--resume" in words else None


def test_a_seat_opens_in_its_folder_on_the_picked_account_with_its_last_conversation_and_its_own_chat(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)

    code, said = seat(mac, "example")

    session = mac.session()
    assert code == SESSIONS_OWN_EXIT
    flags = ["--channels", "plugin:dui@discord-blue", "--allow-dangerously-skip-permissions", "--autocompact", "1M"]
    assert session["words"] == [*flags, "--resume", "the-seats"]
    assert session["folder"] == str(mac.checkout)
    assert session["environment"] == {
        "CLAUDE_CONFIG_DIR": str(mac.login),
        "DISCORD_BLUE_CHANNEL_CONFIG": str(mac.folder / CHATS / "example-seat.chat.toml"),
        "DISCORD_BLUE_SESSION_KIND": "director",
        "CLAUDE_ENV_FILE": str(CATALOG / "seat/shell/claude-env.sh"),
        "AGENT_SEAT": str(mac.checkout),
        "LAUNCHPLANE_CHAT_CONFIG": None,
    }
    assert "Context Panel's Use next picked it" in said
    assert len(mac.receipts()) == 1


@pytest.mark.parametrize(
    ("words", "plugins", "program", "reads"),
    [
        ((), [{"id": "chat@launchplane", "enabled": True}], "chat@launchplane", "LAUNCHPLANE_CHAT_CONFIG"),
        (("--old-chat",), [{"id": "chat@launchplane", "enabled": True}], "dui@discord-blue", "DISCORD_BLUE_CHANNEL_CONFIG"),
        ((), [{"id": "chat@launchplane", "enabled": False}], "dui@discord-blue", "DISCORD_BLUE_CHANNEL_CONFIG"),
        ((), [], "dui@discord-blue", "DISCORD_BLUE_CHANNEL_CONFIG"),
    ],
    ids=["new", "way-back", "switched-off", "not-installed"],
)
def test_the_first_seat_on_the_new_chat_gets_exactly_one_program_and_only_that_ones_settings(
    mac: Desk, words: tuple[str, ...], plugins: list[dict[str, object]], program: str, reads: str
) -> None:
    write_seats(mac, one_seat(mac).replace("[example]", "[launchplane]"))
    (mac.folder / CHATS / "launchplane-seat.chat.toml").write_text("")
    (mac.state / "plugins.json").write_text(json.dumps(plugins))
    transcript(mac, "the-seats", began=90, last_used=1)

    code, said = seat(mac, "launchplane", *words, LAUNCHPLANE_CHAT_CONFIG="/left", DISCORD_BLUE_CHANNEL_CONFIG="/over")

    session = mac.session()
    assert (code, session["words"][:2]) == (SESSIONS_OWN_EXIT, ["--channels", f"plugin:{program}"])
    both = ("LAUNCHPLANE_CHAT_CONFIG", "DISCORD_BLUE_CHANNEL_CONFIG")
    assert {name: session["environment"][name] for name in both} == dict.fromkeys(both) | {
        reads: str(mac.folder / CHATS / "launchplane-seat.chat.toml")
    }
    assert session["environment"]["DISCORD_BLUE_SESSION_KIND"] == "director"
    assert ("seat launchplane --old-chat" in said) is (program == "chat@launchplane")


def test_an_account_he_names_is_used_for_that_start(mac: Desk) -> None:
    seat(mac, "example", "--new", "--account", "spare")

    assert mac.session()["environment"]["CLAUDE_CONFIG_DIR"].endswith("spare@example.invalid")
    assert mac.panel_calls() == []


@pytest.mark.parametrize(
    "stranger",
    [{"entrypoint": "sdk-cli"}, {"mode": "auto", "prompt": "You are a builder. " * 100}],
    ids=["started by a program", "begun with a brief"],
)
def test_a_helpers_newer_conversation_is_not_taken_for_the_seats(mac: Desk, stranger: dict[str, str]) -> None:
    transcript(mac, "the-seats", began=90, last_used=30)
    transcript(mac, "a-helpers", began=20, last_used=1, **stranger)

    seat(mac, "example")

    assert resumed(mac) == "the-seats"


def test_a_conversation_too_large_to_read_whole_is_still_told_from_a_helpers(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1, padding=2000)
    transcript(mac, "a-helpers", began=20, last_used=0, mode="auto", prompt="You are a builder. " * 100, padding=2000)

    seat(mac, "example")

    assert resumed(mac) == "the-seats"


@pytest.mark.parametrize(
    ("began", "last_used", "seat_last_used"),
    [(3, 2, 50), (80, 2, 20)],
    ids=["a short one is the newest", "two were used within a day"],
)
def test_he_chooses_when_more_than_one_could_be_the_last(mac: Desk, began: float, last_used: float, seat_last_used: float) -> None:
    transcript(mac, "another", began=began, last_used=last_used, title="A quick look")
    transcript(mac, "the-seats", began=90, last_used=seat_last_used, title="The long work")

    _, said = seat(mac, "example", typed="2\n")

    assert said.index("A quick look") < said.index("The long work")
    assert resumed(mac) == "the-seats"


@pytest.mark.parametrize("typed", ["", "\n", "0\n", "3\n", "x\n"])
def test_no_choice_opens_nothing(mac: Desk, typed: str) -> None:
    transcript(mac, "one", began=3, last_used=2)
    transcript(mac, "two", began=9, last_used=4)

    code, said = seat(mac, "example", typed=typed)

    assert code == 1
    assert "Not opened:" in said
    assert not (mac.state / "session.json").exists()


@pytest.mark.parametrize("has_to_choose", [False, True])
def test_a_conversation_that_is_open_is_not_opened_a_second_time(mac: Desk, *, has_to_choose: bool) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)
    if has_to_choose:
        transcript(mac, "another", began=5, last_used=3)
    are_open(mac, "the-seats")

    code, said = seat(mac, "example", typed="1\n")

    assert code == 1
    assert "example is open already" in said
    assert not (mac.state / "session.json").exists()


def test_a_claude_that_cannot_say_what_is_open_opens_nothing(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)
    (mac.state / "open.json").write_text("a new format")

    code, said = seat(mac, "example")

    assert code == 1
    assert "did not say which sessions are open" in said
    assert not (mac.state / "session.json").exists()


def first_message_of(mac: Desk) -> str:
    *_, first_message = mac.session()["words"]
    return first_message


def test_a_new_seat_is_told_which_seat_it_is_and_where_the_conversation_before_it_is_saved(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)

    _, said = seat(mac, "example", "--new", "--account", "spare")

    [saved] = (mac.folder / "projects").glob("*/the-seats.jsonl")
    first_message = first_message_of(mac)
    assert first_message.splitlines()[0].endswith("to take over from the session before it: the seat example.")
    assert f"{saved} is the saved conversation" in first_message
    assert resumed(mac) is None
    assert mac.session()["folder"] == str(mac.checkout)
    assert mac.session()["environment"]["CLAUDE_CONFIG_DIR"].endswith("spare@example.invalid")
    assert "Taking over from:" in said


def test_new_asks_which_conversation_to_take_over_when_more_than_one_could_be_the_last(mac: Desk) -> None:
    transcript(mac, "another", began=3, last_used=2)
    transcript(mac, "the-seats", began=90, last_used=5)

    seat(mac, "example", "--new", typed="2\n")

    assert "/the-seats.jsonl is the saved conversation" in first_message_of(mac)


def test_new_takes_nothing_over_from_a_seat_that_is_open(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)
    are_open(mac, "the-seats")

    code, said = seat(mac, "example", "--new")

    assert code == 1
    assert "example is open already" in said
    assert not (mac.state / "session.json").exists()


def test_new_looks_for_the_last_conversation_on_every_account_when_he_names_one_to_run_on(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)
    spare = next(mac.folder / folder for folder in (place for _, place in ACCOUNTS.values()) if "spare@" in folder)
    (spare / "projects").unlink()

    seat(mac, "example", "--new", "--account", "spare")

    assert "/the-seats.jsonl is the saved conversation" in first_message_of(mac)


def test_new_starts_empty_and_says_so_when_there_is_no_conversation_before_it(mac: Desk) -> None:
    _, said = seat(mac, "example", "--new")

    assert first_message_of(mac) == "1M"
    assert "starts empty" in said


@pytest.mark.parametrize("mode", ["bypassPermissions", "auto"])
def test_a_seat_that_took_over_opens_without_a_list_though_the_one_before_it_was_used_the_same_day(mac: Desk, mode: str) -> None:
    transcript(mac, "before", began=90, last_used=3)
    seat(mac, "example", "--new")
    told = first_message_of(mac) + " And more." * 100
    transcript(mac, "after", began=2, last_used=1, prompt=told, mode=mode)
    transcript(mac, "before", began=90, last_used=0)

    _, said = seat(mac, "example")

    assert resumed(mac) == "after"
    assert "Which conversation?" not in said


def test_he_chooses_when_he_used_the_folder_himself_after_a_seat_took_over(mac: Desk) -> None:
    transcript(mac, "before", began=90, last_used=6)
    seat(mac, "example", "--new")
    transcript(mac, "after", began=5, last_used=2, prompt=first_message_of(mac))
    transcript(mac, "his-own", began=3, last_used=1)

    _, said = seat(mac, "example", typed="2\n")

    assert resumed(mac) == "after"
    assert "Which conversation?" in said
    assert "before" not in said


def test_list_still_shows_the_conversation_a_seat_took_over_from(mac: Desk) -> None:
    transcript(mac, "before", began=90, last_used=6)
    seat(mac, "example", "--new")
    transcript(mac, "after", began=5, last_used=2, prompt=first_message_of(mac))

    seat(mac, "example", "--list", typed="2\n")

    assert resumed(mac) == "before"


def test_list_shows_a_conversation_the_finder_left_out(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=30)
    transcript(mac, "left-out", began=20, last_used=1, mode="auto", prompt="A long paste. " * 100)

    seat(mac, "example", "--list", typed="2\n")

    assert resumed(mac) == "left-out"


def test_helpers_never_push_the_seat_before_a_handover_off_the_list(mac: Desk) -> None:
    transcript(mac, "handed-over", began=90, last_used=40)
    for number in range(25):
        transcript(mac, f"helper-{number}", began=30, last_used=1, mode="auto", prompt="A long brief. " * 100)

    seat(mac, "example", "--list", typed="1\n")

    assert resumed(mac) == "handed-over"


def test_a_seat_an_agent_opens_does_not_pass_as_chriss(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)

    _, said = seat(mac, "example", parents=("uv", "zsh", "claude", "zsh", "login"), DISCORD_BLUE_SESSION_KIND="director")

    labels = mac.session()["environment"]
    assert (labels["DISCORD_BLUE_SESSION_KIND"], labels["DISCORD_BLUE_CHANNEL_CONFIG"]) == ("spawned", None)
    assert labels["AGENT_SEAT"] is None
    assert "chat is not connected" in said


def test_a_seat_on_this_catalog_starts_through_its_own_command(mac: Desk) -> None:
    write_seats(mac, one_seat(mac, catalog="new"))
    transcript(mac, "the-seats", began=90, last_used=1)
    (mac.folder / "bin/uv").write_text('#!/bin/sh\npwd > "$STATE/new"\nshift 3\necho "$*" >> "$STATE/new"\n')

    seat(mac, "example", "--account", "work")

    folder, words = (mac.state / "new").read_text().splitlines()
    assert folder == str(mac.checkout)
    assert words == f"{CATALOG / 'seat/start.py'} claude-catalog --account work --resume the-seats"


def test_a_new_seat_on_this_catalog_gets_the_same_first_message(mac: Desk) -> None:
    transcript(mac, "the-seats", began=90, last_used=1)
    seat(mac, "example", "--new")
    on_the_old_catalog = first_message_of(mac)
    write_seats(mac, one_seat(mac, catalog="new"))
    (mac.folder / "bin/uv").write_text('#!/bin/sh\nshift 4\nprintf "%s\\0" "$@" > "$STATE/new"\n')

    seat(mac, "example", "--new", "--account", "work")

    words = (mac.state / "new").read_text().split("\0")[:-1]
    assert words == ["claude-catalog", "--account", "work", "--first-message", on_the_old_catalog]


CODEX: Final = f"""\
#!{sys.executable}
import json, os, sys
from pathlib import Path

home, state = Path(os.environ["CODEX_HOME"]), Path(os.environ["STATE"])
if "app-server" not in sys.argv:
    (state / "session.json").write_text(json.dumps({{"words": sys.argv[1:], "home": str(home), "folder": os.getcwd()}}))
    sys.exit()
for line in sys.stdin:
    asked = json.loads(line)
    threads = json.loads((home / "threads.json").read_text()) if (home / "threads.json").is_file() else []
    if asked["method"] == "thread/list":
        assert asked["params"]["currentAccountOnly"] and asked["params"]["cwd"] == os.getcwd()
    if "id" in asked:
        print(json.dumps({{"id": asked["id"], "result": {{"data": threads}}}}), flush=True)
"""


def thread(name: str, *, hours_ago: float, **changed: str) -> dict[str, Any]:
    used = int((NOW - timedelta(hours=hours_ago)).timestamp())
    about: dict[str, Any] = {"id": name, "name": None, "preview": "Look.", "originator": "codex-tui", "parentThreadId": None}
    return about | {"createdAt": used - 300000, "updatedAt": used} | changed


@pytest.fixture
def codex_mac(mac: Desk) -> Desk:
    (mac.folder / "bin/codex").write_text(CODEX)
    write_seats(mac, one_seat(mac, tool="codex"))
    threads = [thread("the-seats", hours_ago=2), thread("a-programs", hours_ago=1, originator="codex_exec")]
    (mac.folder / "codex-logins/spare/threads.json").write_text(json.dumps(threads))
    return mac


def test_a_codex_conversation_resumes_on_the_account_it_began_on(codex_mac: Desk) -> None:
    seat(codex_mac, "example")

    assert codex_mac.session() == {
        "words": ["resume", "the-seats"],
        "home": str(codex_mac.folder / "codex-logins/spare"),
        "folder": str(codex_mac.checkout),
    }


def test_a_new_codex_seat_starts_empty_and_says_it_is_not_told_of_the_one_before(codex_mac: Desk) -> None:
    _, said = seat(codex_mac, "example", "--new", "--account", "spare")

    assert codex_mac.session()["words"] == []
    assert "Codex is not told of it" in said


def test_a_codex_conversation_another_codex_has_open_is_not_opened_a_second_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    is_open = runpy.run_path(str(CATALOG / "seat/conversations.py"))["is_open_in_codex"]

    transcript_file = SimpleNamespace(path=str(tmp_path / "rollout-2027-the-seats.jsonl"))
    running = SimpleNamespace(name=lambda: "codex", open_files=lambda: [transcript_file])
    monkeypatch.setattr(psutil, "process_iter", lambda: [running])

    assert is_open("the-seats")
    assert not is_open("another")


def test_seat_alone_lists_the_seats(mac: Desk) -> None:
    write_seats(mac, one_seat(mac) + one_seat(mac, catalog="new").replace("example", "second"))

    code, said = seat(mac)

    assert code == 0
    assert f"example  claude, old catalog, {mac.checkout}" in said
    assert f"second   claude, new catalog, {mac.checkout}" in said


@pytest.mark.parametrize(
    ("written", "instead", "said"),
    [
        ("catalog =", 'account = "work"\ncatalog =', "example.account"),
        ('"old"', '"older"', "example.catalog"),
        ("checkout", "gone", "example.folder"),
        ("[example]", '["../example"]', "not a seat's name"),
        ("[example]", "not toml", "could not be read as TOML"),
    ],
)
def test_a_seats_file_with_anything_else_in_it_opens_nothing_and_shows_the_right_form(
    mac: Desk, written: str, instead: str, said: str
) -> None:
    write_seats(mac, one_seat(mac).replace(written, instead))

    code, answer = seat(mac, "example")

    assert code == 1
    assert said in answer
    assert 'catalog = "new"' in answer
    assert not (mac.state / "session.json").exists()


@dataclass(frozen=True)
class InThatWindow(Desk):
    given: dict[str, str] = field(default_factory=dict[str, str])

    def environment(self) -> dict[str, str]:
        return self.given


def typed_in_his_window(mac: Desk, line: str, *parents: str, **changed: str) -> tuple[dict[str, Any], str]:
    (mac.state / "session.json").unlink(missing_ok=True)
    given = environment(mac, *(parents or HIS_WINDOW)) | changed
    with terminal(InThatWindow(mac.folder, given=given)) as screen:
        os.write(screen, f"alias claude='claude --flag'; source {SHELL_PART}; source {SHELL_PART}\n".encode())
        os.write(screen, f"{line}; echo exit''ed \"$? [$DISCORD_BLUE_SESSION_KIND] $PWD\" end''ed\n".encode())
        said = shown(screen, "ended")
    return mac.session(), said


def labels_of(session: dict[str, Any]) -> list[str | None]:
    return [session["environment"][name] for name in LABELS]


@needs_zsh
def test_claude_typed_in_his_window_is_labelled_for_that_session_alone_and_changes_nothing_else(mac: Desk) -> None:
    session, said = typed_in_his_window(mac, "claude --resume 'two words'")

    own = str(mac.folder / CHATS / "own-sessions.chat.toml")
    assert labels_of(session) == [own, "director", str(CATALOG / "seat/shell/claude-env.sh")]
    assert session["words"] == ["--flag", "--resume", "two words"]
    assert session["folder"] == str(mac.checkout)
    assert session["environment"]["CLAUDE_CONFIG_DIR"] == mac.environment()["CLAUDE_CONFIG_DIR"]
    assert f"exited {SESSIONS_OWN_EXIT} []" in said


@needs_zsh
@pytest.mark.parametrize(
    "line",
    ["claude -p hello", "claude --print hello", "claude mcp list", "claude --version", "claude update", "echo hello | claude"],
)
def test_claude_that_opens_no_session_in_the_window_gets_no_label(mac: Desk, line: str) -> None:
    session, said = typed_in_his_window(mac, line)

    assert labels_of(session) == [None, None, None]
    assert session["piped"] == ("hello\n" if "|" in line else None)
    assert f"exited {SESSIONS_OWN_EXIT}" in said


@needs_zsh
@pytest.mark.parametrize(
    ("parents", "changed"),
    [(("uv", "zsh", "tmux"), {}), (HIS_WINDOW, {"CLAUDECODE": "1"}), (("uv", "zsh", "claude", "zsh", "login"), {})],
)
def test_an_agents_claude_comes_out_plain(mac: Desk, parents: tuple[str, ...], changed: dict[str, str]) -> None:
    session, said = typed_in_his_window(mac, "claude", *parents, **changed)

    assert labels_of(session) == [None, None, None]
    assert "will not show" not in said


@needs_zsh
def test_claude_starts_plain_and_says_so_when_this_catalogs_part_cannot_run(mac: Desk) -> None:
    session, said = typed_in_his_window(mac, "claude", UV_IS_BROKEN="yes")

    assert labels_of(session) == [None, None, None]
    assert "will not show in Launchplane's chat" in said


@needs_zsh
def test_claude_is_plain_while_there_is_no_chat_file_for_his_own_sessions(mac: Desk) -> None:
    (mac.folder / CHATS / "own-sessions.chat.toml").unlink()

    session, said = typed_in_his_window(mac, "claude", UV_IS_BROKEN="yes")

    assert labels_of(session) == [None, None, None]
    assert "will not show" not in said


A_PANEL_THAT_TAKES_A_RECEIPT_ONLY_ONCE_THE_SESSION_RUNS: Final = """\
#!/bin/sh
echo "$1" >> "$STATE/panel-calls"
[ "$1" = --account-snapshot ] && exec cat "$STATE/snapshot.json"
until [ -s "$STATE/session.json" ]; do sleep 0.1; done
cat > "$STATE/receipt.partial" && mv "$STATE/receipt.partial" "$STATE/receipts"
"""
A_PANEL_THAT_HANGS: Final = '#!/bin/sh\necho "$1" >> "$STATE/panel-calls"\necho is being asked > /dev/tty\nexec sleep 30\n'
WITH_NO_ACCOUNT_SET: Final = "unset CLAUDE_CONFIG_DIR; "
AND_WHAT_HIS_SHELL_KEPT: Final = '; echo "kept [$CLAUDE_CONFIG_DIR] [$ANTHROPIC_API_KEY]"; (exit $code)'


def set_panel(mac: Desk, text: str) -> None:
    (mac.folder / "bin/context-panel").write_text(text)


def waited_for(file: Path) -> bool:
    deadline = time.monotonic() + 20
    while not file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return file.exists()


@needs_zsh
@pytest.mark.parametrize("has_chat", [True, False])
def test_claude_in_his_window_runs_on_use_nexts_account_for_that_session_alone_and_context_panel_hears_of_it(
    mac: Desk, *, has_chat: bool
) -> None:
    set_panel(mac, A_PANEL_THAT_TAKES_A_RECEIPT_ONLY_ONCE_THE_SESSION_RUNS)
    if not has_chat:
        (mac.folder / CHATS / "own-sessions.chat.toml").unlink()
    line = f"{WITH_NO_ACCOUNT_SET}claude --resume 'two words' ''; code=$?{AND_WHAT_HIS_SHELL_KEPT}"

    session, said = typed_in_his_window(mac, line, ANTHROPIC_API_KEY="his-own")

    assert session["environment"]["CLAUDE_CONFIG_DIR"] == str(mac.login)
    assert session["key"] is None
    assert session["words"] == ["--flag", "--resume", "two words", ""]
    assert session["piped"] is None
    assert labels_of(session)[1] == ("director" if has_chat else None)
    assert "Account: work. Context Panel's Use next picked it" in said
    assert "kept [] [his-own]" in said
    assert f"exited {SESSIONS_OWN_EXIT} []" in said
    assert waited_for(mac.state / "receipts")
    assert [receipt["accountID"] for receipt in mac.receipts()] == ["id-claude-work"]


@needs_zsh
@pytest.mark.parametrize("problem", ["hangs", "has no pick", "no account file"])
def test_claude_starts_soon_on_his_default_account_and_says_why_when_there_is_no_pick(mac: Desk, problem: str) -> None:
    why = {"hangs": "did not answer within 5 seconds", "has no pick": "not JSON", "no account file": "no account file"}[problem]
    if problem == "hangs":
        set_panel(mac, A_PANEL_THAT_HANGS)
    elif problem == "has no pick":
        (mac.state / "snapshot.json").write_text("nothing")
    else:
        mac.account_file.unlink()

    session, said = typed_in_his_window(mac, f"{WITH_NO_ACCOUNT_SET}claude")

    assert session["environment"]["CLAUDE_CONFIG_DIR"] is None
    assert labels_of(session)[1] == "director"
    [line] = [line for line in said.splitlines() if "This session starts on your default account" in line]
    assert why in line
    assert "--record-launch" not in mac.panel_calls()


@needs_zsh
@pytest.mark.parametrize(
    ("line", "parents"),
    [
        ("claude", HIS_WINDOW),
        (f"{WITH_NO_ACCOUNT_SET}claude", ("uv", "zsh", "tmux")),
        (f"{WITH_NO_ACCOUNT_SET}claude -p hello", HIS_WINDOW),
        (f"{WITH_NO_ACCOUNT_SET}claude mcp list", HIS_WINDOW),
        (f"{WITH_NO_ACCOUNT_SET}echo hello | claude", HIS_WINDOW),
    ],
    ids=["an account he set", "an agent", "print", "a subcommand", "a pipe"],
)
def test_claude_asks_context_panel_for_no_start_but_his_own_without_an_account(
    mac: Desk, line: str, parents: tuple[str, ...]
) -> None:
    session, said = typed_in_his_window(mac, line, *parents)

    his = mac.environment()["CLAUDE_CONFIG_DIR"] if line == "claude" else None
    assert session["environment"]["CLAUDE_CONFIG_DIR"] == his
    assert mac.panel_calls() == []
    assert "Account: " not in said
    assert "your default account" not in said


@needs_zsh
def test_claude_says_it_starts_on_his_default_account_when_this_catalogs_part_cannot_run(mac: Desk) -> None:
    session, said = typed_in_his_window(mac, f"{WITH_NO_ACCOUNT_SET}claude", UV_IS_BROKEN="yes")

    assert session["environment"]["CLAUDE_CONFIG_DIR"] is None
    assert "starts on your default account and will not show in Launchplane's chat" in said


@needs_zsh
def test_ctrl_c_while_the_account_is_picked_starts_nothing_and_gives_the_prompt_back(mac: Desk) -> None:
    set_panel(mac, A_PANEL_THAT_HANGS)
    with terminal(InThatWindow(mac.folder, given=environment(mac, *HIS_WINDOW))) as screen:
        os.write(screen, f"source {SHELL_PART}; {WITH_NO_ACCOUNT_SET}claude\n".encode())
        shown(screen, "is being asked")
        os.write(screen, b"\x03")
        os.write(screen, b"echo back''again\n")
        said = shown(screen, "backagain")

    assert mac.panel_calls() == ["--account-snapshot"]
    assert "backagain" in said
    assert "starts on your default account" not in said
    assert not (mac.state / "session.json").exists()


@needs_zsh
def test_claude_works_in_an_agents_shell_that_kept_the_functions_but_not_their_variables(mac: Desk) -> None:
    zsh = shutil.which("zsh") or "zsh"
    line = f"source {SHELL_PART}; unset -m '_agent_catalog_*'; claude one; echo $?"
    done = subprocess.run([zsh, "-f", "-c", line], env=environment(mac), capture_output=True, text=True, check=True)  # noqa: S603 zsh

    assert (done.stdout, done.stderr) == (f"claude ran\n{SESSIONS_OWN_EXIT}\n", "")


@needs_zsh
def test_the_word_seat_leaves_his_shell_where_it_was_and_loads_the_folders_own_environment(mac: Desk) -> None:
    (mac.checkout / "inner").mkdir(exist_ok=True)
    write_seats(mac, one_seat(mac).replace(str(mac.checkout), str(mac.checkout / "inner")))
    hook = "chpwd() { export CLAUDE_CONFIG_DIR=$PWD; touch $STATE/went-there; }"

    session, said = typed_in_his_window(mac, f"{hook}; seat example --new")

    assert session["folder"] == str(mac.checkout / "inner")
    assert (mac.state / "went-there").exists()
    assert f"exited {SESSIONS_OWN_EXIT} [] {mac.checkout}" in said


def test_a_command_inside_a_labelled_session_does_not_inherit_the_label() -> None:
    labelled = {"PATH": "/usr/bin:/bin", LABELS[0]: "/a/chat.toml", LABELS[1]: "director"}
    line = f". '{CATALOG / 'seat/shell/claude-env.sh'}'; env"
    inherited = subprocess.run(["/bin/sh", "-c", line], env=labelled, capture_output=True, text=True, check=True).stdout  # noqa: S603 this catalog's own file

    assert "DISCORD_BLUE" not in inherited
    assert "PATH=/usr/bin:/bin\n" in inherited

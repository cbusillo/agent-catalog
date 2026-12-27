import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

CATALOG: Final = Path(__file__).resolve().parents[1]
START: Final = CATALOG / "seat" / "start.py"
BOT: Final = "seat-app[bot]"
SKILLS: Final = {path.parent.name for path in (CATALOG / "skills").glob("*/SKILL.md")}
BLOCKERS: Final = {str(path) for path in (CATALOG / "skills").glob("*/scripts/refuse-*.py")}
OVERALL: Final = "The overall direction, told whole."
OWN: Final = "The project's own direction, told whole."
SESSIONS_OWN_EXIT: Final = 3
UV: Final = """\
#!/bin/sh
echo "$1" >> "$STATE/uv"
if [ "$1" = tool ]; then mkdir -p "$UV_TOOL_BIN_DIR" && cp "$STAND_INS/bots-gh" "$UV_TOOL_BIN_DIR/gh"; exit; fi
[ -z "$BLOCKER_PROBLEM" ] || { echo "$BLOCKER_PROBLEM" >&2; exit 2; }
"""
BOTS_GH: Final = f"""\
#!/bin/sh
case "$*" in
  *viewer*) if [ -f "$STATE/another-login" ]; then cat "$STATE/another-login"; else echo '{BOT}'; fi;;
  "api users/"*) echo 7;;
  "repo view "*) echo example/project;;
  *"name=direction "*) [ -f "$STATE/overall" ] || {{ echo "HTTP 404" >&2; exit 1; }}; cat "$STATE/overall";;
  *"name=project "*) cat "$STATE/own";;
esac
"""
CLAUDE: Final = f"""\
#!{sys.executable}
import json, os, signal, shutil, sys
from pathlib import Path

words, state = sys.argv[1:], Path(os.environ["STATE"])
given = {{word: words[at + 1] for at, word in enumerate(words[:-1]) if word.startswith("--")}}
settings = json.loads(Path(given["--settings"]).read_text())
if "-p" not in words:
    seen = {{
        "words": words, "settings": settings, "gh": shutil.which("gh"), "author": os.environ["GIT_AUTHOR_NAME"],
        "prompt": Path(given["--append-system-prompt-file"]).read_text(),
    }}
    (state / "session.json").write_text(json.dumps(seen))
    if "CTRL_C" in os.environ:
        os.kill(os.getppid(), signal.SIGINT)
    print("claude --resume 1234", flush=True)
    sys.exit({SESSIONS_OWN_EXIT})
skills = [
    {{"name": f"agent-catalog:{{path.parent.name}}", "source": "plugin", "path": str(path)}}
    for path in Path(given["--plugin-dir"]).glob("skills/*/SKILL.md")
]
BUILT_IN = {{"name": "simplify", "source": "built-in"}}
persons = [] if given.get("--setting-sources") == "project" else [{{"source": "userSettings", "settings": {{}}}}]
servers = [] if "--strict-mcp-config" in words else [{{"name": "claude.ai GitHub"}}]
answers = {{
    "get_context_usage": {{"memoryFiles": [], "skills": {{"skillFrontmatter": [BUILT_IN, *skills]}}}},
    "mcp_status": {{"mcpServers": servers}},
    "get_settings": {{"sources": [{{"source": "flagSettings", "settings": settings}}, *persons]}},
}}
exec(os.environ.get("CLAUDE_ALSO", ""))
for line in sys.stdin:
    asked = json.loads(line)
    response = {{"request_id": asked["request_id"], "response": answers[asked["request"]["subtype"]]}}
    print(json.dumps({{"type": "control_response", "response": response}}))
"""


A_FOREIGN_SKILL: Final = """
skills = answers["get_context_usage"]["skills"]["skillFrontmatter"]
skills.append({"name": "old:github", "source": "plugin", "path": "/old/SKILL.md"})
"""


@dataclass(frozen=True)
class Desk:
    folder: Path

    @property
    def checkout(self) -> Path:
        return self.folder / "checkout"

    @property
    def login(self) -> Path:
        return self.folder / "login"

    @property
    def state(self) -> Path:
        return self.folder / "state"

    def start(self, *options: str, inside: str = ".", **changed: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": f"{self.folder / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.folder / "home"),
            "CLAUDE_CONFIG_DIR": str(self.login),
            "STATE": str(self.state),
            "STAND_INS": str(self.folder / "bin"),
        }
        command = [sys.executable, str(START), *options]
        return subprocess.run(  # noqa: S603 the catalog's own script, with stand-ins for uv, gh and claude
            command, cwd=self.checkout / inside, env=environment | changed, capture_output=True, text=True, check=False, timeout=60
        )

    def first_start(self, **changed: str) -> subprocess.CompletedProcess[str]:
        return self.start("--app-env", str(self.folder / "app.env"), **changed)

    def session(self) -> dict[str, Any]:
        session: dict[str, Any] = json.loads((self.state / "session.json").read_text())
        return session

    def times_set_up(self) -> int:
        return (self.state / "uv").read_text().split().count("tool")

    def is_refused(self, done: subprocess.CompletedProcess[str]) -> bool:
        names_the_old_way = "Your own setup is unchanged. To work the old way, start claude as you did before." in done.stdout
        return done.returncode == 1 and names_the_old_way and not (self.state / "session.json").exists()


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    desk = Desk(tmp_path.resolve())
    for folder in ("bin", "home", "state", "login", "checkout/inner"):
        (desk.folder / folder).mkdir(parents=True)
    for name, text in {"uv": UV, "bots-gh": BOTS_GH, "claude": CLAUDE}.items():
        (desk.folder / "bin" / name).write_text(text)
        (desk.folder / "bin" / name).chmod(0o700)
    git = shutil.which("git") or "git"
    for arguments in (["init", "-q"], ["remote", "add", "origin", "https://github.com/example/project.git"]):
        subprocess.run([git, "-C", str(desk.checkout), *arguments], check=True)  # noqa: S603 git from the caller's PATH
    (desk.state / "overall").write_text(OVERALL)
    (desk.state / "own").write_text(OWN)
    limits = {"deny": ["Bash(ssh *)"], "defaultMode": "bypassPermissions"}
    persons = {
        "permissions": limits,
        "skipDangerousModePermissionPrompt": True,
        "enabledPlugins": {"old@old": True},
        "statusLine": {},
    }
    (desk.login / "settings.json").write_text(json.dumps(persons))
    return desk


def files_under(*folders: Path) -> dict[str, bytes]:
    return {str(file): file.read_bytes() for folder in folders for file in folder.rglob("*") if file.is_file()}


def test_a_session_acts_as_the_bot_with_both_directions_every_blocker_and_only_its_logins_limits(desk: Desk) -> None:
    done = desk.first_start()

    session = desk.session()
    settings = session["settings"]
    hooks = settings["hooks"]["PreToolUse"][0]["hooks"]
    assert session["gh"] == str(desk.folder / "home" / ".agent-seat" / "bot" / "bin" / "gh")
    assert (session["author"], settings["env"]["GIT_AUTHOR_NAME"]) == (BOT, BOT)
    assert OVERALL in session["prompt"]
    assert OWN in session["prompt"]
    assert {hook["command"].split('"')[1] for hook in hooks} == BLOCKERS
    assert settings["permissions"]["deny"] == ["Bash(ssh *)"]
    assert settings["skipDangerousModePermissionPrompt"] is True
    assert not {"enabledPlugins", "statusLine"} & set(settings)
    assert done.returncode == SESSIONS_OWN_EXIT


def test_a_session_cannot_use_the_persons_signed_in_browser_which_the_check_cannot_see(desk: Desk) -> None:
    desk.first_start()

    assert "--no-chrome" in desk.session()["words"]


def test_a_start_writes_nothing_into_the_checkout_or_the_login(desk: Desk) -> None:
    before = files_under(desk.checkout, desk.login)

    desk.first_start()

    assert files_under(desk.checkout, desk.login) == before


@pytest.mark.parametrize(
    ("also", "named"),
    [
        ("answers['mcp_status']['mcpServers'].append({'name': 'claude.ai GitHub'})", "the MCP server claude.ai GitHub"),
        ("answers['get_context_usage']['memoryFiles'].append({'path': '/old/CLAUDE.md'})", "the instructions /old/CLAUDE.md"),
        (A_FOREIGN_SKILL, "the skill old:github"),
        (
            "answers['get_settings']['sources'].append({'source': 'userSettings', 'settings': {}})",
            "your own settings (userSettings)",
        ),
    ],
)
def test_anything_of_the_persons_old_setup_stops_the_start_and_is_named(desk: Desk, also: str, named: str) -> None:
    done = desk.first_start(CLAUDE_ALSO=also)

    assert desk.is_refused(done)
    assert f"Claude Code would also load {named}." in done.stdout


def test_a_skill_claude_code_did_not_load_stops_the_start(desk: Desk) -> None:
    lost = "found = answers['get_context_usage']['skills']; found['skillFrontmatter'] = found['skillFrontmatter'][:1]"

    done = desk.first_start(CLAUDE_ALSO=lost)

    assert desk.is_refused(done)
    assert all(f"the skill {name}" in done.stdout for name in SKILLS)


def test_blockers_claude_code_silently_dropped_from_the_settings_stop_the_start(desk: Desk) -> None:
    done = desk.first_start(CLAUDE_ALSO="del settings['hooks']")

    assert desk.is_refused(done)
    assert "did not load the blockers" in done.stdout


def test_a_blocker_that_cannot_run_stops_the_start_because_it_would_block_nothing(desk: Desk) -> None:
    done = desk.first_start(BLOCKER_PROBLEM="no network for its parser")

    assert desk.is_refused(done)
    assert "the blocker refuse-" in done.stdout
    assert "no network for its parser" in done.stdout


def test_an_answer_the_check_cannot_read_leaves_the_session_unchecked_and_unstarted(desk: Desk) -> None:
    done = desk.first_start(CLAUDE_ALSO="del answers['get_context_usage']['memoryFiles']")

    assert desk.is_refused(done)
    assert "'memoryFiles'" in done.stdout


def test_the_repositorys_own_instructions_are_not_the_persons_when_started_in_a_folder_inside_it(desk: Desk) -> None:
    desk.first_start()
    own = f"answers['get_context_usage']['memoryFiles'].append({{'path': {str(desk.checkout / 'CLAUDE.md')!r}}})"

    done = desk.start(inside="inner", CLAUDE_ALSO=own)

    assert done.returncode == SESSIONS_OWN_EXIT, done.stdout


def test_a_gh_that_acts_as_anyone_but_the_bot_stops_the_start(desk: Desk) -> None:
    desk.first_start()
    (desk.state / "session.json").unlink()
    (desk.state / "another-login").write_text("pat-example")

    done = desk.start()

    assert desk.is_refused(done)
    assert f"gh acts as pat-example, not as {BOT}" in done.stdout


@pytest.mark.parametrize("overall", [None, ""])
def test_a_missing_overall_direction_stops_the_start_and_is_named(desk: Desk, overall: str | None) -> None:
    (desk.state / "overall").unlink()
    if overall is not None:
        (desk.state / "overall").write_text(overall)

    done = desk.first_start()

    assert desk.is_refused(done)
    assert "the DIRECTION.md of cbusillo/direction could not be read as the bot" in done.stdout


def test_a_repository_without_a_direction_starts_and_says_so(desk: Desk) -> None:
    (desk.state / "own").write_text("")

    done = desk.first_start()

    assert "example/project has no DIRECTION.md." in done.stdout
    assert "example/project has no DIRECTION.md." in desk.session()["prompt"]


def test_the_first_start_asks_only_for_the_apps_file_and_later_ones_for_nothing(desk: Desk) -> None:
    asked = desk.start()
    assert desk.is_refused(asked)
    assert "Run this once with --app-env FILE" in asked.stdout

    desk.first_start()
    later = desk.start()

    assert later.returncode == SESSIONS_OWN_EXIT
    assert desk.times_set_up() == 1


def test_a_catalog_changed_since_the_set_up_sets_the_bot_up_again_without_asking(desk: Desk) -> None:
    desk.first_start()
    before = desk.times_set_up()
    os.utime(desk.folder / "home" / ".agent-seat" / "bot" / "claude.json", (1, 1))

    later = desk.start()

    assert later.returncode == SESSIONS_OWN_EXIT
    assert desk.times_set_up() == before + 1


@pytest.mark.parametrize("resuming", [("--resume",), ("--resume", "1234"), ("--continue",)])
def test_a_resumed_session_gets_the_same_flags_and_todays_direction_not_the_recorded_one(
    desk: Desk, resuming: tuple[str, ...]
) -> None:
    desk.first_start()
    first = desk.session()
    (desk.state / "own").write_text("The project's newer direction.")

    desk.start(*resuming)

    again = desk.session()
    assert again["settings"] == first["settings"]
    assert [word for word in again["words"] if word.startswith("--")][: len(first["words"])] == [
        *(word for word in first["words"] if word.startswith("--")),
        resuming[0],
    ]
    assert tuple(again["words"][-len(resuming) :]) == resuming
    assert again["words"][again["words"].index("--system-prompt-snapshot") + 1] == "off"
    assert "The project's newer direction." in again["prompt"]


def test_the_last_line_names_the_checked_way_to_resume_after_claude_code_named_the_old_one(desk: Desk) -> None:
    done = desk.first_start()

    assert done.stdout.index("claude --resume 1234") < done.stdout.index(f"To resume on this catalog, run here: {START} --resume")


def test_ctrl_c_in_the_session_does_not_end_the_command_before_it_names_the_way_to_resume(desk: Desk) -> None:
    done = desk.first_start(CTRL_C="yes")

    assert done.returncode == SESSIONS_OWN_EXIT
    assert "To resume on this catalog" in done.stdout

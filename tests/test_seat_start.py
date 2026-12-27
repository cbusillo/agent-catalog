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


CODEX: Final = f"""\
#!{sys.executable}
import json, os, shutil, sys, tomllib
from pathlib import Path

words, state, home = sys.argv[1:], Path(os.environ["STATE"]), Path(os.environ["CODEX_HOME"])
written = home / "written.json"
config = json.loads(written.read_text()) if written.is_file() else {{}}
profile = home / f"{{words[words.index('--profile') + 1]}}.config.toml" if "--profile" in words else None
layered = tomllib.loads(profile.read_text()) if profile else {{}}
trusted = home / "trusted.json"
hooks = config.get("hooks.PreToolUse", [{{"hooks": []}}])[0]["hooks"]
if "prompt-input" in words:
    parts = [{{"text": layered.get("developer_instructions")}}, {{"text": "<skills_instructions>"}}]
    exec(os.environ.get("CODEX_PROMPT_ALSO", ""))
    print(json.dumps([{{"type": "additional_tools"}}, {{"type": "message", "role": "developer", "content": parts}}]))
    sys.exit()
if "app-server" not in words:
    if "--sandbox" in words:
        (state / "trust-windows").open("a").write(" ".join(words[-4:]) + "\\n")
        if "TRUSTS" in os.environ:
            trusted.write_text(json.dumps(hooks))
        sys.exit()
    seen = {{"words": words, "config": config, "home": str(home), "gh": shutil.which("gh"), "author": os.environ["GIT_AUTHOR_NAME"]}}
    seen |= layered | {{"readable_by": oct(profile.stat().st_mode)[-3:]}}
    (state / "session.json").write_text(json.dumps(seen))
    if "ANSWERED" in os.environ:
        profile.open("a").write(os.environ["ANSWERED"])
    print("codex resume 1234", flush=True)
    sys.exit({SESSIONS_OWN_EXIT})
approved = json.loads(trusted.read_text()) if trusted.is_file() else []
off = [skill["path"] for skill in config.get("skills.config", [])]
skills = [
    {{"name": path.parent.name, "path": str(path.resolve()), "enabled": str(path) not in off, "scope": "user"}}
    for folder in (home / "skills", Path.home() / ".agents" / "skills")
    for path in folder.glob("**/SKILL.md", recurse_symlinks=True)
]
BUILT_IN = {{"name": "imagegen", "path": str(home / "skills/.system/imagegen/SKILL.md"), "enabled": True, "scope": "system"}}
listed = [
    {{"key": str(at), "command": hook["command"], "source": "user", "isManaged": False, "enabled": True,
     "trustStatus": "trusted" if hook in approved else "untrusted"}}
    for at, hook in enumerate(hooks)
]
answers = {{
    "initialize": {{}},
    "config/batchWrite": {{}},
    "hooks/list": {{"data": [{{"hooks": listed}}]}},
    "skills/list": {{"data": [{{"skills": [BUILT_IN, *skills]}}]}},
    "mcpServerStatus/list": {{"data": [] if config.get("features.apps") is False else [{{"name": "codex_apps"}}]}},
    "thread/start": {{"instructionSources": []}},
}}
exec(os.environ.get("CODEX_ALSO", ""))
for line in sys.stdin:
    asked = json.loads(line)
    given = asked.get("params") or {{}}
    if asked["method"] == "config/batchWrite":
        for edit in given["edits"]:
            kept = config.get(edit["keyPath"]) if edit["mergeStrategy"] == "upsert" else None
            config[edit["keyPath"]] = kept | edit["value"] if isinstance(kept, dict) else edit["value"]
        written.write_text(json.dumps(config))
    if asked["method"] == "thread/start" and given["sandbox"] != "read-only":
        (state / "folder-trusted-unasked").touch()
    if "id" in asked:
        print(json.dumps({{"id": asked["id"], "result": answers[asked["method"]]}}), flush=True)
"""


A_FOREIGN_SKILL: Final = """
skills = answers["get_context_usage"]["skills"]["skillFrontmatter"]
skills.append({"name": "old:github", "source": "plugin", "path": "/old/SKILL.md"})
"""


CODEX_LOGINS_SETTINGS: Final = """\
model = "the-logins-model"
sandbox_mode = "workspace-write"
[mcp_servers.old]
command = "old"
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
    def codex_login(self) -> Path:
        return self.folder / "codex-login"

    @property
    def state(self) -> Path:
        return self.folder / "state"

    def start(self, *options: str, inside: str = ".", **changed: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": f"{self.folder / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.folder / "home"),
            "CLAUDE_CONFIG_DIR": str(self.login),
            "CODEX_HOME": str(self.codex_login),
            "STATE": str(self.state),
            "STAND_INS": str(self.folder / "bin"),
        }
        command = [sys.executable, str(START), *options]
        return subprocess.run(  # noqa: S603 the catalog's own script, with stand-ins for uv, gh and claude
            command, cwd=self.checkout / inside, env=environment | changed, capture_output=True, text=True, check=False, timeout=60
        )

    def first_start(self, **changed: str) -> subprocess.CompletedProcess[str]:
        return self.start("--app-env", str(self.folder / "app.env"), **changed)

    def first_codex_start(self, **changed: str) -> subprocess.CompletedProcess[str]:
        return self.start("--harness", "codex", "--app-env", str(self.folder / "app.env"), **{"TRUSTS": "yes"} | changed)

    def show_repository(self, name: str) -> None:
        gh = self.folder / "home" / ".agent-seat" / "bot" / "bin" / "gh"
        gh.write_text(gh.read_text().replace("example/project", name).replace("name=project ", f"name={name.split('/')[1]} "))

    def session(self) -> dict[str, Any]:
        session: dict[str, Any] = json.loads((self.state / "session.json").read_text())
        return session

    def times_set_up(self) -> int:
        return (self.state / "uv").read_text().split().count("tool")

    def times_asked_for_trust(self) -> int:
        asked = self.state / "trust-windows"
        return len(asked.read_text().splitlines()) if asked.is_file() else 0

    def is_refused(self, done: subprocess.CompletedProcess[str], harness: str = "claude") -> bool:
        names_the_old_way = f"Your own setup is unchanged. To work the old way, start {harness} as you did before." in done.stdout
        return done.returncode == 1 and names_the_old_way and not (self.state / "session.json").exists()


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    desk = Desk(tmp_path.resolve())
    for folder in ("bin", "home/.agents/skills/old", "state", "login", "codex-login", "checkout/inner"):
        (desk.folder / folder).mkdir(parents=True)
    for name, text in {"uv": UV, "bots-gh": BOTS_GH, "claude": CLAUDE, "codex": CODEX}.items():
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
        "statusLine": {"type": "command", "command": "a-line"},
        "theme": "dark",
    }
    (desk.login / "settings.json").write_text(json.dumps(persons))
    (desk.folder / "home/.agents/skills/old/SKILL.md").write_text("The person's own skill.")
    (desk.codex_login / "auth.json").write_text("{}")
    (desk.codex_login / "AGENTS.md").write_text("The person's own rules.")
    (desk.codex_login / "config.toml").write_text(CODEX_LOGINS_SETTINGS)
    return desk


def files_under(*folders: Path) -> dict[str, bytes]:
    return {str(file): file.read_bytes() for folder in folders for file in folder.rglob("*") if file.is_file()}


def test_a_session_acts_as_the_bot_with_both_directions_every_blocker_and_only_its_logins_limits_and_look(desk: Desk) -> None:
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
    assert (settings["statusLine"]["command"], settings["theme"]) == ("a-line", "dark")
    assert "enabledPlugins" not in settings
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

    assert done.stdout.index("claude --resume 1234") < done.stdout.index(
        f"To resume on this catalog, run here: {START} --harness claude --resume"
    )


def test_ctrl_c_in_the_session_does_not_end_the_command_before_it_names_the_way_to_resume(desk: Desk) -> None:
    done = desk.first_start(CTRL_C="yes")

    assert done.returncode == SESSIONS_OWN_EXIT
    assert "To resume on this catalog" in done.stdout


def test_a_codex_session_acts_as_the_bot_with_both_directions_every_blocker_and_only_its_logins_limits(desk: Desk) -> None:
    done = desk.first_codex_start()

    session = desk.session()
    config = session["config"]
    hooks = config["hooks.PreToolUse"][0]["hooks"]
    assert session["gh"] == str(desk.folder / "home" / ".agent-seat" / "bot" / "bin" / "gh")
    assert (session["author"], config["shell_environment_policy.set"]["GIT_AUTHOR_NAME"]) == (BOT, BOT)
    assert OVERALL in session["developer_instructions"]
    assert OWN in session["developer_instructions"]
    assert {hook["command"].split('"')[1] for hook in hooks} == BLOCKERS
    assert (config["model"], config["sandbox_mode"]) == ("the-logins-model", "workspace-write")
    assert done.returncode == SESSIONS_OWN_EXIT


def test_a_codex_start_writes_nothing_into_the_checkout_or_the_login_and_shares_the_login_by_a_link(desk: Desk) -> None:
    before = files_under(desk.checkout, desk.codex_login)

    desk.first_codex_start()

    assert files_under(desk.checkout, desk.codex_login) == before
    assert (Path(desk.session()["home"]) / "auth.json").readlink() == desk.codex_login / "auth.json"


def test_codex_opens_for_trust_alone_where_no_command_can_write_and_never_asks_again(desk: Desk) -> None:
    first = desk.first_codex_start()
    again = desk.start("--harness", "codex")

    assert (first.returncode, again.returncode) == (SESSIONS_OWN_EXIT, SESSIONS_OWN_EXIT)
    assert (desk.state / "trust-windows").read_text() == "--sandbox read-only --ask-for-approval never\n"


def test_blockers_the_person_did_not_trust_start_no_codex_session(desk: Desk) -> None:
    done = desk.start("--harness", "codex", "--app-env", str(desk.folder / "app.env"))

    assert desk.is_refused(done, "codex")
    assert all(f"{Path(blocker).name}" in done.stdout for blocker in BLOCKERS)
    assert desk.times_asked_for_trust() == 1


def test_a_trusted_blocker_turned_off_in_codex_starts_no_session(desk: Desk) -> None:
    done = desk.first_codex_start(CODEX_ALSO="for hook in listed[:1]: hook['enabled'] = False")

    assert desk.is_refused(done, "codex")
    assert "turned off" in done.stdout


@pytest.mark.parametrize(
    ("also", "named"),
    [
        ("answers['mcpServerStatus/list']['data'].append({'name': 'old'})", "the MCP server old"),
        ("answers['thread/start']['instructionSources'].append('/old/AGENTS.md')", "the instructions /old/AGENTS.md"),
        ("for skill in skills: skill['enabled'] = True", "the skill old"),
        ("listed.append({'key': 'old-hook', 'command': 'old', 'source': 'user', 'isManaged': False})", "the hook old-hook"),
    ],
)
def test_anything_of_the_persons_codex_setup_stops_the_start_and_is_named(desk: Desk, also: str, named: str) -> None:
    done = desk.first_codex_start(CODEX_ALSO=also)

    assert desk.is_refused(done, "codex")
    assert f"Codex would also load {named}." in done.stdout


@pytest.mark.parametrize(
    ("also", "named"),
    [
        ("answers['skills/list']['data'][0]['skills'] = [BUILT_IN]", "the skill worktree"),
        ("del listed[:1]", "the blocker refuse-"),
    ],
)
def test_anything_of_this_catalog_codex_did_not_load_stops_the_start(desk: Desk, also: str, named: str) -> None:
    done = desk.first_codex_start(CODEX_ALSO=also)

    assert desk.is_refused(done, "codex")
    assert "Codex did not load" in done.stdout
    assert named in done.stdout


def test_directions_missing_from_the_prompt_codex_would_send_stop_the_start_and_a_resume(desk: Desk) -> None:
    lost = "del parts[0]"
    first = desk.first_codex_start(CODEX_PROMPT_ALSO=lost)
    resume = desk.start("--harness", "codex", "--resume", TRUSTS="yes", CODEX_PROMPT_ALSO=lost)

    assert desk.is_refused(first, "codex")
    assert desk.is_refused(resume, "codex")
    assert "Codex did not load the directions" in first.stdout
    assert "Codex did not load the directions" in resume.stdout


def test_the_directions_are_in_a_file_only_the_person_can_read_and_on_no_command_line(desk: Desk) -> None:
    desk.first_codex_start()

    session = desk.session()
    assert OVERALL in session["developer_instructions"]
    assert session["readable_by"] == "600"
    assert not [word for word in session["words"] if OVERALL in word or OWN in word]


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_seat_in_a_folder_others_can_read_keeps_its_own_folders_private(desk: Desk, harness: str) -> None:
    root = desk.folder / "home" / ".agent-seat"
    root.mkdir(mode=0o755, exist_ok=True)
    root.chmod(0o755)

    if harness == "codex":
        desk.first_codex_start()
    else:
        desk.first_start()

    made = [folder for part in ("codex", "starts") for folder in (root / part, *(root / part).glob("*"))]
    kept = [folder for folder in made if folder.is_dir()]
    assert kept
    assert {folder.stat().st_mode & 0o777 for folder in kept} == {0o700}


def test_codex_sessions_in_different_repositories_keep_their_own_directions_in_the_shared_home(desk: Desk) -> None:
    desk.first_codex_start()
    first = desk.session()
    desk.show_repository("example/other")

    desk.start("--harness", "codex")

    other = desk.session()
    assert other["home"] == first["home"]
    assert other["words"] != first["words"]
    kept = Path(first["home"]) / f"{first['words'][first['words'].index('--profile') + 1]}.config.toml"
    assert "example/project" in kept.read_text()
    assert "example/other" not in kept.read_text()


def test_what_the_person_answered_in_a_codex_session_outlives_the_next_starts_new_directions(desk: Desk) -> None:
    desk.first_codex_start(ANSWERED='[projects."/checkout"]\ntrust_level = "trusted"\n')
    desk.start("--harness", "codex")
    desk.show_repository("example/other")
    desk.start("--harness", "codex", ANSWERED='[projects."/other"]\ntrust_level = "trusted"\n')

    desk.start("--harness", "codex")

    session = desk.session()
    assert session["config"]["projects"] == {"/checkout": {"trust_level": "trusted"}, "/other": {"trust_level": "trusted"}}
    assert "projects" not in session


@pytest.mark.parametrize(
    ("also", "said"),
    [("sys.exit('config.toml is broken')", "config.toml is broken"), ("del answers['hooks/list']['data']", "'data'")],
)
def test_a_codex_that_does_not_say_what_it_loads_starts_no_session(desk: Desk, also: str, said: str) -> None:
    done = desk.first_codex_start(CODEX_ALSO=also)

    assert desk.is_refused(done, "codex")
    assert said in done.stdout


def test_the_check_does_not_trust_the_folder_for_the_person(desk: Desk) -> None:
    desk.first_codex_start()

    assert not (desk.state / "folder-trusted-unasked").exists()


def test_a_codex_session_neither_joins_a_server_started_the_old_way_nor_installs_an_update_into_its_home(desk: Desk) -> None:
    desk.first_codex_start()

    session = desk.session()
    assert "--no-daemon" in session["words"]
    assert session["config"]["check_for_update_on_startup"] is False


def test_a_setting_the_login_no_longer_has_does_not_stay_in_the_codex_home(desk: Desk) -> None:
    desk.first_codex_start()
    (desk.codex_login / "config.toml").write_text("")

    desk.start("--harness", "codex")

    assert desk.session()["config"]["sandbox_mode"] is None


@pytest.mark.parametrize(
    ("resuming", "words"),
    [(("--resume",), ["resume"]), (("--resume", "1234"), ["resume", "1234"]), (("--continue",), ["resume", "--last"])],
)
def test_a_codex_resume_uses_the_same_home_with_todays_direction(desk: Desk, resuming: tuple[str, ...], words: list[str]) -> None:
    desk.first_codex_start()
    first = desk.session()
    (desk.state / "own").write_text("The project's newer direction.")

    done = desk.start("--harness", "codex", *resuming)

    again = desk.session()
    assert (again["home"], again["config"]) == (first["home"], first["config"])
    assert again["words"][-len(words) :] == words
    assert "The project's newer direction." in again["developer_instructions"]
    assert f"To resume on this catalog, run here: {START} --harness codex --resume" in done.stdout


def test_each_codex_login_keeps_a_home_of_its_own(desk: Desk) -> None:
    desk.first_codex_start()
    first = desk.session()["home"]
    other = desk.folder / "other-login"
    shutil.copytree(desk.codex_login, other)

    desk.start("--harness", "codex", CODEX_HOME=str(other), TRUSTS="yes")

    assert desk.session()["home"] != first

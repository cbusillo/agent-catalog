import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest
from tester.harness import CATALOG, person_git_config

AS_BOT: Final = str(CATALOG / "seat" / "as-bot")
BOT: Final = "a[bot]"
BOTS_LOGIN: Final = "fake-minted-bot-token"
STOPPED_BEFORE_THE_COMMAND: Final = 125
ONCE_AND_AGAIN: Final = 2
UV: Final = f"""\
#!/bin/sh
if [ "$1" = python ]; then echo {sys.executable}; exit; fi
echo "$1" >> "$HOME/set-ups"
mkdir -p "$UV_TOOL_BIN_DIR" && cp "$HOME/bots-gh" "$UV_TOOL_BIN_DIR/gh"
"""
BOTS_GH: Final = f"""\
#!/bin/sh
case "$*" in
  "api graphql "*) echo '{BOT}';;
  "api users/"*) echo 7;;
  "auth git-credential get") echo username=x; echo password={BOTS_LOGIN};;
  *) printf 'said by the bot\\n'; cat; echo "warned by the bot" >&2; exit 7;;
esac
"""
PERSONS_GH: Final = '#!/bin/sh\necho used >> "$HOME/persons-gh"\n'


@dataclass(frozen=True)
class Machine:
    home: Path

    @property
    def bot(self) -> Path:
        return self.home / ".agent-seat" / "bot"

    @property
    def settings(self) -> dict[str, str]:
        settings: dict[str, str] = json.loads((self.bot / "claude.json").read_text())["env"]
        return settings

    def run(self, *command: str, given: str = "", **caller: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 the program under test, with no PATH unless the test gives one
            [AS_BOT, *command],
            input=given,
            env={"HOME": str(self.home), **caller},
            cwd=self.home,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def times_set_up(self) -> int:
        return len((self.home / "set-ups").read_text().splitlines())


def program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o700)


@pytest.fixture
def unprepared(tmp_path: Path) -> Machine:
    home = tmp_path.resolve() / "home"
    program(home / ".local" / "bin" / "uv", UV)
    program(home / ".local" / "bin" / "gh", PERSONS_GH)
    program(home / "bots-gh", BOTS_GH)
    (home / ".gitconfig").write_text(person_git_config())
    return Machine(home)


@pytest.fixture
def machine(unprepared: Machine) -> Machine:
    options = [
        "--folder",
        str(unprepared.bot),
        "--app-env",
        str(unprepared.home / "app.env"),
        "--person-gh-config-dir",
        "/persons/gh",
    ]
    environment = {"HOME": str(unprepared.home), "PATH": f"{unprepared.home / '.local' / 'bin'}:/usr/bin:/bin"}
    subprocess.run([sys.executable, str(CATALOG / "seat" / "set-up.py"), *options], env=environment, check=True)  # noqa: S603 the catalog's own script
    return unprepared


def test_with_only_a_home_the_command_is_the_bots_and_keeps_its_input_output_and_exit_code(machine: Machine) -> None:
    done = machine.run("gh", "pr", "comment", "5", given="typed")

    assert (done.returncode, done.stdout, done.stderr) == (7, "said by the bot\ntyped", "warned by the bot\n")
    assert not (machine.home / "persons-gh").exists()


def test_with_only_a_home_git_records_and_signs_in_as_the_bot(machine: Machine) -> None:
    author = machine.run("git", "var", "GIT_AUTHOR_IDENT")
    login = machine.run("git", "credential", "fill", given="protocol=https\nhost=github.com\n\n")

    assert author.stdout.startswith(f"{BOT} <7+{BOT}@users.noreply.github.com>")
    assert f"password={BOTS_LOGIN}\n" in login.stdout


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGPIPE])
def test_a_signal_ends_the_command_itself_and_not_a_parent_that_leaves_it_running(machine: Machine, sent: signal.Signals) -> None:
    command = [AS_BOT, "sh", "-c", "echo $$; exec sleep 30"]
    with subprocess.Popen(command, env={"HOME": str(machine.home)}, stdout=subprocess.PIPE) as running:  # noqa: S603 the program under test
        assert running.stdout is not None
        assert int(running.stdout.readline()) == running.pid
        running.send_signal(sent)

        assert running.wait(timeout=10) == -sent


def test_the_command_gets_the_callers_environment_and_the_bots_settings_and_nothing_of_a_seat(machine: Machine) -> None:
    set_by_shells = {"PWD", "SHLVL", "_", "LC_CTYPE", "OLDPWD", "__CF_USER_TEXT_ENCODING"}
    printed = machine.run("/usr/bin/env", "-0", CALLERS="own").stdout
    given = dict(variable.split("=", 1) for variable in printed.split("\0") if variable)

    assert given.keys() - set_by_shells == {"HOME", "PATH", "CALLERS", *machine.settings}
    assert machine.settings.items() <= given.items()


def test_without_a_path_nothing_in_the_current_folder_stands_in_for_a_program(machine: Machine) -> None:
    program(machine.home / "a-planted-program", "#!/bin/sh\necho planted\n")

    done = machine.run("a-planted-program")

    assert (done.returncode, done.stdout, done.stderr) == (127, "", "as-bot: a-planted-program was not found.\n")


def test_a_command_the_caller_put_first_on_the_path_is_the_one_that_runs(machine: Machine) -> None:
    program(machine.home / "callers" / "uv", '#!/bin/sh\n[ "$1" != python ] || exec "$HOME/.local/bin/uv" "$@"\necho the callers\n')

    assert machine.run("uv", "sync", PATH=f"{machine.home / 'callers'}:/usr/bin:/bin").stdout == "the callers\n"


def test_without_a_bot_the_command_is_not_run_as_the_person_and_the_way_to_set_one_up_is_named(unprepared: Machine) -> None:
    done = unprepared.run("gh", "pr", "list")

    assert (done.returncode, done.stdout) == (STOPPED_BEFORE_THE_COMMAND, "")
    assert "Run claude-catalog or codex-catalog once with --app-env FILE" in done.stderr
    assert not (unprepared.home / "persons-gh").exists()


def test_settings_that_cannot_be_read_stop_the_command_in_words_a_person_can_act_on(machine: Machine) -> None:
    text = (machine.bot / "claude.json").read_text()
    (machine.bot / "claude.json").write_text(text[: len(text) - 5])

    done = machine.run("gh", "pr", "list")

    assert (done.returncode, done.stdout) == (STOPPED_BEFORE_THE_COMMAND, "")
    assert "Run claude-catalog once with --app-env FILE" in done.stderr
    assert "Traceback" not in done.stderr


def out_of_date(settings: Path) -> None:
    os.utime(settings, (1, 1))


def of_another_checkout(settings: Path) -> None:
    settings.write_text(settings.read_text().replace(str(CATALOG), "/another/checkout"))


@pytest.mark.parametrize("change", [out_of_date, of_another_checkout])
def test_a_bot_that_is_not_this_checkouts_current_one_is_set_up_again_without_a_word_in_the_commands_output(
    machine: Machine, change: Callable[[Path], None]
) -> None:
    before = machine.settings
    change(machine.bot / "claude.json")

    done = machine.run("gh", "pr", "list")

    assert (done.returncode, done.stdout, machine.times_set_up()) == (7, "said by the bot\n", ONCE_AND_AGAIN)
    assert machine.settings == before


def test_commands_started_together_set_the_bot_up_once_and_all_run(machine: Machine) -> None:
    out_of_date(machine.bot / "claude.json")
    command = [AS_BOT, "git", "var", "GIT_AUTHOR_IDENT"]
    started = [
        subprocess.Popen(command, env={"HOME": str(machine.home)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603 the program under test
        for _ in range(3)
    ]

    for running in started:
        running.communicate(timeout=30)

    assert [running.returncode for running in started] == [0, 0, 0]
    assert machine.times_set_up() == ONCE_AND_AGAIN

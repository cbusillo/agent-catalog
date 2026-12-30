import http.server
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from tester.harness import CATALOG, person_git_config, seat_set_up

BOTS_LOGIN: Final = "fake-minted-bot-token"
PERSONS_LOGIN: Final = "fake-person-gh-token"
REFUSED_LOGIN: Final = "not-a-login-agent-catalog-refuses-this"
ASKED_BY_GIT: Final = b"protocol=https\nhost=github.com\n\n"
STOPPED: Final = "agent-catalog's gh stopped this command before GitHub's gh started: "
SEAT: Final = CATALOG / "seat"
REAL_GH: Final = shutil.which("gh")
STAND_IN_GH: Final = """\
#!/bin/sh
printf '%s\\0' "$@" > "$STAND_IN/arguments"
printf '%s|%s|%s' "${GH_TOKEN-unset}" "${GITHUB_TOKEN-unset}" "${GH_CONFIG_DIR-unset}" > "$STAND_IN/login"
[ -t 0 ] && echo "at a terminal"
[ -t 0 ] || cat > "$STAND_IN/input"
echo "said by the real gh"
echo "warned by the real gh" >&2
[ -z "$THEN" ] || eval "$THEN"
exit 7
"""
BOTS_GH: Final = """\
#!/bin/sh
[ -z "$BOT_REFUSED" ] || { echo "there is no bot token" >&2; exit 1; }
[ "$AGENT_GITHUB_APP_ENV $GH_CONFIG_DIR" = "$APP_ENV_ASKED $LOGIN_ASKED" ] || { echo "asked with other settings" >&2; exit 1; }
case "$2" in graphql) echo 'a[bot]';; 'users/a[bot]') echo 7;; esac
"""


@pytest.fixture(scope="session")
def app_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()).decode()


@dataclass
class GitHub:
    address: str
    answers: list[tuple[int, bytes]] = field(default_factory=list[tuple[int, bytes]])
    asked: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])


@pytest.fixture
def github() -> Iterator[GitHub]:
    def answer(request: http.server.BaseHTTPRequestHandler) -> None:
        stand_in.asked.append(json.loads(request.rfile.read(int(request.headers["Content-Length"] or 0)) or b"{}"))
        status, body = stand_in.answers.pop(0) if stand_in.answers else granted(BOTS_LOGIN)
        request.send_response(status)
        request.send_header("Content-Type", "application/json")
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)

    def say_nothing(*_: object) -> None:
        pass

    handler = type("Handler", (http.server.BaseHTTPRequestHandler,), {"do_POST": answer, "log_message": say_nothing})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    stand_in = GitHub(f"http://127.0.0.1:{server.server_port}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield stand_in
    server.shutdown()
    server.server_close()


def granted(token: str) -> tuple[int, bytes]:
    return 201, json.dumps({"token": token, "expires_at": "2099-01-01T00:00:00Z"}).encode()


def program(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o700)
    return path


@dataclass(frozen=True)
class Seat:
    folder: Path
    environment: dict[str, str]

    @property
    def gh(self) -> Path:
        return self.folder / "bin" / "gh"

    @property
    def app_env(self) -> Path:
        return self.folder / "app.env"

    def run(self, *command: str, given: bytes = b"", cwd: Path | None = None, **changed: str) -> subprocess.CompletedProcess[bytes]:
        environment = self.environment | changed
        return subprocess.run(  # noqa: S603 the program under test, git and shells on the test's own folder
            command, input=given, env=environment, cwd=cwd or self.folder, capture_output=True, timeout=20, check=False
        )

    def reached(self, record: str) -> bytes | None:
        file = self.folder / "stand-in" / record
        return file.read_bytes() if file.exists() else None


@pytest.fixture
def seat(tmp_path: Path, github: GitHub, app_key: str) -> Seat:
    launcher = f"""\
#!{sys.executable}
import sys
sys.path.insert(0, {str(SEAT / "gh-as-bot" / "src")!r})
from gh_as_bot import login, main
login.GITHUB = {github.address!r}
main()
"""
    program(tmp_path / "bin" / "gh", launcher)
    program(tmp_path / "homebrew" / "gh", STAND_IN_GH)
    (tmp_path / "stand-in").mkdir()
    (tmp_path / "app.pem").write_text(app_key)
    (tmp_path / "app.env").write_text(
        f"GITHUB_APP_ID=1\nGITHUB_APP_INSTALLATION_ID=2\nGITHUB_APP_PRIVATE_KEY_PATH={tmp_path / 'app.pem'}\n"
    )
    home = tmp_path / "home"
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".gitconfig").write_text(person_git_config())
    stored = f"github.com:\n    oauth_token: {PERSONS_LOGIN}\n    user: pat-example\n"
    (home / ".config" / "gh" / "hosts.yml").write_text(stored)
    set_up = seat_set_up()
    set_up.install_shell_files(tmp_path / "shell")
    set_up.write_a_login_github_refuses(tmp_path / "gh")
    settings: dict[str, str] = set_up.filled_settings(
        {
            "app_env": str(tmp_path / "app.env"),
            "bot_login": "tester-app[bot]",
            "bot_email": "1+tester-app[bot]@users.noreply.github.com",
            "gh_config_dir": str(tmp_path / "gh"),
            "gh_folder": str(tmp_path / "bin"),
            "person_gh_config_dir": "",
            "shell_folder": str(tmp_path / "shell"),
        }
    )
    outside = {
        "PATH": f"{tmp_path / 'bin'}:{tmp_path / 'homebrew'}:{os.environ['PATH']}",
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "STAND_IN": str(tmp_path / "stand-in"),
        "THEN": "",
        "GH_NO_UPDATE_NOTIFIER": "1",
    }
    return Seat(tmp_path, outside | settings)


def with_the_installed_gh(seat: Seat) -> Seat:
    assert REAL_GH is not None
    stand_in = seat.folder / "homebrew" / "gh"
    stand_in.unlink()
    stand_in.symlink_to(REAL_GH)
    return seat


def with_a_person_signed_in(seat: Seat) -> Seat:
    if sys.platform != "darwin":
        return seat
    assert REAL_GH is not None
    keychain = Path(seat.environment["HOME"], "Library", "Keychains", "login.keychain-db")
    keychain.parent.mkdir(parents=True)
    add = ("add-generic-password", "-A", "-s", "gh:github.com", "-a", "", "-w", PERSONS_LOGIN, str(keychain))
    for command in (("create-keychain", "-p", "", str(keychain)), add):
        seat.run("/usr/bin/security", *command).check_returncode()
    (seat.folder / "empty").mkdir()
    found_by_default = seat.run(REAL_GH, "auth", "token", GH_CONFIG_DIR=str(seat.folder / "empty")).stdout
    assert found_by_default == f"{PERSONS_LOGIN}\n".encode()
    return seat


def test_the_real_gh_gets_the_same_arguments_and_input_and_the_caller_its_output_and_exit_code(seat: Seat) -> None:
    arguments = ["workflow", "run", "", "two\nlines", "a  'b' \"c\" $d", os.fsdecode(b"\xff")]

    done = seat.run("gh", *arguments, given=b"typed\x00in\xff")

    assert seat.reached("arguments") == b"".join(os.fsencode(argument) + b"\0" for argument in arguments)
    assert seat.reached("input") == b"typed\x00in\xff"
    assert (done.returncode, done.stdout, done.stderr) == (7, b"said by the real gh\n", b"warned by the real gh\n")


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGPIPE])
def test_a_signal_ends_the_real_gh_itself_and_not_a_parent_that_leaves_it_running(seat: Seat, sent: signal.Signals) -> None:
    environment = seat.environment | {"THEN": "echo $$; exec sleep 30"}
    with subprocess.Popen(  # noqa: S603 the program under test
        [str(seat.gh), "run", "watch"], env=environment, cwd=seat.folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE
    ) as gh:
        assert gh.stdout is not None
        gh.stdout.readline()
        assert int(gh.stdout.readline()) == gh.pid
        gh.send_signal(sent)

        assert gh.wait(timeout=10) == -sent


def test_a_terminal_is_still_a_terminal_to_the_real_gh(seat: Seat) -> None:
    ours, theirs = os.openpty()
    try:
        command = [str(seat.gh), "pr", "create"]
        done = subprocess.run(command, stdin=theirs, env=seat.environment, capture_output=True, timeout=20, check=False)  # noqa: S603 the program under test
    finally:
        os.close(ours)
        os.close(theirs)

    assert done.stdout.startswith(b"at a terminal\n")


def test_the_token_reaches_the_real_ghs_environment_and_no_argument_output_or_file(seat: Seat) -> None:
    done = seat.run("gh", "pr", "comment", "5", "--body-file", "-", given=b"A comment")

    login = seat.folder / "stand-in" / "login"
    assert login.read_text().startswith(f"{BOTS_LOGIN}|")
    login.unlink()
    left = b"".join(file.read_bytes() for file in seat.folder.rglob("*") if file.is_file())
    assert BOTS_LOGIN.encode() not in left + done.stdout + done.stderr


def without_variable(seat: Seat, _: GitHub) -> None:
    del seat.environment["AGENT_GITHUB_APP_ENV"]


def without_app_file(seat: Seat, _: GitHub) -> None:
    seat.app_env.unlink()


def without_installation(seat: Seat, _: GitHub) -> None:
    seat.app_env.write_text(seat.app_env.read_text().replace("GITHUB_APP_INSTALLATION_ID=2", ""))


def with_a_word_for_the_installation(seat: Seat, _: GitHub) -> None:
    seat.app_env.write_text(seat.app_env.read_text().replace("INSTALLATION_ID=2", "INSTALLATION_ID=two"))


def without_key(seat: Seat, _: GitHub) -> None:
    (seat.folder / "app.pem").unlink()


def with_a_broken_key(seat: Seat, _: GitHub) -> None:
    (seat.folder / "app.pem").write_text("SECRET-KEY-TEXT")


def with_github_out_of_reach(seat: Seat, github: GitHub) -> None:
    seat.gh.write_text(seat.gh.read_text().replace(github.address, "http://127.0.0.1:1"))


NO_TOKEN: Final = {
    "no variable names the App file": (without_variable, "AGENT_GITHUB_APP_ENV is not set"),
    "no App file": (without_app_file, "does not set GITHUB_APP_ID"),
    "no installation": (without_installation, "does not set GITHUB_APP_INSTALLATION_ID"),
    "a word for the installation": (with_a_word_for_the_installation, "installation or key could not be read (ValueError)"),
    "no key": (without_key, "installation or key could not be read (FileNotFoundError)"),
    "a broken key": (with_a_broken_key, "the request for one failed (InvalidKeyError)"),
    "GitHub out of reach": (with_github_out_of_reach, "the request for one failed (ConnectError)"),
}
NO_TOKEN_ANSWERS: Final = {
    "a refused key": ((401, b'{"message": "Bad credentials"}'), "GitHub answered 401"),
    "GitHub broken": ((502, b"<html>"), "GitHub answered 502"),
    "an empty token": (granted(""), "GitHub's answer held an empty one"),
    "a blank token": (granted(" \n"), "GitHub's answer held an empty one"),
    "an empty answer": ((201, b""), "the request for one failed ("),
    "a token in an answer cut short": ((201, b'{"token": "fake-minted-bot-token"}'), "the request for one failed ("),
}


@pytest.mark.parametrize("way", [*NO_TOKEN, *NO_TOKEN_ANSWERS])
def test_without_a_bot_token_the_command_stops_before_the_real_gh_starts_and_says_why(seat: Seat, github: GitHub, way: str) -> None:
    if way in NO_TOKEN:
        break_it, why = NO_TOKEN[way]
        break_it(seat, github)
    else:
        answer, why = NO_TOKEN_ANSWERS[way]
        github.answers.append(answer)

    done = seat.run("gh", "pr", "list")

    assert seat.reached("arguments") is None
    assert (done.returncode, done.stdout) == (1, b"")
    said = done.stderr.decode()
    assert said.startswith(f"{STOPPED}there is no bot token, because ")
    assert why in said
    assert "Traceback" not in said
    assert not {secret for secret in (BOTS_LOGIN, PERSONS_LOGIN, "SECRET-KEY-TEXT") if secret in said}


@pytest.mark.parametrize("inherited", ["GH_TOKEN", "GITHUB_TOKEN"])
@pytest.mark.parametrize(("arguments", "login"), [(["pr", "list"], BOTS_LOGIN), (["pr", "--help"], REFUSED_LOGIN)])
def test_a_login_left_in_the_environment_reaches_neither_the_real_gh_nor_what_it_starts(
    seat: Seat, inherited: str, arguments: list[str], login: str
) -> None:
    replace(seat, environment=seat.environment | {inherited: PERSONS_LOGIN}).run("gh", *arguments)

    assert seat.reached("login") == f"{login}||{seat.folder / 'gh'}".encode()


def test_without_the_real_gh_two_copies_of_the_program_stop_and_do_not_start_each_other(seat: Seat) -> None:
    copy = program(seat.folder / "second" / "gh", seat.gh.read_text())

    done = seat.run(str(seat.gh), "pr", "list", PATH=f"{seat.gh.parent}:{copy.parent}:{seat.gh.parent}")

    assert (done.returncode, done.stderr.decode()) == (
        1,
        f"{STOPPED}the real gh is not on PATH. Install GitHub's gh, or put its folder back on PATH.\n",
    )


@pytest.mark.parametrize("arguments", [[], ["--version"], ["help", "pr"], ["pr", "create", "--help"], ["pr", "create", "-h"]])
def test_help_asks_github_for_no_token_and_still_leaves_the_real_gh_no_persons_login(
    seat: Seat, github: GitHub, arguments: list[str]
) -> None:
    seat.run("gh", *arguments)

    assert github.asked == []
    assert seat.reached("login") == f"{REFUSED_LOGIN}||{seat.folder / 'gh'}".encode()


@pytest.mark.skipif(REAL_GH is None, reason="the real gh answers Git")
def test_git_gets_the_bots_login_for_all_the_app_can_reach(seat: Seat, github: GitHub) -> None:
    done = with_the_installed_gh(seat).run("git", "credential", "fill", given=ASKED_BY_GIT)

    assert f"password={BOTS_LOGIN}" in done.stdout.decode().splitlines()
    assert github.asked == [{}]


def test_git_asks_no_other_helper_and_no_person_after_the_program_has_no_token(seat: Seat) -> None:
    seat.app_env.unlink()
    asked = seat.folder / "asked"
    other = program(seat.folder / "other", f"#!/bin/sh\necho x >> {shlex.quote(str(asked))}\necho password={PERSONS_LOGIN}\n")
    settings = ["-c", f"credential.helper={other}", "-c", f"core.askPass={other}"]

    done = seat.run("git", *settings, "credential", "fill", given=ASKED_BY_GIT)

    assert done.returncode != 0
    assert "there is no bot token" in done.stderr.decode()
    assert not asked.exists()
    assert PERSONS_LOGIN.encode() not in done.stdout


@pytest.mark.skipif(REAL_GH is None, reason="the real gh is what a session finds without the program")
def test_with_the_program_gone_git_gets_no_login_and_gh_finds_only_the_one_github_refuses(seat: Seat) -> None:
    seat.gh.unlink()

    git = with_a_person_signed_in(with_the_installed_gh(seat)).run("git", "credential", "fill", given=ASKED_BY_GIT)
    gh = seat.run("gh", "auth", "token")

    assert git.returncode != 0
    assert PERSONS_LOGIN.encode() not in git.stdout
    assert gh.stdout == f"{REFUSED_LOGIN}\n".encode()


def test_git_telling_the_program_a_login_worked_or_failed_asks_github_for_nothing(seat: Seat, github: GitHub) -> None:
    for outcome in ("approve", "reject"):
        seat.run("git", "credential", outcome, given=ASKED_BY_GIT.replace(b"\n\n", b"\nusername=u\npassword=p\n\n"))

    assert github.asked == []


INDENTED_CODE: Final = '    printf "a\\n"\n'
BROKEN: Final = "Fixed it.\\n\\nNow it works."
IN_CODE: Final = 'Run `printf "a\\n"`.\n\n```sh\nprintf "b\\n"\n```\n\n    printf "c\\n"\n'


@pytest.mark.parametrize(
    "arguments",
    [
        ["pr", "create", "--title", "A title", "--body", BROKEN],
        ["pr", "create", "--title", BROKEN, "--body", "A body"],
        ["pr", "-R", "owner/there", "edit", "5", f"--body={BROKEN}"],
        ["issue", "comment", "5", "-b", BROKEN],
        ["issue", "comment", "5", f"-b{BROKEN}"],
        ["issue", "close", "5", "-c", BROKEN],
        ["pr", "review", "5", "--approve", "-b", BROKEN],
        ["pr", "review", "5", "-c", "-b", BROKEN],
        ["pr", "merge", "5", "--squash", "--subject", BROKEN],
        ["release", "create", "v1", "--notes", BROKEN],
        ["issue", "create", "-t", "A title", "-F", "body.md"],
        ["pr", "comment", "5", "--body-file", "-"],
        ["pr", "comment", "5", "--body-file", "/dev/stdin"],
        ["api", "repos/o/r/issues/5/comments", "-f", f"body={BROKEN}"],
        ["api", "repos/o/r/issues/5/comments", "-F", "body=@body.md"],
        ["api", "repos/o/r/issues/5/comments", "--field", "body=@-"],
        ["api", "repos/o/r/pulls/5/reviews", f"--raw-field=comments[][body]={BROKEN}"],
        ["api", "repos/o/r/pulls/5/reviews", "--input", "review.json"],
        ["api", "graphql", "-f", "query=mutation($body: String!) {}", "-f", f"body={BROKEN}"],
    ],
)
def test_text_that_would_show_a_line_break_as_characters_is_refused_before_anything_is_asked_or_sent(
    seat: Seat, github: GitHub, arguments: list[str]
) -> None:
    (seat.folder / "body.md").write_text(BROKEN)
    (seat.folder / "review.json").write_text(json.dumps({"event": "COMMENT", "comments": [{"path": "a", "body": BROKEN}]}))

    done = seat.run("gh", *arguments, given=BROKEN.encode())

    said = done.stderr.decode()
    assert (done.returncode, seat.reached("arguments"), github.asked) == (1, None, [])
    assert said.startswith(f"{STOPPED}the text in ")
    assert "real line breaks" in said
    assert "--body-file FILE" in said


@pytest.mark.parametrize(
    "arguments",
    [
        ["pr", "comment", "5", "--body", IN_CODE],
        ["pr", "comment", "5", "--body", "Two\nlines"],
        ["pr", "review", "5", "-c", f"--body={INDENTED_CODE}"],
        ["pr", "review", "5", "--comment", f"--body={INDENTED_CODE}"],
        ["issue", "create", "--title", "Keep `\\n` in titles", "--body", ""],
        ["api", "repos/o/r/issues/5/comments", "-f", f"body={IN_CODE}"],
        ["api", "graphql", "-f", 'query=mutation { addComment(input: {body: "One\\nTwo"}) { clientMutationId } }'],
        ["pr", "view", "5", "--json", "body", "-t", '{{.body}}{{"\\n"}}'],
        ["secret", "set", "NAME", "--body", BROKEN],
    ],
)
def test_the_characters_in_code_and_in_what_is_not_a_post_are_left_alone(seat: Seat, arguments: list[str]) -> None:
    seat.run("gh", *arguments)

    assert seat.reached("arguments") == b"".join(argument.encode() + b"\0" for argument in arguments)


def test_a_json_body_with_escaped_line_breaks_is_real_line_breaks_and_is_sent_as_given(seat: Seat) -> None:
    given = b'{"body": "One\\nTwo \xc3\xa9"}\r\n'

    seat.run("gh", "api", "repos/o/r/issues/5/comments", "--input", "-", given=given)

    assert seat.reached("input") == given


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash makes the process substitution")
def test_a_body_from_a_process_substitution_is_read_and_still_reaches_the_real_gh_whole(seat: Seat) -> None:
    body = "One\r\nTwo \u00e9\n\n"
    script = f"gh pr comment 5 --body-file <(printf %s {shlex.quote(body)})"

    seat.run("bash", "-c", script, THEN='cat "$5" > "$STAND_IN/body"')

    assert seat.reached("body") == body.encode()


def test_the_documented_switch_leaves_one_command_the_persons_login_and_the_next_is_the_bots_again(seat: Seat) -> None:
    switch = re.search(r"`(env -u [^`]+?)`", (CATALOG / "docs" / "bot-identity.md").read_text())
    assert switch is not None

    seat.run("sh", "-c", f'{switch[1]} gh pr comment 5 --body "Approved"')
    as_the_person = seat.reached("login")
    seat.run("gh", "pr", "comment", "5", "--body", "Thanks")

    assert as_the_person == b"unset|unset|"
    assert (seat.reached("login") or b"").startswith(f"{BOTS_LOGIN}|".encode())


@pytest.mark.parametrize("persons_folder", ["", "/a/persons/gh"])
def test_the_persons_gh_folder_alone_as_a_start_file_exports_it_does_not_choose_their_login(seat: Seat, persons_folder: str) -> None:
    seat.run("gh", "pr", "comment", "5", "--body", "Hi", GH_CONFIG_DIR=persons_folder, PERSON_GH_CONFIG_DIR=persons_folder)

    assert seat.reached("login") == f"{BOTS_LOGIN}||{persons_folder}".encode()


@pytest.mark.skipif(REAL_GH is None, reason="the real gh reads the login")
def test_the_real_gh_called_by_its_full_path_finds_the_login_github_refuses_before_the_persons(seat: Seat) -> None:
    assert REAL_GH is not None

    done = with_a_person_signed_in(seat).run(REAL_GH, "auth", "token")

    assert done.stdout == f"{REFUSED_LOGIN}\n".encode()


@pytest.mark.skipif(REAL_GH is None, reason="the real gh lists the logins")
def test_auth_status_lists_only_the_bots_login_so_the_refused_one_cannot_make_it_fail(seat: Seat) -> None:
    done = with_a_person_signed_in(with_the_installed_gh(seat)).run("gh", "auth", "status", HTTPS_PROXY="http://127.0.0.1:1")

    said = done.stdout + done.stderr
    assert said.count(b"Active account:") == 1
    assert b"(GH_TOKEN)" in said


@pytest.mark.skipif(REAL_GH is None, reason="the real gh does the writing")
def test_the_real_gh_cannot_write_to_the_folder_that_holds_the_login_github_refuses(seat: Seat) -> None:
    assert REAL_GH is not None
    before = {file.name: file.read_bytes() for file in (seat.folder / "gh").iterdir()}

    done = seat.run(REAL_GH, "config", "set", "--host", "github.com", "user", "pat-example")

    assert done.returncode != 0
    assert {file.name: file.read_bytes() for file in (seat.folder / "gh").iterdir()} == before


@pytest.mark.skipif(REAL_GH is None, reason="the real gh starts its extensions")
def test_an_extension_that_calls_gh_by_name_or_by_gh_path_gets_the_program(seat: Seat) -> None:
    program(
        seat.folder / "home" / ".local" / "share" / "gh" / "extensions" / "gh-probe" / "gh-probe",
        '#!/bin/sh\ncommand -v gh\necho "$GH_PATH"\n',
    )

    done = with_the_installed_gh(seat).run("gh", "probe")

    assert done.stdout.decode().splitlines() == [str(seat.gh), str(seat.gh)]


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh reads the start files")
@pytest.mark.parametrize(("option", "files_read"), [("-c", ".zshenv"), ("-lc", ".zshenv.zprofile")])
@pytest.mark.parametrize("persons_zsh_folder", ["", "dotfiles"])
def test_a_persons_zsh_start_files_are_read_and_leave_the_program_first_and_every_setting_as_it_was(
    seat: Seat, option: str, files_read: str, persons_zsh_folder: str
) -> None:
    home = seat.folder / "home"
    settings: dict[str, str] = json.loads((SEAT / "bot-identity.json").read_text())
    changes = "".join(f"export {name}=the-persons\n" for name in settings if name != "ZDOTDIR")
    changes += f'export PATH="{seat.folder / "homebrew"}:$PATH"\n'
    moved = f"export ZDOTDIR={home / persons_zsh_folder}\n" if persons_zsh_folder else ""
    (home / persons_zsh_folder).mkdir(exist_ok=True)
    (home / ".zshenv").write_text(f"{changes}{moved}export READ=.zshenv\n")
    (home / persons_zsh_folder / ".zprofile").write_text(f"{changes}export READ=$READ.zprofile\n")

    done = seat.run("zsh", option, 'printf "%s\\0" "$(command -v gh)" "$READ"; env -0')

    program_first, read, *environment = done.stdout.decode().split("\0")
    left = dict(variable.split("=", 1) for variable in environment if variable)
    assert (program_first, read) == (str(seat.gh), files_read)
    assert {name: left.get(name) for name in settings} == {name: seat.environment[name] for name in settings}


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh reads the start files")
def test_a_folder_the_persons_zshenv_exports_does_not_replace_the_one_the_seat_was_given(seat: Seat) -> None:
    (seat.folder / "home" / ".zshenv").write_text("export AGENT_KEEP_ROOT=/example/left\n")

    done = seat.run("env", "AGENT_KEEP_ROOT=/example/keep", "zsh", "-c", 'printf %s "$AGENT_KEEP_ROOT"')

    assert done.stdout.decode() == "/example/keep"


def test_input_that_cannot_be_kept_for_the_real_gh_stops_the_command_rather_than_sending_an_empty_text(
    seat: Seat, github: GitHub
) -> None:
    done = seat.run("sh", "-c", "ulimit -f 0; exec gh issue edit 5 --body-file -", given=b"The whole new text")

    assert (done.returncode, seat.reached("arguments"), github.asked) == (1, None, [])
    assert done.stderr.decode().startswith(f"{STOPPED}its input could not be read and kept for the real gh (")


def run_set_up(folder: Path, scratch: Path, **changed: str) -> subprocess.CompletedProcess[str]:
    program(scratch / "stubs" / "installed-gh", BOTS_GH)
    program(
        scratch / "stubs" / "uv", '#!/bin/sh\nmkdir -p "$UV_TOOL_BIN_DIR"\ncp "$(dirname "$0")/installed-gh" "$UV_TOOL_BIN_DIR/gh"\n'
    )
    options = ["--folder", str(folder), "--app-env", str(scratch / "app.env")]
    command = [sys.executable, str(SEAT / "set-up.py"), *options]
    asked = {"APP_ENV_ASKED": str((scratch / "app.env").resolve()), "LOGIN_ASKED": str(folder.resolve() / "gh")}
    environment = os.environ | {"PATH": f"{scratch / 'stubs'}:{os.environ['PATH']}"} | asked | changed
    return subprocess.run(command, env=environment, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own script


def files_in(folder: Path) -> dict[str, tuple[int, bytes]]:
    return {str(file): (stat.S_IMODE(file.stat().st_mode), file.read_bytes()) for file in folder.rglob("*") if file.is_file()}


@pytest.mark.parametrize("theirs", ["gh/hosts.yml", "gh/config.yml", "bin/gh", "shell/.zshenv", "claude.json"])
def test_a_folder_with_files_set_up_did_not_write_is_refused_and_left_as_it_was(tmp_path: Path, theirs: str) -> None:
    folder = tmp_path / ".config"
    program(folder / theirs, "the person's own")
    before = files_in(folder)

    done = run_set_up(folder, tmp_path)

    assert done.returncode == 1
    assert "Name a new or empty folder" in done.stderr
    assert files_in(folder) == before
    assert stat.S_IMODE((folder / theirs).parent.stat().st_mode) & stat.S_IWUSR


def test_a_bot_github_does_not_name_leaves_no_settings_for_a_session_to_start_on(tmp_path: Path) -> None:
    done = run_set_up(tmp_path / "bot", tmp_path, BOT_REFUSED="yes")

    assert done.returncode == 1
    assert "there is no bot token" in done.stderr
    assert not (tmp_path / "bot" / "claude.json").exists()


def test_setting_up_twice_leaves_the_same_read_only_login_and_settings_both_harnesses_can_read(tmp_path: Path) -> None:
    folder = tmp_path / "bot"

    def everything() -> dict[str, tuple[int, bytes]]:
        run_set_up(folder, tmp_path).check_returncode()
        return files_in(folder)

    first, second = everything(), everything()
    claude = json.loads((folder / "claude.json").read_text())["env"]
    codex = tomllib.loads((folder / "codex.config.toml").read_text())["shell_environment_policy"]["set"]

    assert first == second
    assert claude == codex
    assert (claude["GIT_AUTHOR_NAME"], claude["GIT_AUTHOR_EMAIL"]) == ("a[bot]", "7+a[bot]@users.noreply.github.com")
    assert (Path(claude["ZDOTDIR"]), Path(claude["CLAUDE_ENV_FILE"]).parent) == (folder / "shell", folder / "shell")
    assert "${" not in json.dumps({name: value for name, value in claude.items() if name != "GIT_SSH_COMMAND"})
    assert first[str(folder / "gh" / "hosts.yml")][0] == stat.S_IRUSR
    assert stat.S_IMODE((folder / "gh").stat().st_mode) == stat.S_IRUSR | stat.S_IXUSR

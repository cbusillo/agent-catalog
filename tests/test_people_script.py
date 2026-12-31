import http.server
import json
import re
import threading
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import launchplane as launchplane_login
import pytest
import who

SKILL: Final = Path(__file__).resolve().parents[1] / "skills/people/SKILL.md"
KEY: Final = "made-up-key-of-the-example-seat"
SAM: Final = {"name": "Sam Reed", "call_them": "Sammy", "role": "Buyer", "company": "Example Motors", "github": "sam-example"}
MATCHED: Final[dict[str, Any]] = {"status": "matched", "near_match": False, "person": SAM | {"client_of": ["Example Shop"]}}
AMBIGUOUS: Final = {"status": "ambiguous", "near_match": False, "names": ["Sam Reed", "Sam Stone"]}


@dataclass
class Launchplane:
    address: str = ""
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict[str, str])
    may_answer: threading.Event = field(default_factory=threading.Event)
    asked: list[tuple[str, str | None, Any]] = field(default_factory=list[tuple[str, str | None, Any]])

    def says(self, answer: object) -> None:
        self.body = json.dumps(answer).encode()


@pytest.fixture
def launchplane() -> Iterator[Launchplane]:
    stand_in = Launchplane()
    stand_in.may_answer.set()

    def answer(request: http.server.BaseHTTPRequestHandler) -> None:
        body = json.loads(request.rfile.read(int(request.headers["Content-Length"])))
        stand_in.asked.append((request.path, request.headers["Authorization"], body))
        stand_in.may_answer.wait(timeout=3)
        with suppress(ConnectionError):
            request.send_response(stand_in.status)
            for name, value in stand_in.headers.items():
                request.send_header(name, value)
            request.send_header("Content-Length", str(len(stand_in.body)))
            request.end_headers()
            request.wfile.write(stand_in.body)

    def say_nothing(*_: object) -> None:
        pass

    handler = type("Handler", (http.server.BaseHTTPRequestHandler,), {"do_POST": answer, "log_message": say_nothing})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    stand_in.address = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield stand_in
    stand_in.may_answer.set()
    server.shutdown()
    server.server_close()


def give(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    file.chmod(0o600)


@dataclass(frozen=True)
class Desk:
    home: Path
    said: pytest.CaptureFixture[str]

    @property
    def logins(self) -> Path:
        return self.home / ".config/agent-catalog/launchplane"

    @property
    def key(self) -> Path:
        return self.logins / "Code/example-shop.key"

    def ask(self, name: str = "Sam") -> tuple[int, str]:
        code = who.main([name])
        shown = self.said.readouterr()
        assert shown.err == ""
        assert KEY not in shown.out
        return code, shown.out


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launchplane: Launchplane, capsys: pytest.CaptureFixture[str]) -> Desk:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_SEAT", str(tmp_path / "Code/example-shop"))
    made = Desk(tmp_path, capsys)
    give(made.key, f"{KEY}\n")
    give(made.logins / "address", f"{launchplane.address}/\n")
    return made


def test_one_person_is_shown_with_every_fact_and_asked_for_with_the_seats_key(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.says(MATCHED)

    code, said = desk.ask("Sammy")

    assert code == who.ONE_PERSON
    assert said.startswith("ONE PERSON")
    assert all(fact in said for fact in (*SAM.values(), "Example Shop"))
    assert launchplane.asked == [("/people", f"Bearer {KEY}", {"who": "Sammy"})]


def test_a_fact_launchplane_lacks_is_said_to_be_missing_so_nobody_fills_it_in(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.says(MATCHED | {"person": MATCHED["person"] | {"github": ""}})

    assert "GitHub name: not in Launchplane\n" in desk.ask()[1]


def test_a_near_match_is_not_taken_for_a_sure_one(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.says(MATCHED | {"near_match": True})

    code, said = desk.ask("Sma")

    assert code == who.NEAR_MATCH
    assert said.startswith("NEAR MATCH, not confirmed")
    assert "Sam Reed" in said


def test_several_people_are_all_named_and_none_is_picked(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.says(AMBIGUOUS)

    code, said = desk.ask()

    assert code == who.SEVERAL
    assert said.startswith("SEVERAL")
    assert said.endswith("\n  Sam Reed\n  Sam Stone\n")


def test_nobody_is_an_answer_of_its_own(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.says({"status": "not_found"})

    code, said = desk.ask()

    assert code == who.NOBODY
    assert said.startswith("NOBODY")


def test_a_name_with_line_breaks_cannot_add_a_line_to_the_answer(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.says(AMBIGUOUS | {"names": ["Sam\nONE PERSON fits", "Sam Stone"]})

    assert "\n  Sam ONE PERSON fits\n" in desk.ask()[1]


def says_nothing_about_the_person(answer: tuple[int, str]) -> bool:
    code, said = answer
    return code == who.NO_ANSWER and said.startswith("NO ANSWER") and "says nothing about the person" in said


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "does not accept this seat's key"),
        (403, "may not look people up"),
        (404, "HTTP 404"),
        (429, "Ask again in a minute"),
        (503, "being updated"),
        (599, "599"),
    ],
)
def test_a_refusal_is_not_taken_for_nobody_and_shows_no_key(desk: Desk, launchplane: Launchplane, status: int, reason: str) -> None:
    launchplane.status = status
    launchplane.says({"status": "not_found", "error": f"refused {KEY}"})

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert reason in answer[1]


@pytest.mark.parametrize("body", [b"<html>", b"{}", b'{"status": "matched"}', b'{"status": "new"}'])
def test_an_answer_the_script_does_not_know_is_not_taken_for_nobody(desk: Desk, launchplane: Launchplane, body: bytes) -> None:
    launchplane.body = body

    assert says_nothing_about_the_person(desk.ask())


def test_a_slow_answer_ends_the_wait(desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launchplane_login, "ANSWER_SECONDS", 0.2)
    launchplane.says({"status": "not_found"})
    launchplane.may_answer.clear()

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert "did not answer within" in answer[1]


@pytest.mark.parametrize(
    "address", ["http://127.0.0.1:1", "launchplane.example", "https://[", "", "https://a b", "https://launchplane.example:port"]
)
def test_an_address_that_leads_nowhere_is_not_shown(desk: Desk, address: str) -> None:
    give(desk.logins / "address", address)

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert not address or address not in answer[1]


def test_a_redirect_does_not_take_the_key_to_another_address(desk: Desk, launchplane: Launchplane) -> None:
    launchplane.status, launchplane.headers = 307, {"Location": f"{launchplane.address}/elsewhere"}

    assert says_nothing_about_the_person(desk.ask())
    assert len(launchplane.asked) == 1


def test_a_proxy_in_the_environment_does_not_get_the_key(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    launchplane.says({"status": "not_found"})

    assert desk.ask()[0] == who.NOBODY


def test_a_seat_without_a_key_is_told_so_and_never_uses_another_seats(desk: Desk, launchplane: Launchplane) -> None:
    desk.key.rename(desk.logins / "Code/other-shop.key")

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert "this seat has no Launchplane login yet" in answer[1]
    assert "~/.config/agent-catalog/launchplane/Code/example-shop.key" in answer[1]
    assert launchplane.asked == []


def test_a_session_of_no_seat_does_not_take_the_current_folders_key(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = desk.home / "Code/example-shop"
    checkout.mkdir(parents=True)
    monkeypatch.chdir(checkout)
    monkeypatch.delenv("AGENT_SEAT")

    assert says_nothing_about_the_person(desk.ask())
    assert launchplane.asked == []


def test_a_machine_without_the_address_says_where_it_goes(desk: Desk) -> None:
    (desk.logins / "address").unlink()

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert "~/.config/agent-catalog/launchplane/address" in answer[1]


def test_a_key_others_may_read_is_not_used(desk: Desk, launchplane: Launchplane) -> None:
    desk.key.chmod(0o640)

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert "chmod 600" in answer[1]
    assert launchplane.asked == []


@pytest.mark.parametrize("text", ["", f"{KEY}\n{KEY}", f"token {KEY}", f"{KEY}\N{BULLET}"])
def test_a_key_file_that_holds_more_or_less_than_a_key_is_not_shown_in_the_error(
    desk: Desk, launchplane: Launchplane, text: str
) -> None:
    give(desk.key, text)

    assert says_nothing_about_the_person(desk.ask())
    assert launchplane.asked == []


@pytest.mark.usefixtures("desk")
@pytest.mark.parametrize("arguments", [[], [" "], ["Sam", "Reed"]])
def test_two_names_or_none_are_refused_before_anyone_is_looked_up(launchplane: Launchplane, arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        who.main(arguments)

    assert launchplane.asked == []


def test_the_skill_gives_each_answer_the_exit_code_the_script_ends_with() -> None:
    rows = re.findall(r"^\| `([A-Z ]+)` \| (\d) \|", SKILL.read_text(), re.MULTILINE)

    assert {name: int(code) for name, code in rows} == {
        "ONE PERSON": who.ONE_PERSON,
        "NEAR MATCH": who.NEAR_MATCH,
        "SEVERAL": who.SEVERAL,
        "NOBODY": who.NOBODY,
        "NO ANSWER": who.NO_ANSWER,
    }


def test_two_seats_whose_paths_look_alike_do_not_share_a_key(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_SEAT", str(desk.home / "Code/example/shop"))

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert "launchplane/Code/example/shop.key" in answer[1]
    assert launchplane.asked == []


def test_a_seat_outside_the_home_folder_does_not_take_the_key_of_one_inside_it(
    desk: Desk, launchplane: Launchplane, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_SEAT", "/Code/example-shop")

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert "not in the home folder" in answer[1]
    assert launchplane.asked == []


@pytest.mark.parametrize("host", ["launchplane.example", "192.0.2.1", "localhost.example", "127.0.0.1.example", "0.0.0.0"])  # noqa: S104 an address to refuse
def test_the_key_never_goes_to_another_machine_in_plain_text(desk: Desk, host: str) -> None:
    # noinspection HttpUrlsUsage
    give(desk.logins / "address", f"http://{host}")

    answer = desk.ask()

    assert says_nothing_about_the_person(answer)
    assert "starts with https://" in answer[1]
    assert host not in answer[1]


@pytest.mark.parametrize("address", ["https://launchplane.example", "http://localhost:1", "http://127.0.0.2:1", "http://[::1]:1"])
def test_https_and_this_machine_itself_are_accepted(desk: Desk, address: str) -> None:
    give(desk.logins / "address", address)

    assert launchplane_login.launchplane_address() == address

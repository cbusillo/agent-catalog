import shutil
import subprocess
from pathlib import Path
from typing import Final

import httpx2
import picture
import pytest

PNG: Final = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
def launchplane(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, httpx2.Response]:
    gives: dict[str, httpx2.Response] = {}

    def response_to(_method: str, path: str, **_: object) -> httpx2.Response:
        return gives[path]

    monkeypatch.setattr(picture, "response_to", response_to)
    monkeypatch.setattr(picture.tempfile, "tempdir", str(tmp_path))
    return gives


def sent(content: bytes, kind: str, **headers: str) -> httpx2.Response:
    return httpx2.Response(200, content=content, headers={"Content-Type": kind} | headers)


@pytest.mark.parametrize("name", ["chat-812", "person-5-12"])
def test_a_picture_is_saved_where_only_this_user_reads_it_and_its_path_is_all_that_is_said(
    launchplane: dict[str, httpx2.Response], capsys: pytest.CaptureFixture[str], name: str
) -> None:
    launchplane[f"/seat-files/{name}"] = sent(PNG, "image/png; charset=binary")

    assert picture.main([name]) == picture.DONE
    path = Path(capsys.readouterr().out.strip())
    assert (path.name, path.read_bytes()) == (f"{name}.png", PNG)
    assert path.parent.stat().st_mode & 0o077 == 0


def test_a_file_name_from_outside_never_decides_where_something_is_written(
    launchplane: dict[str, httpx2.Response], tmp_path: Path
) -> None:
    launchplane["/seat-files/chat-1"] = sent(PNG, "image/png", **{"Content-Disposition": 'attachment; filename="../../.zshrc"'})

    picture.main(["chat-1"])
    with pytest.raises(SystemExit):
        picture.main(["../decisions"])

    assert [file.name for file in tmp_path.rglob("*") if file.is_file()] == ["chat-1.png"]


@pytest.mark.skipif(shutil.which("sips") is None, reason="only a Mac converts an iPhone's picture")
def test_an_iphones_picture_is_converted_to_one_a_session_can_open(
    launchplane: dict[str, httpx2.Response], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    (tmp_path / "made.png").write_bytes(PNG)
    made = tmp_path / "made.heic"
    subprocess.run(["sips", "-s", "format", "heic", tmp_path / "made.png", "--out", made], check=True, capture_output=True)  # noqa: S603, S607
    launchplane["/seat-files/chat-2"] = sent(made.read_bytes(), "image/heic")

    assert picture.main(["chat-2"]) == picture.DONE
    assert Path(capsys.readouterr().out.strip()).read_bytes().startswith(b"\xff\xd8")


@pytest.mark.skipif(shutil.which("sips") is None, reason="only a Mac converts an iPhone's picture")
def test_a_damaged_iphone_picture_is_never_answered_with_a_path_to_nothing(
    launchplane: dict[str, httpx2.Response], capsys: pytest.CaptureFixture[str]
) -> None:
    launchplane["/seat-files/chat-4"] = sent(b"not a picture", "image/heic")

    assert picture.main(["chat-4"]) == picture.REFUSED
    assert "could not be converted" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("answer", "code", "said"),
    [
        (httpx2.Response(404), picture.REFUSED, "no picture chat-3 for this seat"),
        (httpx2.Response(415, text="Only pictures\ncan be fetched."), picture.REFUSED, "Only pictures can be fetched."),
        (sent(b"<svg/>", "image/svg+xml"), picture.REFUSED, "nothing was saved"),
        (httpx2.Response(503), picture.NO_ANSWER, "HTTP 503"),
    ],
)
def test_what_is_no_picture_for_this_seat_is_refused_in_words(
    launchplane: dict[str, httpx2.Response], capsys: pytest.CaptureFixture[str], answer: httpx2.Response, code: int, said: str
) -> None:
    launchplane["/seat-files/chat-3"] = answer

    assert picture.main(["chat-3"]) == code
    assert said in capsys.readouterr().out

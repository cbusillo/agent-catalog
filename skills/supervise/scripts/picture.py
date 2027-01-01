#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "httpx2==2.18.1",
#     "pydantic==2.14.4",
# ]
# ///
import argparse
import re
import subprocess
import sys
import tempfile
from http import HTTPStatus
from pathlib import Path
from typing import Final

sys.path.append(str(Path(__file__).resolve().parents[2] / "people" / "scripts"))
from launchplane import REFUSALS, NoAnswerError, response_to

DONE: Final = 0
REFUSED: Final = 3
NO_ANSWER: Final = 6
SECONDS_FOR_A_PICTURE: Final = 60
CONVERT_SECONDS: Final = 30
OPENED_AS_THEY_ARE: Final = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
AN_IPHONES_OWN: Final = {"image/heic": ".heic", "image/heif": ".heif"}


class RefusedError(Exception):
    pass


def say(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def picture_name(given: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+", given):
        message = f"{given!r} is not a picture's name, such as chat-812"
        raise argparse.ArgumentTypeError(message)
    return given


def fetched(name: str) -> tuple[bytes, str]:
    response = response_to("GET", f"/seat-files/{name}", seconds=SECONDS_FOR_A_PICTURE)
    match response.status_code:
        case HTTPStatus.OK:
            return response.content, response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        case HTTPStatus.NOT_FOUND:
            message = f"Launchplane has no picture {name} for this seat"
            raise RefusedError(message)
        case HTTPStatus.UNSUPPORTED_MEDIA_TYPE:
            message = f"Launchplane does not give {name} out: {' '.join(response.text.split())[:300]}"
            raise RefusedError(message)
        case status:
            message = f"{REFUSALS.get(status, 'it could not do that')} (HTTP {status})"
            raise NoAnswerError(message)


def as_a_jpeg(picture: Path) -> Path:
    converted = picture.with_suffix(".jpg")
    command = ["/usr/bin/sips", "--setProperty", "format", "jpeg", str(picture), "--out", str(converted)]
    try:
        subprocess.run(command, capture_output=True, timeout=CONVERT_SECONDS, check=True)  # noqa: S603 the Mac's own converter
    except (OSError, subprocess.SubprocessError) as error:
        message = f"the picture is an iPhone's {picture.suffix[1:]} and could not be converted ({type(error).__name__}). It is in {picture}"
        raise RefusedError(message) from error
    return converted


def saved(name: str, content: bytes, kind: str) -> Path:
    ending = (OPENED_AS_THEY_ARE | AN_IPHONES_OWN).get(kind)
    if ending is None:
        message = f"{name} is {kind or 'of no named kind'}, not a picture, so nothing was saved"
        raise RefusedError(message)
    picture = Path(tempfile.mkdtemp(prefix="launchplane-picture.")) / f"{name}{ending}"
    picture.write_bytes(content)
    return as_a_jpeg(picture) if kind in AN_IPHONES_OWN else picture


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="picture.py", description="Fetch a picture Chris sent in this seat's chat in Launchplane.")
    parser.add_argument("name", type=picture_name, help="the name the message gives, such as chat-812")
    name = parser.parse_args(arguments).name
    try:
        say(str(saved(name, *fetched(name))))
    except RefusedError as error:
        say(f"REFUSED: {error}.")
        return REFUSED
    except NoAnswerError as error:
        say(f"NO ANSWER from Launchplane: {error}.")
        return NO_ANSWER
    return DONE


if __name__ == "__main__":
    sys.exit(main())

import os
import re
import tempfile
from pathlib import Path
from typing import Final

from gh_as_bot.stop import StoppedError

STANDARD_INPUT: Final = "/dev/fd/0"
OPEN_FILE: Final = re.compile(r"/dev/fd/(\d+)")


def read_and_put_back(descriptor: int) -> bytes:
    try:
        with open(descriptor, "rb", closefd=False) as stream:
            given = stream.read()
        with tempfile.TemporaryFile() as unnamed:
            unnamed.write(given)
            unnamed.seek(0)
            os.dup2(unnamed.fileno(), descriptor)
    except OSError as error:
        what_failed = f"its input could not be read and kept for the real gh ({error.strerror})"
        raise StoppedError(what_failed, "Write the text into a file and pass the file.") from error
    return given


def read_named(name: str) -> bytes | None:
    open_file = OPEN_FILE.fullmatch(STANDARD_INPUT if name in {"-", "/dev/stdin"} else name)
    if open_file is not None:
        return read_and_put_back(int(open_file[1]))
    try:
        return Path(name).read_bytes() if Path(name).is_file() else None
    except OSError:
        return None

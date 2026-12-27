import os
import re
import tempfile
from pathlib import Path
from typing import Final

STANDARD_INPUT: Final = "/dev/fd/0"
OPEN_FILE: Final = re.compile(r"/dev/fd/(\d+)")


def read_and_put_back(descriptor: int) -> bytes:
    with open(descriptor, "rb", closefd=False) as stream:
        given = stream.read()
    with tempfile.TemporaryFile() as unnamed:
        unnamed.write(given)
        unnamed.seek(0)
        os.dup2(unnamed.fileno(), descriptor)
    return given


def read_named(name: str) -> bytes | None:
    open_file = OPEN_FILE.fullmatch(STANDARD_INPUT if name in {"-", "/dev/stdin"} else name)
    try:
        if open_file is not None:
            return read_and_put_back(int(open_file[1]))
        return Path(name).read_bytes() if Path(name).is_file() else None
    except OSError:
        return None

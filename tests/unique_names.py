import hashlib
import re
from pathlib import Path
from typing import Final

DIGITS: Final = 12
ENDS_IN_ONE: Final = re.compile(rf"[0-9a-f]{{{DIGITS}}}$")


def unique_name(tmp_path: Path) -> str:
    return hashlib.sha256(str(tmp_path).encode()).hexdigest()[:DIGITS]


def is_one_tests_own(folder: Path) -> bool:
    return ENDS_IN_ONE.search(folder.name) is not None

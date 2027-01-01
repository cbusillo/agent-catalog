import re
from pathlib import Path
from typing import Final

from python_inspection import inspection

CATALOG: Final = Path(__file__).resolve().parents[1]
SKILL: Final = (CATALOG / "skills" / "inspect" / "SKILL.md").read_text()
SHORT_ENOUGH_TO_LOAD_BEFORE_EVERY_HANDOFF: Final = 1600


def test_the_skill_does_not_grow_unnoticed() -> None:
    assert len(SKILL) <= SHORT_ENOUGH_TO_LOAD_BEFORE_EVERY_HANDOFF


def test_the_command_is_one_the_inspector_accepts() -> None:
    command = re.search(r"^uvx .* inspect-python (.+)$", SKILL, re.MULTILINE)

    assert command is not None
    assert inspection.parse_request(command[1].split()).changed


def test_every_session_is_told_which_skill_owns_the_inspection() -> None:
    assert "| `inspect` |" in (CATALOG / "seat" / "using-skills.md").read_text()

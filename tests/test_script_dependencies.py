import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_METADATA = re.compile(r"^# /// script\n(?P<lines>(?:#.*\n)+?)# ///$", re.MULTILINE)


def script_dependencies(script: Path) -> list[str]:
    found = SCRIPT_METADATA.search(script.read_text())
    if found is None:
        return []
    metadata = "\n".join(line[2:] for line in found["lines"].splitlines())
    return tomllib.loads(metadata).get("dependencies", [])


def scripts_with_dependencies() -> list[str]:
    listed = subprocess.run(["git", "grep", "-l", "^# /// script$"], cwd=ROOT, capture_output=True, text=True, check=True)  # noqa: S607 git from the PATH
    return [name for name in listed.stdout.splitlines() if script_dependencies(ROOT / name)]


@pytest.mark.parametrize("name", scripts_with_dependencies())
def test_a_script_runs_on_the_same_versions_its_tests_run_on(name: str) -> None:
    tested = tomllib.loads((ROOT / "pyproject.toml").read_text())["dependency-groups"]["dev"]

    assert set(script_dependencies(ROOT / name)) <= set(tested)

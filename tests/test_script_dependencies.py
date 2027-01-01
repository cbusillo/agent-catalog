import re
import shutil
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


def scripts_run_alone() -> list[str]:
    paths = [
        ":(glob)skills/*/scripts/*.py",
        "skills/harness-test/scripts/prove",
        "checks/new-comments.py",
        "seat/start.py",
        "seat/seat.py",
    ]
    listed = subprocess.run(["git", "ls-files", *paths], cwd=ROOT, capture_output=True, text=True, check=True)  # noqa: S603, S607 git from the PATH
    return [name for name in listed.stdout.splitlines() if '__name__ == "__main__"' in (ROOT / name).read_text()]


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv runs the catalog's scripts")
@pytest.mark.parametrize("name", scripts_run_alone())
def test_a_script_finds_every_package_it_imports_at_start_in_its_own_list(name: str) -> None:
    command = ["uv", "run", "--isolated", "--exact", "--no-project", "--quiet", "--script", str(ROOT / name), "--help"]
    done = subprocess.run(command, input="{}", capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own scripts

    assert (done.returncode, done.stderr) == (0, "")


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv runs the catalog's scripts")
def test_a_seat_downloads_no_second_codex_beside_the_installed_one_it_runs() -> None:
    command = ["uv", "export", "--script", str(ROOT / "seat" / "start.py"), "--no-hashes", "--no-header", "--no-annotate", "--quiet"]
    packages = subprocess.run(command, capture_output=True, text=True, check=True).stdout.splitlines()  # noqa: S603 the catalog's own script

    downloaded = {line.partition("==")[0] for line in packages if not line.endswith("sys_platform == 'never'")}
    assert "openai-codex" in downloaded
    assert "openai-codex-cli-bin" not in downloaded

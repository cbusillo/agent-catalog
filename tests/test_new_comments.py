import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

CHECK = Path(__file__).resolve().parents[1] / "checks" / "new-comments.py"
CHECKED = runpy.run_path(str(CHECK))
FOUND = 1
FAILED = 2
CODE = "def answer() -> int:\n    return 42\n"


def git(repository: Path, *arguments: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    asked = ["git", "-C", str(repository), *identity, *arguments]
    return subprocess.run(asked, capture_output=True, text=True, check=True).stdout  # noqa: S603 git from the test's PATH on its own folders


def commit(repository: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repository, "add", "--all")
    git(repository, "commit", "--quiet", "--allow-empty", "--message", "change")


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    git(tmp_path, "init", "--quiet", "--initial-branch", "main")
    commit(tmp_path, {"app.py": CODE})
    git(tmp_path, "switch", "--quiet", "--create", "work")
    return tmp_path


def check(repository: Path, *, in_actions: bool = False) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if key != "GITHUB_ACTIONS"}
    if in_actions:
        environment["GITHUB_ACTIONS"] = "true"
    asked = [sys.executable, str(CHECK), "--repo", str(repository), "--base", "main"]
    return subprocess.run(asked, capture_output=True, text=True, env=environment, check=False)  # noqa: S603 the catalog's own check


def findings_after(repository: Path, files: dict[str, str]) -> list[str]:
    commit(repository, files)
    result = check(repository)
    assert result.returncode == (FOUND if result.stdout else 0), result.stderr
    return result.stdout.splitlines()


def test_a_new_comment_fails_at_its_line(repository: Path) -> None:
    assert [line.split(": ")[0] for line in findings_after(repository, {"app.py": f"{CODE}# The answer never changes.\n"})] == [
        "app.py:3"
    ]


def test_a_new_inline_comment_fails(repository: Path) -> None:
    assert findings_after(repository, {"app.py": "def answer() -> int:\n    return 42  # fixed\n"})


def test_a_new_comment_in_a_new_file_fails(repository: Path) -> None:
    assert findings_after(repository, {"tools/new.py": "# A new helper.\nvalue = 1\n"})


def test_a_hash_inside_a_string_is_not_a_comment(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f'{CODE}COLOUR = "#ffffff"\nLABEL = f"{{COLOUR}} # {{COLOUR}}"\n'}) == []


def test_a_comment_already_on_the_base_passes_when_its_code_changes(repository: Path) -> None:
    commit(repository, {"app.py": "def answer() -> int:\n    return 42  # fixed\n"})
    git(repository, "switch", "--quiet", "main")
    git(repository, "merge", "--quiet", "--ff-only", "work")
    git(repository, "switch", "--quiet", "--create", "later")
    assert findings_after(repository, {"app.py": "def answer() -> int:\n    return 43  # fixed\n"}) == []


def test_a_comment_moved_to_another_file_passes(repository: Path) -> None:
    git(repository, "switch", "--quiet", "main")
    commit(repository, {"app.py": f"# Kept where it was written.\n{CODE}"})
    git(repository, "switch", "--quiet", "--create", "move")
    assert findings_after(repository, {"app.py": CODE, "other.py": "# Kept where it was written.\nvalue = 1\n"}) == []


def test_a_moved_comment_excuses_only_one_copy(repository: Path) -> None:
    git(repository, "switch", "--quiet", "main")
    commit(repository, {"app.py": f"# Kept where it was written.\n{CODE}"})
    git(repository, "switch", "--quiet", "--create", "copy")
    copies = {"app.py": CODE, "other.py": "# Kept where it was written.\nvalue = 1\n# Kept where it was written.\n"}
    assert len(findings_after(repository, copies)) == 1


def test_a_comment_the_base_gained_after_branching_does_not_excuse_a_new_one(repository: Path) -> None:
    commit(repository, {"app.py": f"{CODE}# Shared reason.\n"})
    commit(repository, {})
    git(repository, "switch", "--quiet", "main")
    commit(repository, {"base.py": "# Shared reason.\nvalue = 1\n"})
    git(repository, "switch", "--quiet", "work")
    result = check(repository)
    assert result.returncode == FOUND, result.stderr
    assert [line.split(": ")[0] for line in result.stdout.splitlines()] == ["app.py:3"]


def test_noqa_with_rule_codes_passes(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"{CODE}QUERY = f'SELECT {{1}}'  # noqa: S608\nX = 1  # noqa: E501, F401\n"}) == []


def test_noqa_with_several_spaces_after_a_comma_passes(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"import os, sys  # noqa: E401,  F401\n{CODE}"}) == []


def test_noqa_with_several_spaces_after_a_comma_followed_by_an_explanation_fails(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"import os, sys  # noqa: E401,  F401 unused for now\n{CODE}"})


def test_noqa_followed_by_an_explanation_fails(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"{CODE}main(env)  # noqa: F821 - provided by odoo-bin shell\n"})


def test_noinspection_passes(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"{CODE}# noinspection PyMethodMayBeStatic,PyUnusedLocal\nX = 1\n"}) == []


def test_isort_split_passes(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"import os\n# isort: split\nimport sys\n{CODE}"}) == []


def test_a_link_only_comment_passes(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"{CODE}# https://example.invalid/manual.pdf#page=100\n"}) == []


def test_a_link_with_words_fails(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"{CODE}# See https://example.invalid/manual.pdf\n"})


def test_license_lines_in_the_file_header_pass(repository: Path) -> None:
    header = "# Copyright 2017 Example Author\n# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).\n"
    assert findings_after(repository, {"copied.py": f"{header}{CODE}"}) == []


def test_license_lines_below_the_file_header_fail(repository: Path) -> None:
    lines = "# Copyright 2026 Example Author\n# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).\n"
    assert len(findings_after(repository, {"app.py": f"{CODE}{lines}"})) == len(lines.splitlines())


def test_a_shebang_passes_on_line_1_only(repository: Path) -> None:
    shebang = "#!/usr/bin/env python3\n"
    assert findings_after(repository, {"tools/run.py": f"{shebang}{CODE}"}) == []
    assert [line.split(": ")[0] for line in findings_after(repository, {"tools/later.py": f"{CODE}{shebang}"})] == [
        "tools/later.py:3"
    ]


def script_pinning(pin: str) -> str:
    return f'# /// script\n# requires-python = ">=3.13"\n# dependencies = ["pymssql=={pin}"]\n# ///\n{CODE}'


def test_script_metadata_in_a_new_file_passes(repository: Path) -> None:
    assert findings_after(repository, {"export.py": script_pinning("2.3.13")}) == []


def test_a_dependency_pin_changed_in_existing_script_metadata_passes(repository: Path) -> None:
    git(repository, "switch", "--quiet", "main")
    commit(repository, {"export.py": script_pinning("2.3.13")})
    git(repository, "switch", "--quiet", "--create", "upgrade")
    assert findings_after(repository, {"export.py": script_pinning("2.4.6")}) == []


def test_a_generated_file_passes(repository: Path) -> None:
    generated = "# Generated by ariadne-codegen\n# Source: schema.graphql\nfrom typing import Any\n"
    assert findings_after(repository, {"gql/client.py": generated}) == []


def test_a_file_python_cannot_tokenize_fails_as_unreadable_at_its_first_line(repository: Path) -> None:
    assert findings_after(repository, {"app.py": f"{CODE}TEXT = '''never closed\n"}) == [f"app.py:1: {CHECKED['UNREADABLE']}"]


def test_a_comment_moved_out_of_a_deleted_file_passes(repository: Path) -> None:
    git(repository, "switch", "--quiet", "main")
    commit(repository, {"old.py": "# Kept where it was written.\nvalue = 1\n"})
    git(repository, "switch", "--quiet", "--create", "delete")
    (repository / "old.py").unlink()
    assert findings_after(repository, {"app.py": f"# Kept where it was written.\n{CODE}"}) == []


def test_findings_are_error_annotations_in_github_actions(repository: Path) -> None:
    commit(repository, {"odd,name.py": "# Why.\nvalue = 1\n"})
    result = check(repository, in_actions=True)
    assert result.returncode == FOUND
    [annotation] = result.stdout.splitlines()
    assert annotation.startswith("::error file=odd%2Cname.py,line=1,")
    assert annotation.endswith(f"::{CHECKED['NEW_COMMENT']}")


def test_a_base_git_cannot_find_fails_naming_it(repository: Path) -> None:
    asked = [sys.executable, str(CHECK), "--repo", str(repository), "--base", "no-such-branch"]
    result = subprocess.run(asked, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own check
    assert result.returncode == FAILED
    assert "no-such-branch" in result.stderr

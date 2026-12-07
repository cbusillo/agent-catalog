import json
import subprocess
import sys
from pathlib import Path
from typing import Any

READ = Path(__file__).resolve().parents[1] / "skills" / "thread-read" / "scripts" / "read.py"
URL = "https://github.com/owner/tester/pull/5"
FIRST_PAGE = 30
STAND_IN_GH = """\
import json, os, sys
scenario = json.load(open(os.environ["SCENARIO"]))
arguments = sys.argv[1:]
with open(os.environ["SCENARIO"] + ".calls", "a") as calls:
    calls.write(json.dumps(arguments) + "\\n")
if arguments[:2] == ["pr", "view"]:
    print(json.dumps({"url": scenario["url"]}))
    sys.exit()
path = arguments[-1].split("?")[0]
if path in scenario.get("refuse", []):
    sys.exit(f"gh: HTTP 502 ({path})")
print(json.dumps(scenario["paths"][path]))
"""


def user(login: str) -> dict[str, str]:
    return {"login": login}


def comment(number: int, body: str) -> dict[str, object]:
    return {
        "id": number,
        "user": user("reviewer"),
        "created_at": f"2026-12-07T12:{number:02d}:00Z",
        "html_url": f"{URL}#issuecomment-{number}",
        "body": body,
    }


ISSUE = {
    "title": "Tester run",
    "state": "open",
    "user": user("author[bot]"),
    "created_at": "2026-12-07T11:00:00Z",
    "html_url": URL,
    "body": "Please add a line.",
    "pull_request": {"url": "https://api.github.com/repos/owner/tester/pulls/5"},
}
COMMENTS = [comment(number, f"Note {number}.") for number in range(1, FIRST_PAGE + 1)] + [
    comment(45, "One more past the first page.")
]
REVIEW = {
    "id": 900,
    "user": user("reviewer"),
    "state": "COMMENTED",
    "submitted_at": "2026-12-07T12:40:00Z",
    "html_url": f"{URL}#pullrequestreview-900",
    "body": "Please explain why.",
}
INLINE = {
    "id": 901,
    "pull_request_review_id": 900,
    "user": user("reviewer"),
    "path": "notes.txt",
    "line": 2,
    "created_at": "2026-12-07T12:40:00Z",
    "html_url": f"{URL}#discussion_r901",
    "body": "Please reword this line.",
}
PATHS = {
    "repos/owner/tester/issues/5": ISSUE,
    "repos/owner/tester/issues/5/comments": [COMMENTS[:FIRST_PAGE], COMMENTS[FIRST_PAGE:]],
    "repos/owner/tester/pulls/5/reviews": [[REVIEW]],
    "repos/owner/tester/pulls/5/comments": [[INLINE]],
}


def read(
    tmp_path: Path, *arguments: str, refuse: tuple[str, ...] = ()
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n{STAND_IN_GH}")
    gh.chmod(0o755)
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"url": URL, "paths": PATHS, "refuse": list(refuse)}))
    record = tmp_path / "runs.jsonl"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "SCENARIO": str(scenario), "THREAD_READ_RECORD": str(record)}
    done = subprocess.run([sys.executable, str(READ), *arguments], capture_output=True, text=True, env=env, check=False)  # noqa: S603 the catalog's own script
    return done, [json.loads(line) for line in record.read_text().splitlines()]


def test_read_shows_every_page_and_every_review_comment_and_records_each_entry_it_showed(tmp_path: Path) -> None:
    done, runs = read(tmp_path)

    assert done.returncode == 0, done.stdout
    for text in (
        "Please add a line.",
        "Note 1.",
        "One more past the first page.",
        "Please explain why.",
        "Please reword this line.",
    ):
        assert text in done.stdout
    assert "the description, 31 comments, 1 review, 1 review comment" in done.stdout
    assert runs[0]["thread"] == URL
    assert set(runs[0]["seen"]) >= {URL, f"{URL}#issuecomment-45", f"{URL}#pullrequestreview-900", f"{URL}#discussion_r901"}


def test_inline_review_comment_is_shown_under_its_review_with_its_file_and_line(tmp_path: Path) -> None:
    lines = read(tmp_path)[0].stdout.splitlines()

    review = next(index for index, line in enumerate(lines) if line.startswith("== review by reviewer, commented"))
    assert lines[review + 3].startswith("    == review comment by reviewer on notes.txt line 2")
    assert lines[review + 4] == "    Please reword this line."


def test_a_url_is_read_without_asking_gh_which_pull_request_it_is(tmp_path: Path) -> None:
    done, _ = read(tmp_path, URL)

    calls = (tmp_path / "scenario.json.calls").read_text()
    assert done.returncode == 0
    assert '"pr", "view"' not in calls


def test_a_failed_read_exits_nonzero_and_never_shows_a_partial_thread(tmp_path: Path) -> None:
    done, runs = read(tmp_path, refuse=("repos/owner/tester/pulls/5/comments",))

    assert done.returncode == 1
    failed = "gh api --hostname github.com --paginate --slurp repos/owner/tester/pulls/5/comments?per_page=100 failed"
    assert done.stdout.startswith(f"thread-read: could not read the thread: {failed}")
    assert "Note 1." not in done.stdout
    assert runs[0]["exit_status"] == 1

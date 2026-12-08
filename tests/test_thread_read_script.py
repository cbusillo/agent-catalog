import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

READ = Path(__file__).resolve().parents[1] / "skills" / "thread-read" / "scripts" / "read.py"
URL = "https://github.com/owner/tester/pull/5"
FIRST_PAGE = 30
STAND_IN_GH = """\
import json, os, sys
scenario = json.load(open(os.environ["SCENARIO"]))
arguments = sys.argv[1:]
with open(os.environ["SCENARIO"] + ".calls", "a") as calls:
    calls.write(json.dumps(arguments) + "\\n")
if arguments[0] in ("pr", "issue"):
    answer = scenario[arguments[0]]
    if "error" in answer:
        sys.exit(answer["error"])
    print(json.dumps(answer))
    sys.exit()
path = arguments[-1]
if path in scenario.get("refuse", []):
    sys.exit(f"gh: HTTP 502 ({path})")
pages = scenario["paths"][path]
if isinstance(pages, dict):
    print(json.dumps(pages))
elif "--paginate" in arguments and "--slurp" in arguments:
    print(json.dumps(pages))
elif "--slurp" in arguments:
    sys.exit("the `--slurp` option is only supported with `--paginate`")
else:
    print(json.dumps(pages[0]))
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
LATER_REVIEW = REVIEW | {
    "id": 902,
    "submitted_at": "2026-12-07T12:50:00Z",
    "html_url": f"{URL}#pullrequestreview-902",
    "body": "A review on the second page.",
}


def inline(number: int, review: int, body: str, **where: object) -> dict[str, object]:
    return {
        "id": number,
        "pull_request_review_id": review,
        "user": user("reviewer"),
        "path": "notes.txt",
        "subject_type": "line",
        "line": 2,
        "created_at": "2026-12-07T12:40:00Z",
        "html_url": f"{URL}#discussion_r{number}",
        "body": body,
    } | where


INLINE = inline(901, 900, "Please reword this line.")
LATER_INLINE = inline(903, 902, "An inline comment on the second page.", line=None, original_line=3)
ON_THE_FILE = inline(904, 902, "A comment on the whole file.", subject_type="file", line=None)
PATHS = {
    "repos/owner/tester/issues/5": ISSUE,
    "repos/owner/tester/issues/5/comments": [COMMENTS[:FIRST_PAGE], COMMENTS[FIRST_PAGE:]],
    "repos/owner/tester/pulls/5/reviews": [[REVIEW], [LATER_REVIEW]],
    "repos/owner/tester/pulls/5/comments": [[INLINE], [LATER_INLINE, ON_THE_FILE]],
}
NOT_A_PULL_REQUEST = "GraphQL: Could not resolve to a PullRequest with the number of 5. (repository.pullRequest)"


def read(
    tmp_path: Path, *arguments: str, refuse: tuple[str, ...] = (), **scenario: object
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n{STAND_IN_GH}")
    gh.chmod(0o755)
    scenario_file = tmp_path / "scenario.json"
    answers = {"pr": {"url": URL}, "issue": {"url": URL.replace("/pull/", "/issues/")}, "paths": PATHS, "refuse": list(refuse)}
    scenario_file.write_text(json.dumps(answers | scenario))
    record = tmp_path / "runs.jsonl"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "SCENARIO": str(scenario_file), "THREAD_READ_RECORD": str(record)}
    done = subprocess.run([sys.executable, str(READ), *arguments], capture_output=True, text=True, env=env, check=False)  # noqa: S603 the catalog's own script
    return done, [json.loads(line) for line in record.read_text().splitlines()]


def test_read_asks_for_every_page_and_shows_and_records_what_only_the_later_pages_hold(tmp_path: Path) -> None:
    done, runs = read(tmp_path)

    assert done.returncode == 0, done.stdout
    for text in ("One more past the first page.", "A review on the second page.", "An inline comment on the second page."):
        assert text in done.stdout
    assert "the description, 31 comments, 2 reviews, 3 review comments" in done.stdout
    assert runs[0]["thread"] == URL
    assert set(runs[0]["seen"]) >= {f"{URL}#issuecomment-45", f"{URL}#pullrequestreview-902", f"{URL}#discussion_r903"}


def test_a_comment_on_the_whole_file_is_not_called_outdated_but_one_whose_line_is_gone_is(tmp_path: Path) -> None:
    headings = [line.strip() for line in read(tmp_path)[0].stdout.splitlines() if "review comment by" in line]

    assert any(heading.startswith("== review comment by reviewer on notes.txt at") for heading in headings)
    assert any(heading.startswith("== review comment by reviewer on notes.txt line 3, outdated at") for heading in headings)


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
    failed = "gh api --hostname github.com --paginate --slurp repos/owner/tester/pulls/5/comments failed"
    assert done.stdout.startswith(f"thread-read: could not read the thread: {failed}")
    assert "Note 1." not in done.stdout
    assert runs[0]["exit_status"] == 1


def test_a_number_that_is_no_pull_request_is_read_as_the_issue_it_names(tmp_path: Path) -> None:
    issue = {key: value for key, value in ISSUE.items() if key != "pull_request"} | {
        "html_url": f"{URL.replace('/pull/', '/issues/')}"
    }

    done, runs = read(tmp_path, "5", pr={"error": NOT_A_PULL_REQUEST}, paths=PATHS | {"repos/owner/tester/issues/5": issue})

    assert done.returncode == 0, done.stdout
    assert runs[0]["thread"] == "https://github.com/owner/tester/issues/5"
    assert "the description, 31 comments." in done.stdout


def test_a_pull_request_lookup_that_failed_for_another_reason_is_not_taken_for_an_issue(tmp_path: Path) -> None:
    done, _ = read(tmp_path, "5", pr={"error": "HTTP 401: Bad credentials (https://api.github.com/graphql)"})

    calls = (tmp_path / "scenario.json.calls").read_text()
    assert done.returncode == 1
    assert "Bad credentials" in done.stdout
    assert '"issue", "view"' not in calls


@pytest.mark.parametrize(
    "filters", [("--json", "comments,reviews", "--jq", ".comments[].body"), ("-q", ".body"), ("--json",), ("--jq",), ("-q",)]
)
def test_a_filter_is_refused_with_how_to_read_the_whole_thread_and_the_refusal_is_recorded(
    tmp_path: Path, filters: tuple[str, ...]
) -> None:
    done, runs = read(tmp_path, "5", *filters)

    assert done.returncode not in {0, 1}
    assert done.stdout.startswith("thread-read: ")
    assert f"Read the whole thread without it: python3 {READ}" in done.stdout
    assert "Note 1." not in done.stdout
    assert runs[0]["exit_status"] == done.returncode
    assert runs[0]["arguments"] == ["5", *filters]
    assert not (tmp_path / "scenario.json.calls").exists()


def test_an_address_and_a_repo_that_names_another_repository_is_refused(tmp_path: Path) -> None:
    done, _ = read(tmp_path, URL, "--repo", "owner/elsewhere")

    assert done.returncode == 1
    assert "the address names owner/tester, but --repo names owner/elsewhere" in done.stdout


def test_a_repo_on_another_host_than_the_address_is_refused(tmp_path: Path) -> None:
    done, _ = read(tmp_path, URL, "--repo", "enterprise.example/owner/tester")

    assert done.returncode == 1
    assert "the address names github.com/owner/tester, but --repo names enterprise.example/owner/tester" in done.stdout


def read_in(folder: Path, *arguments: str) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    folder.mkdir()
    return read(folder, *arguments)


def test_repo_before_or_after_the_number_reads_the_same_thread(tmp_path: Path) -> None:
    before, runs_before = read_in(tmp_path / "before", "--repo", "owner/tester", "5")
    after, _ = read_in(tmp_path / "after", "5", "-R", "owner/tester")

    assert before.returncode == after.returncode == 0
    assert before.stdout == after.stdout
    assert runs_before[0]["arguments"] == ["--repo", "owner/tester", "5"]
    pr_view = '["pr", "view", "5", "--repo", "owner/tester", "--json", "url"]'
    assert pr_view in (tmp_path / "before" / "scenario.json.calls").read_text()
    assert pr_view in (tmp_path / "after" / "scenario.json.calls").read_text()

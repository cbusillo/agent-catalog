import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

READY = Path(__file__).resolve().parents[1] / "skills" / "checks-watch" / "scripts" / "ready.py"
HEAD = "b" * 40
OLDER = "a" * 40
PERSON = {
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}

STAND_IN_GH = """\
import json, os, sys
state_path = os.environ["READY_STATE"]
state = json.load(open(state_path))
arguments = sys.argv[1:]
if arguments[:2] == ["pr", "view"]:
    print(json.dumps(state["pull"]))
elif "POST" in arguments:
    body = arguments[arguments.index("-f") + 1].removeprefix("body=")
    url = f"https://github.com/owner/tester/pull/5#issuecomment-{len(state['comments']) + 1}"
    state["comments"].append({"html_url": url, "body": body})
    json.dump(state, open(state_path, "w"))
    print(json.dumps({"html_url": url}))
else:
    print(json.dumps([state["comments"]]))
"""

STAND_IN_WATCH = """\
import os
print("Watching pull request #5.")
print(os.environ["WATCH_SAYS"])
"""


def pull(**changes: object) -> dict[str, object]:
    found: dict[str, object] = {
        "number": 5,
        "url": "https://github.com/owner/tester/pull/5",
        "headRefOid": HEAD,
        "headRefName": "t/run",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
    }
    return found | changes


def ready(folder: Path, watch_says: str, found: dict[str, object], cwd: Path | None = None) -> tuple[int, str, list[dict[str, str]]]:
    scripts = folder / "scripts"
    if not scripts.exists():
        scripts.mkdir()
        shutil.copy(READY, scripts / "ready.py")
        (scripts / "watch.py").write_text(STAND_IN_WATCH)
        (folder / "bin").mkdir()
        (folder / "bin" / "gh").write_text(f"#!{sys.executable} -IS\n{STAND_IN_GH}")
        (folder / "bin" / "gh").chmod(0o700)
        (folder / "state.json").write_text(json.dumps({"comments": []}))
    state = json.loads((folder / "state.json").read_text()) | {"pull": found}
    (folder / "state.json").write_text(json.dumps(state))
    env = {
        "PATH": f"{folder / 'bin'}:{os.environ['PATH']}",
        "HOME": str(folder),
        "READY_STATE": str(folder / "state.json"),
        "WATCH_SAYS": watch_says,
    }
    command = [sys.executable, str(scripts / "ready.py")]
    done = subprocess.run(command, cwd=cwd or folder, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's script, as a session runs it
    return done.returncode, done.stdout, json.loads((folder / "state.json").read_text())["comments"]


def test_ready_hands_off_a_passed_head_once_and_a_second_run_posts_nothing(tmp_path: Path) -> None:
    first = ready(tmp_path, f"checks-watch: passed on {HEAD}", pull())
    second = ready(tmp_path, f"checks-watch: passed on {HEAD}", pull())

    assert (first[0], second[0]) == (0, 0)
    assert [comment["body"].split(":")[0] for comment in second[2]] == [f"Ready on {HEAD}"]
    assert "already handed off" in second[1]


@pytest.mark.parametrize(
    ("watch_says", "status"),
    [(f"checks-watch: failed on {HEAD}", 1), (f"checks-watch: UNKNOWN on {HEAD}: --timeout 5m ran out", 2)],
)
def test_ready_hands_off_nothing_unless_the_watch_says_every_check_passed(tmp_path: Path, watch_says: str, status: int) -> None:
    code, said, comments = ready(tmp_path, watch_says, pull())

    assert (code, comments) == (status, [])
    assert said.splitlines()[-1].startswith(("ready: refused on", "ready: UNKNOWN on"))


@pytest.mark.parametrize(
    ("found", "named"),
    [
        (pull(headRefOid=OLDER), "the head moved"),
        (pull(state="MERGED"), "is merged"),
        (pull(isDraft=True), "gh pr ready 5"),
        (pull(mergeable="CONFLICTING"), "conflicts with its base"),
    ],
)
def test_ready_refuses_a_pull_request_that_is_not_the_open_mergeable_head_that_passed(
    tmp_path: Path, found: dict[str, object], named: str
) -> None:
    code, said, comments = ready(tmp_path, f"checks-watch: passed on {HEAD}", found)

    assert (code, comments) == (1, [])
    assert named in said


@pytest.mark.parametrize("pushed", [True, False])
def test_ready_hands_off_from_a_checkout_on_the_pull_requests_branch_only_when_it_is_at_the_head(
    tmp_path: Path, *, pushed: bool
) -> None:
    clone = tmp_path / "clone"
    env = os.environ | PERSON
    subprocess.run(["git", "init", "-q", "-b", "t/run", str(clone)], check=True, env=env)  # noqa: S603, S607 git from the test's PATH
    subprocess.run(["git", "-C", str(clone), "commit", "-q", "--allow-empty", "-m", "Local"], check=True, env=env)  # noqa: S603, S607 git from the test's PATH
    local = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603, S607 git from the test's PATH
    head = local if pushed else HEAD

    code, said, comments = ready(tmp_path, f"checks-watch: passed on {head}", pull(headRefOid=head), cwd=clone)

    assert (code, len(comments)) == ((0, 1) if pushed else (1, 0))
    assert pushed or "push it, then run ready again" in said

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest

STRANGER: Final = Path(__file__).resolve().parents[1] / "skills" / "supervise" / "scripts" / "stranger.py"
REPOSITORY: Final = "cbusillo/launchplane-next"
LONG_AGO: Final = "2026-01-01T00:00:00Z"
JUST_NOW: Final = f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"
TODAY: Final = f"{datetime.now().astimezone():%Y-%m-%d}"
YESTERDAY: Final = f"{datetime.now().astimezone() - timedelta(days=1):%Y-%m-%d}"
LOOKS_PRIVATE: Final = "made-up-key"
GH: Final = f"""#!{sys.executable}
import json, os, re, sys
world = json.load(open(os.environ["WORLD"]))
asked = " ".join(sys.argv[1:])
items = {{item["number"]: item for item in world["items"]}}
def thread(item):
    return {{"title": item["title"], "html_url": item["url"], "state": "open", "created_at": item["createdAt"],
            "user": {{"login": "seat-app[bot]"}}, "body": item["body"]}}
if "(states: OPEN" in asked:
    kind = "issues" if " issues(states" in asked else "pullRequests"
    nodes = [item for item in items.values() if kind == "issues" and item["state"] == "OPEN"]
    page = {{"pageInfo": {{"hasNextPage": False, "endCursor": None}}, "nodes": nodes}}
    print(json.dumps([{{"data": {{"viewer": {{"login": "seat-app[bot]"}}, "repository": {{kind: page}}}}}}]))
elif "graphql" in asked:
    numbers = re.findall(r"(n\\d+): .*?number: (\\d+)", asked)
    print(json.dumps({{"data": {{name: {{"issueOrPullRequest": items.get(int(number))}} for name, number in numbers}}}}))
elif "issues/comments/" in asked:
    print(json.dumps({{"html_url": asked, "created_at": "{LONG_AGO}", "body": world["comments"][asked.rsplit("/", 1)[1]]}}))
elif asked.startswith("api repos/") and asked.count("/") == 2:
    print(json.dumps({{"visibility": "private" if asked.removeprefix("api repos/") in world["private"] else "public"}}))
elif asked.endswith("/comments"):
    print("[[]]")
else:
    print(json.dumps(thread(items[int(asked.rsplit("/", 1)[1])])))
"""
AGY: Final = f"""#!{sys.executable}
import json, os, pathlib, sys
world = json.load(open(os.environ["WORLD"]))
here = pathlib.Path(".")
saw = {{"arguments": sys.argv[1:], "files": {{str(file): file.read_text() for file in here.rglob("*") if file.is_file()}}}}
with open(os.environ["SAW"], "a") as record:
    record.write(json.dumps(saw) + "\\n")
if world["reader_problem"]:
    sys.exit(world["reader_problem"])
numbers = [int(file.stem) for file in here.glob("items/*.md")]
answers = [world["answers"][str(number)] | {{"number": number}} for number in numbers if str(number) in world["answers"]]
print(json.dumps({{"status": "SUCCESS", "structured_output": {{"items": answers}}}}))
"""
GITLEAKS: Final = f"""#!{sys.executable}
import json, pathlib, sys
if sys.argv[1] == "stdin":
    sys.exit(9 if "{LOOKS_PRIVATE}" in sys.stdin.read() else 0)
found = [str(file) for file in pathlib.Path(sys.argv[2]).rglob("*") if file.is_file() and "{LOOKS_PRIVATE}" in file.read_text()]
pathlib.Path(sys.argv[sys.argv.index("--report-path") + 1]).write_text(json.dumps([{{"File": file}} for file in found]))
"""


def item(number: int, **changed: object) -> dict[str, Any]:
    made: dict[str, Any] = {
        "__typename": "Issue",
        "number": number,
        "title": f"Wanted {number}",
        "url": f"https://github.com/{REPOSITORY}/issues/{number}",
        "body": f"What item {number} asks for.",
        "state": "OPEN",
        "createdAt": LONG_AGO,
        "updatedAt": LONG_AGO,
        "closedAt": None,
        "repository": {"visibility": "PUBLIC"},
        "author": {"__typename": "Bot", "login": "seat-app"},
        "milestone": None,
        "labels": {"nodes": []},
        "timelineItems": {"nodes": []},
    }
    return made | changed


def answer(verdict: str, protected: str = "no") -> dict[str, str]:
    return {"verdict": verdict, "why": "Its last part landed.", "evidence": "merged.txt", "protected": protected}


class Desk:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.tools = folder / "tools"
        self.tools.mkdir()
        for name, text in (("gh", GH), ("agy", AGY), ("gitleaks", GITLEAKS)):
            (self.tools / name).write_text(text)
            (self.tools / name).chmod(0o755)
        self.product = folder / "product"
        self.product.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commits({"app.py": "print('hello')\n"})
        self.world: dict[str, Any] = {"items": [], "answers": {}, "comments": {}, "private": [], "reader_problem": ""}

    def git(self, *arguments: str) -> None:
        identity = ["-c", "user.name=A Tester", "-c", "user.email=tester@example.com"]
        subprocess.run(["git", "-C", str(self.product), *identity, *arguments], check=True)  # noqa: S603, S607 git on a folder the test made

    def commits(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            (self.product / name).write_text(text)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "Change the product")

    def has(self, *items: dict[str, Any], **answers: dict[str, str]) -> None:
        self.world |= {"items": list(items), "answers": {name.removeprefix("n"): said for name, said in answers.items()}}

    def runs(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        (self.folder / "world.json").write_text(json.dumps(self.world))
        env = {
            "PATH": f"{self.tools}:{os.environ['PATH']}",
            "HOME": str(self.folder),
            "WORLD": str(self.folder / "world.json"),
            "SAW": str(self.folder / "saw"),
            "AGENT_EVIDENCE_ROOT": str(self.folder / "evidence"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.file://{self.product}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{REPOSITORY}",
        }
        command = [sys.executable, str(STRANGER), *arguments]
        return subprocess.run(command, cwd=self.folder, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own script

    def round(self) -> dict[str, Any]:
        self.runs("round", "launchplane")
        return json.loads(self.saved(TODAY).read_text())

    def saved(self, day: str) -> Path:
        return self.folder / "evidence" / "agent-catalog" / "stranger-rounds" / "launchplane" / f"{day}.json"

    def was_asked_yesterday(self, number: int, touched_at: str) -> None:
        past = {"number": number, "touched_at": touched_at, "verdict": "false wait"}
        self.saved(YESTERDAY).parent.mkdir(parents=True, exist_ok=True)
        self.saved(YESTERDAY).write_text(json.dumps({"day": YESTERDAY, "items": [past], "problems": []}))

    def reader_saw(self) -> list[dict[str, Any]]:
        saw = self.folder / "saw"
        return [json.loads(line) for line in saw.read_text().splitlines()] if saw.exists() else []


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


def verdicts(found: dict[str, Any]) -> dict[int, str]:
    return {answered["number"]: answered["verdict"] for answered in found["items"]}


def test_an_item_someone_touched_within_a_day_is_not_asked_about(desk: Desk) -> None:
    desk.has(item(1), item(2, updatedAt=JUST_NOW), n1=answer("keep"), n2=answer("keep"))

    assert desk.round()["asked"] == [1]


def test_a_reader_at_its_limit_is_a_named_problem_and_never_a_quiet_empty_list(desk: Desk) -> None:
    desk.has(item(1))
    desk.world["reader_problem"] = "weekly limit reached"

    done = desk.runs("round", "launchplane")

    [problem] = json.loads(desk.saved(TODAY).read_text())["problems"]
    assert done.returncode == 1
    assert "no answer for 1" in problem
    assert "weekly limit reached" in problem
    assert problem in desk.runs("read", "launchplane").stdout


@pytest.mark.parametrize(
    "said", [{}, {"n1": answer("close it")}, {"n1": answer("keep") | {"why": " "}}], ids=["left-out", "verdict", "no-why"]
)
def test_an_answer_not_in_the_form_asked_for_is_a_named_problem(desk: Desk, said: dict[str, dict[str, str]]) -> None:
    desk.has(item(1), **said)

    found = desk.round()

    assert found["items"] == []
    assert "not in the form asked for" in found["problems"][0]


@pytest.mark.parametrize(
    ("changed", "protected"),
    [
        ({"author": {"__typename": "User", "login": "a-stranger"}}, "no"),
        ({"author": {"__typename": "Bot", "login": "a-clients-app"}}, "no"),
        ({"author": None}, "no"),
        ({"labels": {"nodes": [{"name": "client-request"}]}}, "no"),
        ({"milestone": {"title": "First one live"}}, "no"),
        ({}, "security finding"),
        ({}, "live breakage"),
    ],
    ids=[
        "outside-user",
        "clients-agent",
        "deleted-account",
        "client-label",
        "milestone",
        "reader-says-security",
        "reader-says-breakage",
    ],
)
def test_a_protected_item_is_never_proposed_for_closing(desk: Desk, changed: dict[str, Any], protected: str) -> None:
    desk.has(item(1, **changed), item(2), n1=answer("close: done", protected), n2=answer("close: done"))

    assert verdicts(desk.round()) == {1: "ask", 2: "close: done"}


def test_a_thread_with_a_secret_is_named_as_left_out_and_never_reaches_the_reader(desk: Desk) -> None:
    desk.has(item(1, body=f"The key is {LOOKS_PRIVATE}"), item(2), n2=answer("keep"))

    found = desk.round()

    assert found["problems"] == ["1 was left out: its thread seems to hold a secret"]
    assert LOOKS_PRIVATE not in json.dumps(desk.reader_saw())
    assert verdicts(found) == {2: "keep"}


def test_nothing_is_sent_when_no_thread_can_be_checked_for_secrets(desk: Desk) -> None:
    (desk.tools / "gitleaks").write_text(f"#!{sys.executable}\nimport sys\nsys.exit('no rules found')\n")
    desk.has(item(1), n1=answer("keep"))

    assert "no rules found" in desk.round()["problems"][0]
    assert desk.reader_saw() == []


def test_the_reader_gets_the_products_code_but_not_what_tells_an_agent_about_it_nor_a_file_with_a_secret(desk: Desk) -> None:
    desk.commits({"DIRECTION.md": "Our aim.\n", "AGENTS.md": "Our rules.\n", "settings.py": LOOKS_PRIVATE})
    desk.has(item(1), n1=answer("keep"))
    desk.round()

    [saw] = desk.reader_saw()
    assert {name for name in saw["files"] if name.startswith("code/")} == {"code/app.py"}


def test_the_reader_may_not_write_run_or_fetch_anything(desk: Desk) -> None:
    desk.has(item(1), n1=answer("keep"))
    desk.round()

    [saw] = desk.reader_saw()
    settings = json.loads(saw["arguments"][saw["arguments"].index("--settings") + 1])
    assert set(settings["permissions"]["deny"]) >= {"write_file(*)", "command(*)", "mcp(*)", "read_url(*)", "execute_url(*)"}
    assert settings["permissions"]["allow"] == []
    assert "--sandbox" in saw["arguments"]


def test_the_reader_sees_whether_what_an_item_waits_for_has_happened_and_the_public_comment_it_cites(desk: Desk) -> None:
    landed = item(7, title="Build the store", state="MERGED", mergedAt=LONG_AGO, updatedAt=JUST_NOW)
    cited = "https://github.com/owner/open/issues/3#issuecomment-31"
    desk.has(item(1, body=f"Waits for #7, as {cited} says."), landed, n1=answer("false wait"))
    desk.world["comments"] = {"31": "Build the store first."}
    desk.round()

    thread = desk.reader_saw()[0]["files"]["items/1.md"]
    assert f"(merged {LONG_AGO}): Build the store" in thread
    assert "Build the store first." in thread


def test_nothing_from_a_private_repository_a_public_thread_names_reaches_the_outside_reader(desk: Desk) -> None:
    hidden = {"repository": {"visibility": "PRIVATE"}, "updatedAt": JUST_NOW}
    cited = "https://github.com/owner/closed/issues/3#issuecomment-31"
    naming = {"source": item(8, title="Names it in private", **hidden)}
    asked = item(1, body=f"See #7, {cited} and Q1234.", timelineItems={"nodes": [naming]})
    desk.has(asked, item(7, title="Named and private", **hidden), n1=answer("keep"))
    desk.world |= {"comments": {"31": "A private word."}, "private": ["owner/closed"]}
    desk.round()

    thread = desk.reader_saw()[0]["files"]["items/1.md"]
    assert "A private word." not in thread
    assert "Named and private" not in thread
    assert "Names it in private" not in thread
    assert "comment 31 in owner/closed: private, not shown" in thread
    assert "Q1234: private, not shown" in thread


def test_nothing_of_a_private_product_reaches_the_outside_reader_and_its_round_says_so(desk: Desk) -> None:
    desk.has(item(1), n1=answer("keep"))
    desk.world["private"] = [REPOSITORY]

    assert "is private" in desk.round()["problems"][0]
    assert desk.reader_saw() == []


def test_an_unanswered_item_still_waits_since_the_day_it_was_first_asked_about(desk: Desk) -> None:
    desk.was_asked_yesterday(1, LONG_AGO)
    desk.has(item(1), n1=answer("close: done"))

    assert desk.round()["items"][0]["waiting_since"] == YESTERDAY


def test_an_item_the_seat_touched_since_it_was_asked_about_starts_waiting_anew(desk: Desk) -> None:
    desk.was_asked_yesterday(1, "2025-12-01T00:00:00Z")
    desk.has(item(1), n1=answer("close: done"))

    assert desk.round()["items"][0]["waiting_since"] == TODAY


def test_closing_or_commenting_on_an_item_takes_it_off_the_seats_list(desk: Desk) -> None:
    desk.has(
        item(1),
        item(2),
        item(3),
        item(4),
        n1=answer("close: done"),
        n2=answer("false wait"),
        n3=answer("keep"),
        n4=answer("false wait"),
    )
    desk.round()
    desk.world["items"] = [item(1, state="CLOSED"), item(2, updatedAt=JUST_NOW), item(3), item(4)]

    listed = [line for line in desk.runs("read", "launchplane").stdout.splitlines() if line.startswith("#")]
    assert listed == [f"#4 false wait, since {TODAY}: Wanted 4"]


def test_a_second_run_of_a_whole_round_asks_nobody_and_one_with_a_problem_is_asked_again(desk: Desk) -> None:
    desk.has(item(1))
    desk.round()
    desk.has(item(1), n1=answer("keep"))
    assert verdicts(desk.round()) == {1: "keep"}
    asked_so_far = desk.reader_saw()
    desk.round()

    assert desk.reader_saw() == asked_so_far

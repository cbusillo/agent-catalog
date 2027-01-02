import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final

import pytest
from stand_in_launchplane import Launchplane, running
from test_launch_script import CODEX_ACCOUNT, CONTEXT_PANEL, Seat, entry, needs_tmux

STRANGER: Final = Path(__file__).resolve().parents[1] / "skills" / "supervise" / "scripts" / "stranger.py"
REPOSITORY: Final = "cbusillo/launchplane-next"
OPW: Final = "cbusillo/odoo-tenant-opw"
CELL_MECHANIC: Final = "cbusillo/odoo-tenant-cm"
LONG_AGO: Final = "2026-01-01T00:00:00Z"
JUST_NOW: Final = f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"
HOURS_TO_NOON: Final = 12 - datetime.now(UTC).hour
WHERE_IT_IS_NOON: Final = timezone(timedelta(hours=HOURS_TO_NOON))
TODAY: Final = f"{datetime.now(WHERE_IT_IS_NOON):%Y-%m-%d}"
KEY: Final = "made-up-key-of-the-catalogs-seat"
NOBODY_ASKED: Final = "waits for Chris, and nobody asked him"
ASKS_CHRIS: Final = "Next action: ask Chris to name the first Client."
YESTERDAY: Final = f"{datetime.now(WHERE_IT_IS_NOON) - timedelta(days=1):%Y-%m-%d}"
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
    if world.get("lost_repository"):
        lost = [{{"type": "NOT_FOUND", "path": [name]}} for name, _ in numbers]
        print(json.dumps({{"data": {{name: None for name, _ in numbers}}, "errors": lost}}))
        sys.exit("Could not resolve to a Repository")
    data = {{name: {{"issueOrPullRequest": items.get(int(number))}} for name, number in numbers}}
    error_type = world.get("missing_item_error", "NOT_FOUND")
    errors = [{{"type": error_type, "path": [name, "issueOrPullRequest"]}} for name, number in numbers if int(number) not in items]
    print(json.dumps({{"data": data, "errors": errors}}))
    sys.exit(error_type if errors else 0)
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
CODEX: Final = f"""#!{sys.executable}
import json, os, pathlib, sys
world = json.load(open(os.environ["WORLD"]))
here = pathlib.Path(".")
config = (pathlib.Path(os.environ["CODEX_HOME"]) / "config.toml").read_text()
files = {{str(file): file.read_text() for file in here.rglob("*") if file.is_file()}}
with open(os.environ["SAW"], "a") as record:
    record.write(json.dumps({{"brief": sys.stdin.read(), "config": config, "program": sys.argv[0], "files": files}}) + "\\n")
if world["reader_problem"]:
    sys.exit(world["reader_problem"])
numbers = [int(file.stem) for file in here.glob("items/*.md")]
answers = [world["answers"][str(number)] | {{"number": number}} for number in numbers if str(number) in world["answers"]]
pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(json.dumps({{"items": answers}}))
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
        "repository": {"visibility": "PUBLIC", "nameWithOwner": REPOSITORY},
        "author": {"__typename": "Bot", "login": "seat-app"},
        "comments": {"nodes": []},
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
        self.seat = folder / "catalog"
        self.seat.mkdir()
        self.seat_is_in("cbusillo/agent-catalog")
        self.product = folder / "product"
        self.product.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commits({"app.py": "print('hello')\n"})
        key = folder / ".config/agent-catalog/launchplane/catalog.key"
        key.parent.mkdir(parents=True)
        key.write_text(KEY)
        key.chmod(0o600)
        self.world: dict[str, Any] = {"items": [], "answers": {}, "comments": {}, "private": [], "reader_problem": ""}

    def seat_is_in(self, repository: str) -> None:
        subprocess.run(["git", "init", "-q", str(self.seat)], check=True)  # noqa: S603, S607 git on a folder the test made
        origin = ["config", "remote.origin.url", f"https://github.com/{repository}.git"]
        subprocess.run(["git", "-C", str(self.seat), *origin], check=True)  # noqa: S603, S607 git on a folder the test made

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
            "TZ": f"NOON{-HOURS_TO_NOON:+d}",
            "HOME": str(self.folder),
            "WORLD": str(self.folder / "world.json"),
            "SAW": str(self.folder / "saw"),
            "AGENT_SEAT": str(self.seat),
            "AGENT_ACCOUNTS": str(self.folder / "private" / "accounts.json"),
            "CONTEXT_PANEL": str(self.tools / "context-panel"),
            "PANEL_SNAPSHOT": str(self.folder / "snapshot.json"),
            "PANEL_RECEIPTS": str(self.folder / "receipts"),
            "PANEL_CALLS": str(self.folder / "panel-calls"),
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_1": f"url.file://{self.product}.insteadOf",
            "GIT_CONFIG_VALUE_1": f"https://github.com/{OPW}",
            "GIT_CONFIG_KEY_0": f"url.file://{self.product}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{REPOSITORY}",
        }
        command = [sys.executable, str(STRANGER), *arguments]
        return subprocess.run(command, cwd=self.folder, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own script

    def round(self) -> dict[str, Any]:
        self.runs("round", "launchplane")
        return json.loads(self.saved(TODAY).read_text())

    def has_codex(self) -> None:
        launcher = Seat(self.folder)
        launcher.tools = self.tools
        launcher.stand_in("installed-codex", CODEX)
        (self.tools / "codex").symlink_to(self.tools / "installed-codex")
        launcher.stand_in("context-panel", CONTEXT_PANEL)
        profile = Path(launcher.profile("codex-main"))
        (profile / "auth.json").write_text("{}")
        (profile / "config.toml").write_text('sandbox_mode = "danger-full-access"\nmodel = "a-model"\n')
        launcher.seat_file(entry(CODEX_ACCOUNT, str(profile)))
        launcher.use_next(CODEX_ACCOUNT, picks=(CODEX_ACCOUNT["id"],))

    def opw_round(self) -> dict[str, Any]:
        self.runs("round", "opw")
        return json.loads((self.saved(TODAY).parents[1] / "opw" / f"{TODAY}.json").read_text())

    def saved(self, day: str) -> Path:
        return self.folder / ".local/state/agent-catalog/stranger-rounds/launchplane" / f"{day}.json"

    def was_asked_yesterday(self, number: int, touched_at: str) -> None:
        past = {"number": number, "touched_at": touched_at, "verdict": "false wait"}
        self.saved(YESTERDAY).parent.mkdir(parents=True, exist_ok=True)
        self.saved(YESTERDAY).write_text(json.dumps({"day": YESTERDAY, "items": [past], "problems": []}))

    def has_waited(self, **days: int) -> None:
        items = [
            {
                "number": int(name.removeprefix("n")),
                "title": "Wanted",
                "url": f"https://github.com/{REPOSITORY}/issues/{name.removeprefix('n')}",
                "touched_at": LONG_AGO,
                "verdict": "false wait",
                "why": "It landed.",
                "evidence": "merged.txt",
                "waiting_since": days_ago(ago),
            }
            for name, ago in days.items()
        ]
        self.saves(items)

    def saves(self, items: list[dict[str, Any]], *, hours_ago: int = 0, problems: tuple[str, ...] = (), day: str = TODAY) -> None:
        started = f"{datetime.now(UTC) - timedelta(hours=hours_ago):%Y-%m-%dT%H:%M:%SZ}"
        found = {"product": "launchplane", "day": day, "started_at": started, "items": items, "problems": list(problems)}
        self.saved(day).parent.mkdir(parents=True, exist_ok=True)
        self.saved(day).write_text(json.dumps(found))

    def reader_saw(self) -> list[dict[str, Any]]:
        saw = self.folder / "saw"
        return [json.loads(line) for line in saw.read_text().splitlines()] if saw.exists() else []


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


@pytest.fixture
def launchplane(desk: Desk) -> Iterator[Launchplane]:
    with running(KEY) as stand_in:
        (desk.folder / ".config/agent-catalog/launchplane/address").write_text(stand_in.address)
        yield stand_in


def days_ago(days: int) -> str:
    return f"{datetime.now(WHERE_IT_IS_NOON) - timedelta(days=days):%Y-%m-%d}"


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


@pytest.mark.parametrize("touched_at", [LONG_AGO, JUST_NOW], ids=["untouched", "just-touched"])
def test_a_title_with_a_secret_does_not_reach_the_reader_even_without_its_thread(desk: Desk, touched_at: str) -> None:
    desk.has(item(1, title=f"Example {LOOKS_PRIVATE}", updatedAt=touched_at), item(2), n2=answer("keep"))

    found = desk.round()

    assert "the list of open titles was left out: it seems to hold a secret" in found["problems"]
    [saw] = desk.reader_saw()
    assert LOOKS_PRIVATE not in json.dumps(saw)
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
    hidden = {"repository": {"visibility": "PRIVATE", "nameWithOwner": "owner/closed"}, "updatedAt": JUST_NOW}
    cited = "https://github.com/owner/closed/issues/3#issuecomment-31"
    naming = {"source": item(8, title="Names it in private", **hidden)}
    decision = "https://github.com/cbusillo/direction/issues/3#issuecomment-34"
    asked = item(1, body=f"See #7, {cited}, {decision} and Q1234.", timelineItems={"nodes": [naming]})
    desk.has(asked, item(7, title="Named and private", **hidden), n1=answer("keep"))
    desk.world |= {"comments": {"31": "A private word.", "34": "A decision."}, "private": ["owner/closed", "cbusillo/direction"]}
    desk.round()

    thread = desk.reader_saw()[0]["files"]["items/1.md"]
    assert "A private word." not in thread
    assert "A decision." not in thread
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


def for_look(desk: Desk) -> dict[str, Any]:
    return json.loads(desk.runs("read", "launchplane", "--for-look").stdout)


@pytest.mark.parametrize(
    "said",
    [
        ASKS_CHRIS,
        "**Next action:** bring findings 9 and 14 to Chris for his decisions.",
        "- **Telling the Client:** waits for the Director to name that Client.",
        "- **Chris's to decide.** Nothing is built.",
    ],
)
def test_an_item_that_says_it_waits_for_chris_with_no_question_to_him_is_listed_as_its_own_kind(
    desk: Desk, launchplane: Launchplane, said: str
) -> None:
    launchplane.asks("Which color?")
    desk.has(item(1, body=said), item(2, comments={"nodes": [{"body": said}]}), n1=answer("keep"), n2=answer("keep"))
    desk.round()

    listed = [line for line in desk.runs("read", "launchplane").stdout.splitlines() if line.startswith("#")]
    assert listed == [f"#{number} {NOBODY_ASKED}, since {TODAY}: Wanted {number}" for number in (1, 2)]
    assert for_look(desk)["nobody_asked"] == len(listed)


@pytest.mark.parametrize(
    "said",
    [
        "The bot waits for the Director at most twice.",
        "When the session waits for Chris in the terminal, a message says so.",
        "Next action: check that Launchplane asks Chris about each live server.",
        "> Next action: ask Chris for a name.",
        '<!-- wait: "waits for Chris to answer" -->',
        "Ask Chris whether he likes it, once it is built.",
    ],
)
def test_text_that_only_describes_a_wait_for_chris_is_not_taken_for_one(desk: Desk, said: str) -> None:
    desk.has(item(1, body=said), n1=answer("keep"))

    assert verdicts(desk.round()) == {1: "keep"}


@pytest.mark.parametrize("waiting_on", ["you", "seat"])
@pytest.mark.parametrize("which", ["question-names-item", "item-names-question"])
def test_an_item_an_open_question_of_any_seat_belongs_to_is_not_listed(
    desk: Desk, launchplane: Launchplane, which: str, waiting_on: str
) -> None:
    names_it = which == "question-names-item"
    number = launchplane.asks("Who is first?", checked=f"https://github.com/{REPOSITORY}/issues/1" if names_it else "")
    launchplane.rows[number] |= {"mine": False, "waiting_on": waiting_on}
    desk.has(item(1, body=ASKS_CHRIS if names_it else f"{ASKS_CHRIS} See Q{number}."), n1=answer("keep"))
    desk.round()

    assert for_look(desk)["nobody_asked"] == 0
    launchplane.rows[number]["waiting_on"] = "answered"
    assert for_look(desk)["nobody_asked"] == 1


def test_the_rounds_own_question_about_a_silent_seat_does_not_count_as_asking_chris_what_an_item_waits_for(
    desk: Desk, launchplane: Launchplane
) -> None:
    link = f"https://github.com/{REPOSITORY}/issues/1"
    launchplane.asks("Should the Launchplane seat be told to answer?", checked=link, step="The stranger's daily round")
    desk.has(item(1, body=ASKS_CHRIS), n1=answer("keep"))
    desk.round()

    assert for_look(desk)["nobody_asked"] == 1


def test_when_launchplane_does_not_answer_nobody_is_said_to_have_forgotten_to_ask(desk: Desk, launchplane: Launchplane) -> None:
    desk.has(item(1, body=ASKS_CHRIS), n1=answer("keep"))
    desk.round()
    launchplane.refuses_with = (503, {})

    found = for_look(desk)

    assert found["nobody_asked"] == 0
    assert "whether he was asked is unknown" in found["problems"][0]


def test_a_round_older_than_a_day_is_late_and_one_from_this_morning_is_not(desk: Desk) -> None:
    desk.saves([], hours_ago=24)
    assert for_look(desk)["late"] == ""

    desk.saves([], hours_ago=26)
    assert "no round was saved since" in for_look(desk)["late"]
    assert "LATE: no round was saved since" in desk.runs("read", "launchplane").stdout


def test_a_failed_round_does_not_take_what_still_waits_off_the_seats_list(desk: Desk) -> None:
    desk.has(item(1))
    desk.has_waited(n1=1)
    desk.saved(TODAY).rename(desk.saved(YESTERDAY))
    desk.saves([], problems=("the reader hit its limit",))

    assert for_look(desk)["since"] == [days_ago(1)]


def test_three_days_without_an_answer_are_one_question_about_the_seat_and_two_days_are_none(
    desk: Desk, launchplane: Launchplane
) -> None:
    desk.has(item(1), item(2))
    desk.has_waited(n1=2, n2=2)
    assert desk.runs("silence", "launchplane").returncode == 0
    assert launchplane.rows == {}

    desk.has_waited(n1=4, n2=3)
    desk.runs("silence", "launchplane")
    desk.runs("silence", "launchplane")

    [asked] = launchplane.rows.values()
    assert asked["subject"] == "Should the Launchplane seat be told to answer why its old items are still open?"
    assert "2 open items wait" in asked["why"]


@pytest.mark.parametrize("ended", ["answered", "withdrawn"])
def test_chris_is_not_asked_again_while_what_he_was_asked_about_still_waits(
    desk: Desk, launchplane: Launchplane, ended: str
) -> None:
    desk.has(item(1), item(2))
    desk.has_waited(n1=3)
    desk.runs("silence", "launchplane")
    launchplane.rows[14]["waiting_on"] = ended

    desk.has_waited(n1=3, n2=3)
    desk.runs("silence", "launchplane")

    assert list(launchplane.rows) == [14]


def test_the_question_is_taken_back_once_the_seat_answered_and_a_new_silence_is_a_new_one(
    desk: Desk, launchplane: Launchplane
) -> None:
    desk.has(item(1), item(2))
    desk.has_waited(n1=3)
    desk.runs("silence", "launchplane")
    desk.world["items"] = [item(1, updatedAt=JUST_NOW), item(2)]
    desk.runs("silence", "launchplane")
    assert launchplane.rows[14]["waiting_on"] == "withdrawn"

    launchplane.rows[14]["create_date"] = f"{datetime.now(UTC) - timedelta(days=9):%Y-%m-%d %H:%M:%S}"
    desk.has_waited(n2=3)
    desk.runs("silence", "launchplane")
    assert launchplane.rows[15]["waiting_on"] == "you"


def test_a_gone_item_no_longer_waits_for_the_seats_answer(desk: Desk) -> None:
    desk.has(item(2))
    desk.has_waited(n1=10, n2=3)

    assert for_look(desk)["since"] == [days_ago(3)]


@pytest.mark.parametrize(
    ("trouble", "said"),
    [({"missing_item_error": "FORBIDDEN"}, "FORBIDDEN"), ({"lost_repository": True}, "Could not resolve to a Repository")],
    ids=["item-not-shown", "repository-not-shown"],
)
def test_an_incomplete_github_answer_cannot_end_a_silence(
    desk: Desk, launchplane: Launchplane, trouble: dict[str, Any], said: str
) -> None:
    desk.has(item(1), item(2))
    desk.has_waited(n1=4, n2=2)
    assert desk.runs("silence", "launchplane").returncode == 0
    desk.has(item(2))
    desk.world |= trouble

    result = desk.runs("silence", "launchplane")

    assert result.returncode == 1
    assert f"GitHub did not say what the named items are: {said}" in result.stdout
    assert launchplane.rows[14]["waiting_on"] == "you"


def test_a_failed_round_is_not_taken_for_the_seats_answer(desk: Desk, launchplane: Launchplane) -> None:
    desk.has(item(1))
    desk.has_waited(n1=4)
    desk.saved(TODAY).rename(desk.saved(YESTERDAY))
    desk.runs("silence", "launchplane")
    desk.saves([], problems=("the reader hit its limit",))
    desk.runs("silence", "launchplane")

    assert launchplane.rows[14]["waiting_on"] == "you"


def test_what_chris_wrote_on_the_question_is_not_thrown_away_when_the_seat_answers(desk: Desk, launchplane: Launchplane) -> None:
    desk.has(item(1))
    desk.has_waited(n1=3)
    desk.runs("silence", "launchplane")
    launchplane.chris_writes(14, "Is that seat even open?")
    desk.world["items"] = [item(1, updatedAt=JUST_NOW)]

    assert "replies to him" in desk.runs("silence", "launchplane").stdout
    assert launchplane.rows[14]["waiting_on"] == "seat"


def test_the_silent_seat_itself_never_asks_chris_about_its_own_silence(desk: Desk, launchplane: Launchplane) -> None:
    desk.has(item(1))
    desk.has_waited(n1=3)
    desk.seat_is_in(REPOSITORY)

    assert desk.runs("silence", "launchplane").returncode == 1
    assert launchplane.rows == {}


def test_a_question_that_could_not_be_filed_is_a_problem_the_seat_sees_until_it_is(desk: Desk, launchplane: Launchplane) -> None:
    desk.has(item(1))
    desk.has_waited(n1=3)
    launchplane.refuses_with = (503, {})
    assert desk.runs("silence", "launchplane").returncode == 1
    assert "Chris could not be asked" in for_look(desk)["problems"][0]

    launchplane.refuses_with = None
    desk.runs("silence", "launchplane")
    assert for_look(desk)["problems"] == []


def private(number: int, repository: str, **changed: object) -> dict[str, Any]:
    return item(number, repository={"visibility": "PRIVATE", "nameWithOwner": repository}, updatedAt=JUST_NOW) | changed


@needs_tmux
def test_our_own_reader_gets_its_products_private_text_and_cited_decisions_but_nothing_of_another_product(desk: Desk) -> None:
    comments = {"cbusillo/direction": 31, CELL_MECHANIC: 32, "owner/closed": 33}
    cited = " ".join(f"https://github.com/{name}/issues/3#issuecomment-{number}" for name, number in comments.items())
    naming = {
        "nodes": [{"source": private(number, name, title=f"Named by {name}")} for number, name in ((8, OPW), (9, CELL_MECHANIC))]
    }
    asked = private(1, OPW, body=f"See #6, #7 and {cited}", updatedAt=LONG_AGO, timelineItems=naming)
    desk.has(asked, private(6, OPW, title="OPW's own"), private(7, CELL_MECHANIC, title="The other's"), n1=answer("keep"))
    desk.world |= {
        "private": [OPW, *comments],
        "comments": {"31": "A decision.", "32": "The other's word.", "33": "Another private word."},
    }
    desk.has_codex()

    assert verdicts(desk.opw_round()) == {1: "keep"}
    thread = desk.reader_saw()[0]["files"]["items/1.md"]
    assert all(text in thread for text in ("OPW's own", f"Named by {OPW}", "A decision."))
    assert not any(
        text in thread for text in ("The other's", f"Named by {CELL_MECHANIC}", "The other's word.", "Another private word.")
    )


@needs_tmux
def test_our_own_reader_can_only_read_its_folder_and_leaves_no_session_behind(desk: Desk) -> None:
    desk.has(private(1, OPW, updatedAt=LONG_AGO), n1=answer("close: done"))
    desk.world["private"] = [OPW]
    desk.has_codex()

    assert desk.opw_round()["reader"] == "codex"
    config = tomllib.loads(desk.reader_saw()[0]["config"])
    reader = config["permissions"][config["default_permissions"]]
    assert {name for name, access in reader["filesystem"].items() if access != "deny"} == {
        ":minimal",
        ":workspace_roots",
        str(desk.tools / "installed-codex"),
    }
    assert "write" not in reader["filesystem"].values()
    assert desk.reader_saw()[0]["program"] == str(desk.tools / "installed-codex")
    assert reader["network"] == {"enabled": False}
    assert config["shell_environment_policy"] == {"inherit": "none", "set": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}}
    assert "sandbox_mode" not in config
    assert list((desk.folder / ".local/state/agent-catalog/stranger-readers").iterdir()) == []


@needs_tmux
@pytest.mark.parametrize(("problem", "said"), [("usage limit reached", "without an answer"), ("", "not in the form asked for")])
def test_our_own_reader_without_a_whole_answer_is_a_named_problem(desk: Desk, problem: str, said: str) -> None:
    desk.has(private(1, OPW, updatedAt=LONG_AGO))
    desk.world |= {"private": [OPW], "reader_problem": problem}
    desk.has_codex()

    assert said in desk.opw_round()["problems"][0]


def test_when_no_codex_account_can_be_chosen_the_round_says_so_and_sends_nothing(desk: Desk) -> None:
    desk.has(private(1, OPW, updatedAt=LONG_AGO))
    desk.world["private"] = [OPW]

    assert "no answer for 1" in desk.opw_round()["problems"][0]
    assert desk.reader_saw() == []

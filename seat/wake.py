# ruff: noqa: INP001 (start.py loads this module from its own folder, which is not a package)
import contextlib
import fcntl
import os
import shlex
import subprocess
import time
import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from launch import ROOT, SKILLS, WATCH, UnavailableError, UnknownError, need_of, say, seat_that_starts, waited_for

CHECK_INTERVAL: Final = 30 * 60
POLL_SECONDS: Final = 15
LONGEST_PAUSE: Final = 300
LOOK: Final = SKILLS / "launch" / "scripts" / "look.py"
WAKE_PREFIX: Final = "seat-wake-"
type Request = Callable[[str, dict[str, Any]], dict[str, Any]]


def needs_attention(seat: str | None) -> dict[str, str]:
    root = Path(os.environ[ROOT])
    if not seat or not root.is_dir():
        return {}
    builders, problems = waited_for(root, [], seat)
    needs = {"unreadable session record": "unknown"} if problems else {}
    for builder in builders:
        try:
            state = need_of(builder).partition(":")[0]
        except UnknownError:
            state = "unknown"
        if state != "running":
            needs[f"{builder['name']} ({builder.get('pid') or 'unconfirmed'})"] = state
    return needs


def check_prompt() -> str:
    skill = (SKILLS / "supervise" / "SKILL.md").read_text()
    return next(line[2:] for line in skill.splitlines() if line.startswith("> Half-hour check.")).replace(
        "LOOK", shlex.quote(str(LOOK))
    )


def last_used(request: Request, thread: dict[str, Any]) -> int:
    created = uuid.UUID(thread["id"]).time
    cursor = None
    while thread["preview"]:
        page = request("thread/turns/list", {"threadId": thread["id"], "cursor": cursor})
        for turn in page["data"]:
            typed = [item for item in turn["items"] if item["type"] == "userMessage"]
            if typed and not (typed[0].get("clientId") or "").startswith(WAKE_PREFIX):
                return max(created, typed[0].get("startedAtMs") or (turn["startedAt"] or 0) * 1000)
        if not (cursor := page.get("nextCursor")):
            break
    return created


def loaded_conversations(request: Request) -> list[dict[str, Any]]:
    loaded = request("thread/loaded/list", {})
    threads = [request("thread/read", {"threadId": thread_id})["thread"] for thread_id in loaded["data"]]
    users = [
        thread for thread in threads if not thread["ephemeral"] and not thread["parentThreadId"] and thread["threadSource"] == "user"
    ]
    if not users or loaded.get("nextCursor"):
        problem = "Codex does not identify one visible conversation. Reopen this seat with --resume"
        raise UnavailableError(problem)
    return users


def idle_thread(request: Request, users: list[dict[str, Any]]) -> dict[str, Any] | None:
    thread = users[0] if len(users) == 1 else max(users, key=lambda user: last_used(request, user))
    if thread["status"]["type"] not in {"idle", "systemError"}:
        return None
    info = {"threadId": thread["id"]}
    if request("thread/queue/list", info)["data"]:
        return None
    return thread


def last_turns(request: Request, thread: str) -> list[dict[str, Any]]:
    return request("thread/turns/list", {"threadId": thread, "limit": 5})["data"]


def turns_left_by(request: Request, unloaded_thread: str) -> list[dict[str, Any]]:
    try:
        return last_turns(request, unloaded_thread)
    except UnavailableError:
        return []


def out_of_room(turn: dict[str, Any]) -> bool:
    error = turn.get("error")
    code = error.get("codexErrorInfo") if error else None
    return isinstance(code, str) and (code in {"usageLimitExceeded", "sessionBudgetExceeded"} or code.endswith("SpendLimitExceeded"))


@dataclass
class Wake:
    thread: str
    message: str
    needs: dict[str, str]
    check: bool


@dataclass
class Watcher:
    seen: dict[str, str]
    due: float
    pending: Wake | None = None
    retried: bool = False

    def finish(self, turns: list[dict[str, Any]]) -> None:
        wake = self.pending
        if not wake:
            return
        delivered = next((turn for turn in turns if any(item.get("clientId") == wake.message for item in turn["items"])), None)
        self.pending = None
        if delivered and delivered["status"] == "failed" and not self.retried:
            self.retried = True
            problem = "the wake turn failed. Retrying after a pause"
            raise UnavailableError(problem)
        self.retried = False
        self.seen = wake.needs
        if wake.check:
            self.due = time.monotonic() + CHECK_INTERVAL
        if not delivered or delivered["status"] not in {"completed", "interrupted"}:
            problem = "the wake turn did not confirm completion. Run look.py to check the work"
            raise UnavailableError(problem)

    def poll(self, needs: dict[str, str], request: Request, session: subprocess.Popen[bytes]) -> None:
        changed = [f"{key} {state}" for key, state in needs.items() if self.seen.get(key) != state]
        if not self.pending and not changed and time.monotonic() < self.due:
            self.seen = needs
            return
        users = loaded_conversations(request)
        if self.pending:
            woken = self.pending.thread
            users = [user for user in users if user["id"] == woken]
            if not users:
                self.finish(turns_left_by(request, woken))
                return
        thread = idle_thread(request, users)
        if not thread or session.poll() is not None:
            return
        info = {"threadId": thread["id"]}
        if self.pending or thread["status"]["type"] == "systemError":
            turns = last_turns(request, thread["id"])
            if turns and out_of_room(turns[0]):
                problem = "Codex reported a limit. Automatic turns are paused until a new turn succeeds"
                raise UnavailableError(problem)
            if self.pending:
                self.finish(turns)
                return
        prompt = (
            ("Builder update: " + ", ".join(changed) + ". Load supervise, check status and act on this seat's work only.")
            if changed
            else check_prompt()
        )
        message = WAKE_PREFIX + str(uuid.uuid4())
        self.pending = Wake(thread["id"], message, needs, not changed)
        request("thread/queue/add", info | {"clientUserMessageId": message, "input": [{"type": "text", "text": prompt}]})


@contextlib.contextmanager
def locked_while_watching(file: Path) -> Generator[None]:
    with file.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


def watch(session: subprocess.Popen[bytes], request: Request, warning: Path) -> None:
    seat = seat_that_starts()
    watcher = Watcher(needs_attention(seat), time.monotonic() + CHECK_INTERVAL)
    with locked_while_watching(Path(os.environ[WATCH])) if seat else contextlib.nullcontext():
        keep_watching(watcher, seat, session, request, warning)


def keep_watching(watcher: Watcher, seat: str | None, session: subprocess.Popen[bytes], request: Request, warning: Path) -> None:
    pause = POLL_SECONDS
    report = ""
    while True:
        try:
            session.wait(timeout=pause)
        except subprocess.TimeoutExpired:
            pass
        else:
            if report:
                say(report)
            return
        try:
            pending = watcher.pending
            watcher.poll(needs_attention(seat), request, session)
            pause = POLL_SECONDS
            if pending is not watcher.pending:
                warning.unlink(missing_ok=True)
        except (UnavailableError, OSError, KeyError) as error:
            pause = min(2 * pause, LONGEST_PAUSE)
            report = f"Automatic wake failed. Check the builders with look.py. {error}"
            with contextlib.suppress(OSError):
                warning.write_text(report)

# ruff: noqa: INP001 (worktree.py loads this module from its own folder, which is not a package)
import contextlib
import os
import random
import stat
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Final

EVIDENCE: Final = "AGENT_EVIDENCE_ROOT"
KEEP: Final = "AGENT_KEEP_ROOT"
SESSIONS: Final = "AGENT_SESSION_ROOT"
OLD: Final = "old-evidence"
DELETING: Final = "deleting"
FINDER_FILE: Final = ".DS_Store"
QUIET_DAYS: Final = 21
WAITING_DAYS: Final = 7
SECONDS_A_DAY: Final = 24 * 60 * 60
CLEARING_SECONDS: Final = 10


class OutOfTimeError(Exception):
    pass


type Identity = tuple[int, int]


@dataclass
class Clearing:
    root: Path
    day: date
    now: float
    device: int
    deadline: float
    moved: list[str] = field(default_factory=list[str])
    deleted: list[str] = field(default_factory=list[str])
    left: list[str] = field(default_factory=list[str])

    @property
    def old(self) -> Path:
        return self.root.parent / OLD

    @property
    def moved_to(self) -> Path:
        return self.old / str(self.day)


def absolute_folder(variable: str) -> Path:
    value = os.environ.get(variable, "")
    if not Path(value).is_absolute():
        message = f"{variable} is not set to an absolute folder"
        raise NotADirectoryError(message)
    return Path(value).resolve()


def require_time(clearing: Clearing) -> None:
    if time.monotonic() > clearing.deadline:
        raise OutOfTimeError


def folders_in(parent: Path) -> list[Path]:
    with os.scandir(parent) as entries:
        return [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]


def entries_but_links(clearing: Clearing, folders: list[Path]) -> list[Path]:
    found: list[Path] = []
    for folder in folders:
        try:
            found += [entry for entry in folder.iterdir() if not entry.is_symlink()]
        except FileNotFoundError:
            continue
        except OSError as error:
            clearing.left.append(str(error))
    return found


def identity(path: Path) -> Identity | None:
    try:
        status = path.lstat()
    except OSError:
        return None
    return status.st_dev, status.st_ino


def protect(folders: list[Path]) -> Callable[[Path], bool]:
    roots = {identity(folder) for folder in folders} - {None}
    holding_them = roots | {identity(parent) for folder in folders for parent in folder.parents}

    @cache
    def is_outside(folder: Path) -> bool:
        return all(identity(part) not in roots for part in (folder, *folder.parents))

    def can_clear(item: Path) -> bool:
        return is_outside(item.parent) and identity(item) not in holding_them

    return can_clear


def is_quiet_for(clearing: Clearing, days: int, item: Path) -> bool:
    waiting = deque([str(item)])
    while waiting:
        require_time(clearing)
        path = waiting.popleft()
        with contextlib.suppress(PermissionError):
            status = os.lstat(path)
            if status.st_ctime > clearing.now - days * SECONDS_A_DAY or status.st_dev != clearing.device:
                return False
            if stat.S_ISDIR(status.st_mode):
                waiting.extend(f"{path}/{name}" for name in os.listdir(path))  # noqa: PTH208 a Path for each of a folder's many files is slower
    return True


def own_folder(path: Path) -> Path:
    with contextlib.suppress(FileExistsError):
        path.mkdir()
    if path.is_symlink() or not path.is_dir():
        message = f"{path} is a link or a file, not a folder"
        raise NotADirectoryError(message)
    return path


def move_if_quiet(clearing: Clearing, item: Path) -> None:
    if not is_quiet_for(clearing, QUIET_DAYS, item):
        return
    destination = own_folder(own_folder(own_folder(clearing.old) / clearing.moved_to.name) / item.parent.name) / item.name
    if os.path.lexists(destination) and os.path.lexists(item):
        message = f"{destination} is already there, so {item} stays"
        raise FileExistsError(message)
    item.rename(destination)
    clearing.moved.append(f"{item.parent.name}/{item.name}")


def delete(clearing: Clearing, path: Path) -> None:
    require_time(clearing)
    with contextlib.suppress(FileNotFoundError):
        if path.is_symlink() or not path.is_dir():
            path.unlink()
            return
        path.chmod(stat.S_IRWXU)
        for entry in list(path.iterdir()):
            delete(clearing, entry)
        path.rmdir()


def delete_if_quiet(clearing: Clearing, item: Path) -> None:
    if not is_quiet_for(clearing, WAITING_DAYS, item):
        return
    claimed = own_folder(clearing.old / DELETING) / uuid.uuid4().hex
    item.rename(claimed)
    clearing.deleted.append(f"{item.parent.name}/{item.name}")
    delete(clearing, claimed)


def is_day_that_waited(clearing: Clearing, folder: Path) -> bool:
    try:
        day = date.fromisoformat(folder.name)
    except ValueError:
        return False
    return str(day) == folder.name and day <= clearing.day - timedelta(days=WAITING_DAYS)


def remove_empty(folders: list[Path]) -> None:
    for folder in folders:
        with contextlib.suppress(OSError):
            if [entry.name for entry in folder.iterdir()] == [FINDER_FILE]:
                (folder / FINDER_FILE).unlink()
            folder.rmdir()


type Step = tuple[Callable[[Clearing, Path], None], Path]


def so_that_a_large_one_never_blocks_the_same_others(steps: list[Step]) -> list[Step]:
    return random.sample(steps, len(steps))


def clear(clearing: Clearing, protected: list[Path]) -> None:
    can_clear = protect(protected)
    in_old = folders_in(clearing.old) if clearing.old.is_dir() and not clearing.old.is_symlink() else []
    days = [folder for folder in in_old if is_day_that_waited(clearing, folder)]
    waited = [repository for day in days for repository in folders_in(day)]
    half_deleted = entries_but_links(clearing, [folder for folder in in_old if folder.name == DELETING])
    steps: list[Step] = [
        *((delete, item) for item in half_deleted),
        *((delete_if_quiet, item) for item in entries_but_links(clearing, waited)),
        *((move_if_quiet, item) for item in entries_but_links(clearing, folders_in(clearing.root))),
    ]
    for step, item in so_that_a_large_one_never_blocks_the_same_others(steps):
        if not can_clear(item):
            continue
        try:
            step(clearing, item)
        except FileNotFoundError:
            continue
        except OSError as error:
            clearing.left.append(str(error))
    remove_empty(list(filter(can_clear, [*waited, *days])))


def clear_old_evidence() -> Clearing | None:
    if not os.environ.get(EVIDENCE):
        return None
    root, sessions = absolute_folder(EVIDENCE), absolute_folder(SESSIONS)
    protected = [sessions]
    if os.environ.get(KEEP):
        protected.append(absolute_folder(KEEP))
    now = time.time()
    clearing = Clearing(
        root, datetime.fromtimestamp(now, UTC).astimezone().date(), now, root.stat().st_dev, time.monotonic() + CLEARING_SECONDS
    )
    try:
        clear(clearing, protected)
    except OutOfTimeError:
        clearing.left.append(f"it stopped after {CLEARING_SECONDS} seconds")
    return clearing

import errno
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import evidence
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "worktree" / "scripts"
DAY = 24 * 60 * 60
WRITTEN = 20
FOLDERS = 150


def today() -> date:
    return datetime.fromtimestamp(time.time(), UTC).astimezone().date()


def clears() -> evidence.Clearing:
    done = evidence.clear_old_evidence()
    assert done is not None
    return done


@dataclass
class Machine:
    root: Path
    sessions: Path
    days_ahead: float = 0

    def makes(self, name: str, text: str = "measured\n") -> Path:
        item = self.root / name
        item.mkdir(parents=True)
        (item / "log.txt").write_text(text)
        return item

    def waits(self, days: float) -> None:
        self.days_ahead += days

    def old(self, name: str) -> Path:
        return self.root.parent / "old-evidence" / str(today()) / name


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    root = tmp_path / "evidence"
    made = Machine(root, root / "catalog" / "sessions")
    made.sessions.mkdir(parents=True)
    (made.sessions / "builder.json").write_text("{}")
    monkeypatch.setenv("AGENT_EVIDENCE_ROOT", str(root))
    monkeypatch.setenv("AGENT_SESSION_ROOT", str(made.sessions))
    monkeypatch.delenv("AGENT_KEEP_ROOT", raising=False)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + made.days_ahead * DAY)
    return made


def everything_under(folder: Path) -> set[str]:
    return {str(path.relative_to(folder)) for path in folder.rglob("*")}


def test_a_clock_that_jumps_ahead_deletes_nothing_that_was_not_already_moved_aside(machine: Machine) -> None:
    task = machine.makes("shop/fix")
    machine.waits(3650)

    done = clears()

    assert (done.moved, done.deleted) == (["shop/fix"], [])
    assert (machine.old("shop/fix") / "log.txt").read_text() == "measured\n"
    assert not task.exists()


def test_a_clock_that_jumps_back_neither_moves_nor_deletes(machine: Machine) -> None:
    machine.makes("shop/fix")
    machine.waits(30)
    clears()
    aside = machine.old("shop/fix")
    machine.makes("shop/other")
    machine.waits(-3650)

    done = clears()

    assert (done.moved, done.deleted) == ([], [])
    assert aside.is_dir()


def test_what_someone_puts_in_a_day_folder_long_past_still_gets_its_seven_days(machine: Machine) -> None:
    placed = machine.makes("../old-evidence/2020-01-01/shop/fix")

    early = clears().deleted
    kept = placed.is_dir()
    machine.waits(8)
    late = clears().deleted

    assert (early, kept, late) == ([], True, ["shop/fix"])
    assert not placed.exists()


@pytest.mark.parametrize("name", ["notes", "20200101", "2020-W01-1", "2020-01-32"])
def test_a_folder_in_old_evidence_that_is_not_named_for_a_day_is_never_deleted(machine: Machine, name: str) -> None:
    placed = machine.makes(f"../old-evidence/{name}/shop/fix")
    machine.waits(3650)

    assert clears().deleted == []
    assert (placed / "log.txt").is_file()


def test_a_missing_disk_gets_no_folder_in_its_place(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = machine.root.parent / "unmounted" / "evidence"
    monkeypatch.setenv("AGENT_EVIDENCE_ROOT", str(missing))

    with pytest.raises(FileNotFoundError):
        clears()
    assert not missing.parent.exists()


def test_what_a_program_still_writes_to_after_the_move_is_not_deleted_until_it_is_quiet_for_seven_days(machine: Machine) -> None:
    log = machine.makes("shop/fix") / "deep"
    log.mkdir()
    with (log / "server.log").open("w") as server:
        machine.waits(22)
        clears()
        aside = machine.old("shop/fix")
        machine.waits(-22)
        time.sleep(0.01)
        server.write("still running\n")
        server.flush()
    written = (aside / "deep" / "server.log").stat().st_ctime
    os.utime(aside)
    clearing = evidence.Clearing(machine.root, today(), written + 7 * DAY - 1, aside.stat().st_dev, time.monotonic() + 60)

    evidence.delete_if_quiet(clearing, aside)
    kept = aside.is_dir()
    clearing.now += 3600
    evidence.delete_if_quiet(clearing, aside)

    assert kept
    assert not aside.exists()


def looks_years_old(item: Path) -> None:
    for path in (*item.rglob("*"), item):
        os.utime(path, (0, 0))


def test_one_new_file_deep_inside_keeps_the_whole_folder_and_a_copied_old_date_does_not_make_it_old(machine: Machine) -> None:
    deep = machine.makes("shop/fix") / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "copied.txt").write_text("copied today with its old date\n")
    looks_years_old(machine.root / "shop/fix")

    assert clears().moved == []


def test_a_disk_mounted_inside_a_folder_is_neither_moved_nor_deleted_with_it(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = machine.makes("shop/fix")
    waiting = machine.makes("../old-evidence/2020-01-01/shop/older")
    for folder in (item, waiting):
        (folder / "disk").mkdir()
    real = os.lstat

    def another_device(path: str) -> os.stat_result:
        status = real(path)
        if not str(path).endswith("/disk"):
            return status
        return os.stat_result((*status[:2], status.st_dev + 1, *status[3:]), {"st_ctime": status.st_ctime})

    monkeypatch.setattr(os, "lstat", another_device)
    machine.waits(30)
    done = clears()

    assert (done.moved, done.deleted) == ([], [])
    assert item.is_dir()
    assert waiting.is_dir()


@pytest.mark.parametrize("place", ["catalog/sessions", "sessions", "catalog/deep/sessions", "."])
def test_the_launchers_live_records_never_move_wherever_their_folder_is(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    sessions = machine.root / place
    (sessions / "run-1").mkdir(parents=True)
    (sessions / "run-1" / "log.txt").write_text("live\n")
    monkeypatch.setenv("AGENT_SESSION_ROOT", str(sessions))
    machine.waits(3650)

    clears()

    assert (sessions / "run-1" / "log.txt").is_file()


@pytest.mark.parametrize(
    "place",
    ["shop/keep", "shop/keep/deep", "keep", ".", "../old-evidence/2020-01-01/shop/keep", "../old-evidence/deleting/keep"],
)
def test_clearing_leaves_the_keep_folder_and_its_files_in_place(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    keep = (machine.root / place).resolve()
    machine.makes(f"{place}/saved")
    monkeypatch.setenv("AGENT_KEEP_ROOT", str(keep))
    machine.waits(30)

    clears()

    assert (keep / "saved" / "log.txt").read_text() == "measured\n"


@pytest.mark.parametrize("place", ["shop/fix", "../old-evidence/2020-01-01/shop/fix"])
def test_a_folder_it_cannot_look_into_stays_and_is_named_since_a_program_may_still_write_there(machine: Machine, place: str) -> None:
    closed = machine.makes(place) / "closed"
    closed.mkdir()
    closed.chmod(0)
    machine.waits(60)
    try:
        cleared = clears()
    finally:
        closed.chmod(0o700)

    assert (cleared.moved, cleared.deleted) == ([], [])
    assert "closed" in cleared.left[0]


def test_nothing_moves_when_nobody_says_where_the_live_records_are(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_SESSION_ROOT")
    machine.waits(30)

    with pytest.raises(NotADirectoryError, match="AGENT_SESSION_ROOT is not set"):
        clears()
    assert machine.sessions.is_dir()


def test_links_stay_and_what_they_lead_to_is_untouched_by_a_move_and_a_deletion(machine: Machine) -> None:
    outside = machine.root.parent / "outside"
    (outside / "task").mkdir(parents=True)
    (outside / "task" / "only-copy.txt").write_text("precious\n")
    item = machine.makes("shop/fix")
    (item / "link").symlink_to(outside, target_is_directory=True)
    (machine.root / "shop" / "linked-task").symlink_to(outside / "task", target_is_directory=True)
    (machine.root / "linked-repository").symlink_to(outside, target_is_directory=True)
    waiting = machine.root.parent / "old-evidence" / "2020-01-01"
    waiting.mkdir(parents=True)
    (waiting / "linked").symlink_to(outside, target_is_directory=True)
    (machine.root.parent / "old-evidence" / "2020-01-02").symlink_to(outside, target_is_directory=True)

    machine.waits(30)
    moved = clears().moved
    machine.waits(30)
    deleted = clears().deleted

    assert (moved, deleted) == (["shop/fix"], ["shop/fix"])
    assert everything_under(outside) == {"task", "task/only-copy.txt"}
    assert (machine.root / "shop" / "linked-task").is_symlink()


@pytest.mark.parametrize("planted", ["old-evidence", "old-evidence/DAY", "old-evidence/DAY/shop"])
def test_a_link_in_place_of_a_folder_it_moves_to_takes_nothing_out_of_the_evidence_root(machine: Machine, planted: str) -> None:
    outside = machine.root.parent / "outside"
    outside.mkdir()
    item = machine.makes("shop/fix")
    machine.waits(30)
    link = machine.root.parent / planted.replace("DAY", str(today()))
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)

    done = clears()

    assert done.moved == []
    assert "is a link or a file" in done.left[0]
    assert item.is_dir()
    assert everything_under(outside) == set()


def test_a_file_already_at_the_destination_is_never_overwritten(machine: Machine) -> None:
    (machine.root / "shop").mkdir()
    loose = machine.root / "shop" / "notes.txt"
    loose.write_text("new\n")
    machine.waits(30)
    there = machine.old("shop/notes.txt")
    there.parent.mkdir(parents=True)
    there.write_text("earlier\n")

    done = clears()

    assert "is already there" in done.left[0]
    assert (loose.read_text(), there.read_text()) == ("new\n", "earlier\n")


def test_quiet_folders_and_loose_files_move_after_21_days_and_are_deleted_7_days_later(machine: Machine) -> None:
    machine.makes("shop/fix")
    (machine.root / "shop" / "notes.txt").write_text("loose\n")
    (machine.root / "top.txt").write_text("not at that depth\n")

    machine.waits(20.9)
    early = clears().moved
    machine.waits(0.2)
    moved = clears()
    aside = moved.moved_to
    twice = clears()

    assert early == []
    assert sorted(moved.moved) == ["shop/fix", "shop/notes.txt"]
    assert everything_under(aside) == {"shop", "shop/fix", "shop/fix/log.txt", "shop/notes.txt"}
    assert (twice.moved, twice.deleted, twice.left) == ([], [], [])

    machine.waits(6)
    assert clears().deleted == []
    machine.waits(1.1)
    assert sorted(clears().deleted) == ["shop/fix", "shop/notes.txt"]
    assert not aside.exists()
    assert everything_under(machine.root.parent / "old-evidence") == {"deleting"}
    assert (machine.root / "top.txt").is_file()


def test_moving_a_task_back_gives_it_21_days_even_when_its_files_are_old(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    aside = machine.makes("../old-evidence/2020-01-01/shop/fix").resolve()
    looks_years_old(aside)
    item = machine.root / "shop" / "fix"
    item.parent.mkdir()
    subprocess.run(["mv", str(aside), str(item)], check=True)  # noqa: S603, S607 mv as a person types it
    old = time.time() - 30 * DAY
    real = os.lstat

    def old_file(path: str) -> os.stat_result:
        status = real(path)
        if Path(path) == item / "log.txt":
            return os.stat_result(status, {"st_ctime": old})
        return status

    monkeypatch.setattr(os, "lstat", old_file)
    machine.waits(20.9)

    assert clears().moved == []
    assert (item / "log.txt").is_file()
    machine.waits(0.2)
    assert clears().moved == ["shop/fix"]


def test_what_time_ran_out_on_is_finished_by_the_next_run_without_waiting_again(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = machine.makes("../old-evidence/2020-01-01/shop/fix")
    for number in range(WRITTEN):
        (item / f"{number}.txt").write_text("x")
    machine.waits(30)
    ticks = iter(range(1000))
    monkeypatch.setattr(evidence, "CLEARING_SECONDS", 35)
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    machine.sessions.joinpath("builder.json").unlink()

    first = clears()
    half = len(everything_under(machine.root.parent / "old-evidence" / "deleting"))
    monkeypatch.setattr(evidence, "CLEARING_SECONDS", 900)
    second = clears()

    assert first.deleted == ["shop/fix"]
    assert first.left == ["it stopped after 35 seconds"]
    assert 0 < half < WRITTEN
    assert second.left == []
    assert everything_under(machine.root.parent / "old-evidence" / "deleting") == set()


def test_a_folder_made_read_only_is_deleted_and_one_that_cannot_be_moved_does_not_stop_the_others(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    sealed = machine.makes("shop/sealed") / "cache"
    sealed.mkdir()
    (sealed / "module.txt").write_text("x")
    sealed.chmod(0o500)
    machine.makes("shop/stuck")
    real = Path.rename

    def refuse_one(path: Path, target: Path) -> Path:
        if path.name == "stuck":
            raise OSError(errno.EPERM, "Operation not permitted", str(path))
        return real(path, target)

    monkeypatch.setattr(Path, "rename", refuse_one)
    machine.waits(30)
    moved = clears()
    machine.waits(8)
    deleted = clears()

    assert (moved.moved, deleted.deleted) == (["shop/sealed"], ["shop/sealed"])
    assert len(moved.left) == 1
    assert "stuck" in moved.left[0]
    assert everything_under(machine.root.parent / "old-evidence" / "deleting") == set()


CLEARS_IN_THE_FUTURE = """
import sys, time
sys.path.insert(0, sys.argv[1])
import evidence
real, ahead = time.time, float(sys.argv[2]) * 86400
time.time = lambda: real() + ahead
sys.stdin.readline()
done = evidence.clear_old_evidence()
print(len(done.moved), len(done.deleted), done.left)
"""


def both_at_once(days: float) -> list[list[str]]:
    command = [sys.executable, "-c", CLEARS_IN_THE_FUTURE, str(SCRIPTS), str(days)]
    runs = [subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(2)]  # noqa: S603 the catalog's own module
    for run in runs:
        assert run.stdin is not None
        run.stdin.write("go\n")
        run.stdin.flush()
    return [run.communicate()[0].strip().split(" ", 2) for run in runs]


def test_two_runs_at_once_move_and_delete_each_folder_once_and_report_no_failure(machine: Machine) -> None:
    for number in range(FOLDERS):
        machine.makes(f"shop/task-{number}", str(number))

    moved = both_at_once(30)
    aside = [path for path in (machine.root.parent / "old-evidence").glob("*/shop/*") if (path / "log.txt").is_file()]
    deleted = both_at_once(40)

    assert sum(int(run[0]) for run in moved) == FOLDERS
    assert len(aside) == FOLDERS
    assert sum(int(run[1]) for run in deleted) == FOLDERS
    assert [run[2] for run in (*moved, *deleted)] == ["[]"] * 4
    assert list((machine.root.parent / "old-evidence" / "deleting").iterdir()) == []


def test_without_an_evidence_root_nothing_happens(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    item = machine.makes("shop/fix")
    monkeypatch.delenv("AGENT_EVIDENCE_ROOT")
    machine.waits(30)

    assert evidence.clear_old_evidence() is None
    assert item.is_dir()


EVERY_STEP: list[Callable[[evidence.Clearing, Path], None]] = [evidence.move_if_quiet, evidence.delete_if_quiet]


@pytest.mark.parametrize("step", EVERY_STEP)
def test_a_folder_put_back_while_a_run_looks_at_it_is_left_whole(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, step: Callable[[evidence.Clearing, Path], None]
) -> None:
    item = machine.makes("../old-evidence/2020-01-01/shop/fix")
    back = machine.root / "back"
    machine.waits(30)

    def put_back_just_after_the_look(*_: object) -> bool:
        item.rename(back)
        return True

    monkeypatch.setattr(evidence, "is_quiet_for", put_back_just_after_the_look)
    clearing = evidence.Clearing(machine.root, today(), time.time(), 0, time.monotonic() + 60)

    with pytest.raises(FileNotFoundError):
        step(clearing, item)
    assert (back / "log.txt").is_file()


def test_a_folder_another_run_moved_first_is_no_failure(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    item = machine.makes("shop/fix")
    machine.waits(30)

    def moved_by_another_run(*_: object) -> bool:
        there = machine.old("shop/fix")
        there.parent.mkdir(parents=True)
        item.rename(there)
        return True

    monkeypatch.setattr(evidence, "is_quiet_for", moved_by_another_run)
    done = clears()

    assert (done.moved, done.left) == ([], [])
    assert (machine.old("shop/fix") / "log.txt").is_file()


def test_a_day_that_a_person_looked_at_in_finder_goes_once_it_is_empty(machine: Machine) -> None:
    waiting = machine.makes("../old-evidence/2020-01-01/shop/fix").resolve()
    day = waiting.parents[1]
    (day / ".DS_Store").write_bytes(b"finder")
    (day / "shop" / ".DS_Store").write_bytes(b"finder")
    machine.waits(30)

    clears()

    assert not day.exists()


def test_old_evidence_lies_beside_the_evidence_folder_where_a_person_looks_for_it(machine: Machine) -> None:
    machine.makes("shop/fix")
    machine.waits(30)

    clears()

    assert {"evidence", "old-evidence"} <= {path.name for path in machine.root.parent.iterdir()}
    assert not (machine.root / "old-evidence").exists()

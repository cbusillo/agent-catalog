# ruff: noqa: INP001 (launch.py, look.py and there.py load this module from their own folder, which is not a package)
import contextlib
import os
import shutil
import tempfile
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from launch import FailedError, UnavailableError, said_by

GIT_SECONDS: Final = 900
A_REPOSITORY_OF_ITS_OWN: Final = "160000 "
SNAPSHOT_AUTHOR: Final = tuple(f"GIT_{who}_{what}=launcher" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL"))
QUIET: Final = ("-c", "core.hooksPath=/dev/null", "-c", "advice.addEmbeddedRepo=false")


def git(folder: Path, *words: str, variables: tuple[str, ...] = (), given: str = "") -> str:
    command = ["/usr/bin/env", *variables, "git", *QUIET, "-C", str(folder), *words]
    try:
        return said_by(f"git {words[0]} in {folder}", command, GIT_SECONDS, given)
    except UnavailableError as error:
        raise FailedError(str(error)) from error


def names(said: str) -> list[str]:
    return [name for name in said.split("\0") if name]


def files_in(folder: Path, tree: str) -> set[str]:
    return set(names(git(folder, "ls-tree", "-r", "-z", "--name-only", "--full-tree", tree)))


def found(folder: Path, revision: str) -> str | None:
    try:
        return git(folder, "rev-parse", "--verify", "--quiet", revision).strip()
    except FailedError:
        return None


@dataclass(frozen=True)
class Listing:
    folder: Path
    index: str
    tree: str

    def git(self, *words: str, given: str = "") -> str:
        return git(self.folder, *words, variables=(self.index,), given=given)

    def become(self, tree: str) -> None:
        new = files_in(self.folder, tree) - files_in(self.folder, self.tree)
        in_the_way = sorted(name for name in new if os.path.lexists(self.folder / name))
        if in_the_way:
            message = f"{self.folder} already has {', '.join(in_the_way[:5])}, which Git ignores there, and it would be overwritten"
            raise FailedError(message)
        self.git("read-tree", "-m", "-u", self.tree, tree)
        self.git("add", "--all")
        if self.git("write-tree").strip() != tree:
            message = f"the files in {self.folder} are not the ones that were sent, perhaps because two names differ only in case"
            raise FailedError(message)

    def committed(self) -> str:
        words = ("commit-tree", self.tree, "-p", "HEAD", "-m", "A builder's files")
        return git(self.folder, *words, variables=SNAPSHOT_AUTHOR).strip()


@contextlib.contextmanager
def listing(folder: Path, known: str | None = None) -> Generator[Listing]:
    with tempfile.TemporaryDirectory() as made:
        copy = Path(made) / "index"
        own = Path(git(folder, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        if own.is_file():
            shutil.copy2(own, copy)
        empty = Listing(folder, f"GIT_INDEX_FILE={copy}", "")
        if known is not None:
            missing = files_in(folder, known) - set(names(empty.git("ls-files", "-z")))
            there = [name for name in missing if (folder / name).is_symlink() or (folder / name).is_file()]
            empty.git("update-index", "--add", "-z", "--stdin", given="".join(f"{name}\0" for name in there))
        empty.git("add", "--all")
        listed = names(empty.git("ls-files", "--stage", "-z"))
        apart = [entry.partition("\t")[2] for entry in listed if entry.startswith(A_REPOSITORY_OF_ITS_OWN)]
        if apart:
            message = f"{folder} holds {', '.join(apart[:5])}, a repository of its own, whose files Git does not list here"
            raise FailedError(message)
        yield Listing(folder, empty.index, empty.git("write-tree").strip())

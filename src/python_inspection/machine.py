import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final


def seatbelt_arguments(writable: Sequence[Path]) -> list[str]:
    def literal(path: Path) -> str:
        return '"' + str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"') + '"'

    allowed = " ".join(f"(subpath {literal(path)})" for path in writable)
    return ["-p", f'(version 1)(allow default)(deny file-write*)(allow file-write* {allowed} (subpath "/dev"))']


def bubblewrap_arguments(writable: Sequence[Path]) -> list[str]:
    # Its own user namespace and no capabilities keep the command out of other processes' view of the files, which
    # /proc/PID/root would open to it, and keep a caller who is root from mounting the files writable again.
    allowed = [word for path in writable for word in ("--bind", str(path.resolve()), str(path.resolve()))]
    return ["--unshare-user", "--cap-drop", "ALL", "--ro-bind", "/", "/", "--dev", "/dev", *allowed, "--"]


@dataclass(frozen=True)
class Machine:
    app: str
    inspector: Path
    product_info: Path
    thread_dump: Path
    # Where the user's own JetBrains settings are, None where the inspector lends PyCharm no license.
    users_jetbrains_config: Path | None
    sandbox: Path
    sandbox_maker: str
    sandbox_arguments: Callable[[Sequence[Path]], list[str]]


MAC: Final = Machine(
    app="PyCharm.app",
    inspector=Path("Contents/bin/inspect.sh"),
    product_info=Path("Contents/Resources/product-info.json"),
    thread_dump=Path("Contents/jbr/Contents/Home/bin/jstack"),
    users_jetbrains_config=Path.home() / "Library" / "Application Support" / "JetBrains",
    sandbox=Path("/usr/bin/sandbox-exec"),
    sandbox_maker="macOS",
    sandbox_arguments=seatbelt_arguments,
)
LINUX: Final = Machine(
    app="PyCharm",
    inspector=Path("bin/inspect.sh"),
    product_info=Path("product-info.json"),
    thread_dump=Path("jbr/bin/jstack"),
    users_jetbrains_config=None,
    sandbox=Path("/usr/bin/bwrap"),
    sandbox_maker="bubblewrap's",
    sandbox_arguments=bubblewrap_arguments,
)
THIS_MACHINE: Final = {"linux": LINUX}.get(sys.platform, MAC)

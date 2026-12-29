#!/usr/bin/env python3
import contextlib
import os
import signal
import subprocess
import sys

import psutil


def main() -> int:
    stopping = False

    def stop(number: int, _frame: object) -> None:
        nonlocal stopping
        if number != signal.SIGINT:
            stopping = True

    parent = int(sys.argv[1])
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with subprocess.Popen(sys.argv[2:]) as child:  # noqa: S603 the terminal or server passed by the seat
        while os.getppid() == parent and not stopping:
            try:
                return child.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                continue
        descendants = psutil.Process().children(recursive=True)
        for process in reversed(descendants):
            with contextlib.suppress(psutil.NoSuchProcess):
                process.terminate()
        try:
            _, left = psutil.wait_procs(descendants, timeout=3)
            for process in left:
                with contextlib.suppress(psutil.NoSuchProcess):
                    process.kill()
        finally:
            child.wait()
        return child.returncode


if __name__ == "__main__":
    sys.exit(main())

"""Keep the Mac awake while a long job runs (catalog check, keyword check).

macOS puts an idle Mac to sleep and throttles a Lightroom that sits in the background, so runs of several
hours stalled ("Lightroom did not answer"). ``caffeinate -di`` holds off idle and display sleep for as long
as it runs; ``-w <pid>`` ties it to this service, so it ends by itself should the service die. Nothing is
changed in the system settings. ``MHPHOTOS_KEEP_AWAKE=0`` turns this off.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager


def enabled() -> bool:
    return os.environ.get("MHPHOTOS_KEEP_AWAKE", "1").strip().lower() not in ("0", "false", "no", "off")


def start() -> subprocess.Popen[bytes] | None:
    """Start caffeinate; None when this is not a Mac, it is switched off, or caffeinate cannot be started."""
    if sys.platform != "darwin" or not enabled():
        return None
    tool = shutil.which("caffeinate") or "/usr/bin/caffeinate"
    try:
        return subprocess.Popen([tool, "-di", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def stop(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass


@contextmanager
def awake() -> Iterator[bool]:
    """Hold the Mac awake inside the block; yields whether that worked."""
    proc = start()
    try:
        yield proc is not None
    finally:
        stop(proc)

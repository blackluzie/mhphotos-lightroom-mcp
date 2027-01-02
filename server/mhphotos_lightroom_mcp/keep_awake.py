"""Keep the computer awake while a long job runs (catalog check, keyword check).

macOS puts an idle Mac to sleep and throttles a Lightroom that sits in the background, so runs of several
hours stalled ("Lightroom did not answer"). ``caffeinate -di`` holds off idle and display sleep for as long
as it runs; ``-w <pid>`` ties it to this service, so it ends by itself should the service die. Nothing is
changed in the system settings. ``MHPHOTOS_KEEP_AWAKE=0`` turns this off.

Windows: ``SetThreadExecutionState`` does the same. It counts for the thread that asked, so a small thread
asks, waits until the job is over and takes the request back; it ends with the service.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager


def enabled() -> bool:
    return os.environ.get("MHPHOTOS_KEEP_AWAKE", "1").strip().lower() not in ("0", "false", "no", "off")


ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002


class _WindowsAwake:
    """Holds off sleep on Windows from a thread of its own until terminate() is called."""

    def __init__(self, set_state) -> None:
        self._set_state = set_state
        self._done = threading.Event()
        self._asked = threading.Event()
        self.ok = False
        self._thread = threading.Thread(target=self._hold, name="keep-awake", daemon=True)
        self._thread.start()
        self._asked.wait(5)

    def _hold(self) -> None:
        try:
            self.ok = bool(self._set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED))
        except OSError:
            self.ok = False
        self._asked.set()
        if self.ok:
            self._done.wait()
            self._set_state(ES_CONTINUOUS)

    def terminate(self) -> None:
        self._done.set()

    def wait(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    def kill(self) -> None:
        self._done.set()


def _windows_start(set_state=None) -> _WindowsAwake | None:
    if set_state is None:
        import ctypes
        try:
            set_state = ctypes.windll.kernel32.SetThreadExecutionState  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            return None
    held = _WindowsAwake(set_state)
    return held if held.ok else None


def start() -> subprocess.Popen[bytes] | _WindowsAwake | None:
    """Start holding off sleep; None on other systems, when switched off, or when it cannot be started."""
    if not enabled():
        return None
    if sys.platform == "win32":
        return _windows_start()
    if sys.platform != "darwin":
        return None
    tool = shutil.which("caffeinate") or "/usr/bin/caffeinate"
    try:
        return subprocess.Popen([tool, "-di", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def stop(proc: subprocess.Popen[bytes] | _WindowsAwake | None) -> None:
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
    """Hold the computer awake inside the block; yields whether that worked."""
    proc = start()
    try:
        yield proc is not None
    finally:
        stop(proc)

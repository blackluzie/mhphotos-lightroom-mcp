"""Checks that a secret or config file belongs to this user alone, on macOS/Linux and on Windows.

macOS and Linux: the file must be owned by this user with mode 600 (directories 700), and symlinks are never
followed. Windows has neither owner ids nor mode bits of that kind: there a file counts as private when it is
a regular file, not a link, and lies inside this user's profile folder, which Windows keeps closed to other
ordinary users by default.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _in_profile(path: str | os.PathLike[str]) -> bool:
    try:
        Path(path).resolve().relative_to(Path.home().resolve())
    except (OSError, ValueError):
        return False
    return True


def open_nofollow(path: str | os.PathLike[str], flags: int = os.O_RDONLY, mode: int = 0o600) -> int:
    """os.open that refuses a symlink everywhere (Windows has no O_NOFOLLOW)."""
    if not NOFOLLOW and os.path.islink(path):
        raise OSError(f"Symlink refused: {path}")
    return os.open(path, flags | NOFOLLOW, mode)


def is_private_file(info: os.stat_result, path: str | os.PathLike[str]) -> bool:
    if not stat.S_ISREG(info.st_mode):
        return False
    if WINDOWS:
        return not os.path.islink(path) and _in_profile(path)
    return info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600


def is_private_dir(info: os.stat_result, path: str | os.PathLike[str], exact: bool = True) -> bool:
    """exact: mode 700; otherwise only 'not writable by group or others'."""
    if WINDOWS:
        return stat.S_ISDIR(info.st_mode) and _in_profile(path)
    if info.st_uid != os.getuid():
        return False
    mode = stat.S_IMODE(info.st_mode)
    return mode == 0o700 if exact else not mode & 0o022

"""Catalog audit: photos in the wrong date folder and duplicates (read only).

The catalog is organised as ``JJJJ-JJJJ/JJJJ/JJJJ-MM/JJJJ-MM-TT`` (decade, year, month, day, e.g.
``2020-2029/2026/2026-10/2026-10-01``; folder names may carry a suffix such as ``2021-07-14 Hochzeit``;
photos before 2000 live in ``1900-1999``); the capture time decides where a photo belongs. A run pages through
the whole catalog in a background thread (250k+ photos take minutes), keeps only what the
analysis needs, and writes the result to ``<config>/audit/latest.json`` on the Mac. Nothing is
moved or deleted: Lightroom's SDK cannot do either, so findings become review collections.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import threading
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Any

from . import keep_awake
from .bridge import config_dir

PAGE = 1000
FINGERPRINT_BYTES = 1 << 20  # head + tail of each candidate file, never the whole RAW over the NAS
MIN_YEAR = 1990
RETRY_SECONDS = 5.0
KINDS = ("wrong_folder", "no_date", "implausible_date", "unrecognised_folder", "missing_file",
         "duplicates", "possible_duplicates", "non_photo", "jpeg_with_raw", "reimported_export",
         "video_no_date", "date_in_name", "near_duplicates", "heic_with_jpeg", "iphone_edited",
         "live_photo_video")
NEAR_DUPLICATE_SIZE = 0.01  # copies whose file sizes differ by at most 1 % (other metadata, same image)
RAW_FORMATS = {"RAW", "DNG"}
JPEG_FORMATS = {"JPG", "JPEG", "HEIC", "HEIF"}
HEIC_FORMATS = {"HEIC", "HEIF"}
JPEG_EXTENSIONS = {".jpg", ".jpeg", ".jpe"}
RAW_EXTENSIONS = {".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".raf", ".orf", ".rw2",
                  ".pef", ".raw", ".3fr", ".iiq", ".x3f"}
PAIR_TIME_SLACK = 2  # seconds a JPEG may be off its RAW of the same name in the same folder
LIVE_PHOTO_MAX_BYTES = 20 * 1024 * 1024  # the clip of a Live Photo is a few MB; longer videos are real videos
_IPHONE_EDIT = re.compile(r"^img_e(\d{3,})$")
# Portrait and landscape sizes of common phone, tablet and computer screens.
SCREEN_SIZES = {frozenset(s) for s in (
    (750, 1334), (828, 1792), (1125, 2436), (1170, 2532), (1179, 2556), (1242, 2688), (1284, 2778),
    (1290, 2796), (1080, 1920), (1080, 2340), (1080, 2400), (1440, 3200), (1920, 1080), (2560, 1440),
    (1440, 900), (1366, 768), (1280, 800), (2560, 1600), (2880, 1800), (3024, 1964), (3456, 2234),
    (1620, 2160), (1640, 2360), (1668, 2388), (2048, 2732), (5120, 2880),
)}
_SCREENSHOT_NAME = re.compile(r"screen ?shot|bildschirmfoto|simulator screen|scrnli", re.IGNORECASE)
_MESSENGER_NAME = re.compile(r"-WA\d{3,}|^IMG-\d{8}-|^signal-\d{4}|^telegram|^photo_\d{4}-\d{2}-\d{2}", re.IGNORECASE)

_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?!\d)")
_MONTH = re.compile(r"^(\d{4})-(\d{2})(?![\d-]\d)(?!\d)")
_YEAR = re.compile(r"^(\d{4})(?![\d-])")
_DECADE = re.compile(r"^(\d{4})-(\d{4})$")
# Capture date in a file name: 2019-12-08_19-35-23_000.jpeg, IMG_20191208_193523.jpg, 20191208.png
_NAME_DATE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:[ _T-]+([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d))?(?!\d)")


def folder_dates(path: str) -> tuple[str | None, str | None, str | None]:
    """The deepest year, month and day folder names on the path (file name excluded)."""
    year = month = day = None
    for part in PurePosixPath(path).parts[:-1]:
        if m := _DAY.match(part):
            day = m.group(0)
        elif m := _MONTH.match(part):
            month = m.group(0)
        elif (m := _YEAR.match(part)) and 1900 <= int(m.group(1)) <= 2100:
            year = m.group(1)
    return year, month, day


def decade_folder(year: int) -> str:
    """The decade folder a year belongs in: 2020-2029, 2010-2019, 2000-2009; everything before 2000: 1900-1999."""
    if year < 2000:
        return "1900-1999"
    start = year // 10 * 10
    return f"{start}-{start + 9}"


def folder_decade(path: str) -> str | None:
    """The decade folder (2020-2029, 1900-1999) on the path, None when there is none."""
    found = None
    for part in PurePosixPath(path).parts[:-1]:
        if (m := _DECADE.match(part)) and int(m.group(2)) - int(m.group(1)) in (9, 99):
            found = part
    return found


_LOOSE_DATE = re.compile(r"(?<!\d)(\d{4})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)")


def name_date(path: str, today: str | None = None) -> str | None:
    """The capture date in the file name (``YYYY-MM-DDTHH:MM:SS`` or ``YYYY-MM-DD``), else None.

    Only the first date in the name counts: in ``1899-01-01_17-54-10_000 (2020-06-24T20_07_34).jpeg`` the
    first date is a placeholder and the one in brackets an export time, so the name gives no capture date.
    """
    today = today or date.today().isoformat()
    name = PurePosixPath(path).name
    loose = _LOOSE_DATE.search(name)
    if not loose:
        return None
    m = _NAME_DATE.match(name, loose.start())
    if not m:
        return None  # looks like a date but is not a plausible one
    y, mo, d, hh, mi, ss = m.groups()
    try:
        day = date(int(y), int(mo), int(d)).isoformat()
    except ValueError:
        return None
    if int(y) < MIN_YEAR or day > today:
        return None
    return f"{day}T{hh}:{mi}:{ss}" if hh else day


def short_folder(path: str, depth: int = 3) -> str:
    """The last folders of a path, enough to recognise it without the volume layout."""
    parts = PurePosixPath(path).parts[:-1]
    return "/".join(parts[-depth:])


def classify(rec: dict[str, Any], today: str | None = None) -> dict[str, Any] | None:
    """Folder finding for one photo, or None when it sits where its capture date says.

    A photo belongs in ``<decade>/<year>/<year-month>/<day>``. Levels of wrong_folder: year, month, day
    (a folder of another date), decade (right year, wrong or missing decade folder) and no_day (right
    year and month, but not in a day folder).
    """
    path, taken = rec.get("path") or "", rec.get("t") or ""
    today = today or date.today().isoformat()
    if not taken:
        if (rec.get("fmt") or "").upper() == "VIDEO":
            return {"kind": "video_no_date"}
        if guess := name_date(path, today):
            fits = classify({**rec, "t": guess if "T" in guess else guess + "T00:00:00"}, today) is None
            return {"kind": "date_in_name", "name_date": guess, "folder_fits": fits}
        return {"kind": "no_date"}
    if int(taken[:4]) < MIN_YEAR or taken[:10] > today:
        return {"kind": "implausible_date"}
    year, month, day = folder_dates(path)
    if not (year or month or day):
        return {"kind": "unrecognised_folder"}
    expected = taken[:10]
    found = day or month or year
    level = None
    if year and year != taken[:4]:
        level = "year"
    elif month and month != taken[:7]:
        level = "year" if month[:4] != taken[:4] else "month"
    elif day and day[:10] != expected:
        level = "year" if day[:4] != taken[:4] else "month" if day[:7] != taken[:7] else "day"
    elif folder_decade(path) != decade_folder(int(taken[:4])):
        level = "decade"
    elif not day:
        level = "no_day"
    if level is None:
        return None
    y = taken[:4]
    out: dict[str, Any] = {"kind": "wrong_folder", "level": level, "found": found, "expected": expected,
                           "expected_path": f"{decade_folder(int(y))}/{y}/{taken[:7]}/{expected}"}
    if level == "day" and day:
        out["day_diff"] = (date.fromisoformat(expected) - date.fromisoformat(day[:10])).days
    return out


def non_photo_reasons(rec: dict[str, Any]) -> list[str]:
    """Why a picture is probably not a camera photo (screenshot, messenger, download); [] if it is one.

    No single sign decides: a screenshot name alone counts, otherwise a missing camera plus at least
    two more signs. Videos are left alone.
    """
    fmt = (rec.get("fmt") or "").upper()
    if fmt == "VIDEO":
        return []
    name = PurePosixPath(rec.get("path") or "").name
    reasons = []
    if _SCREENSHOT_NAME.search(name):
        reasons.append("Dateiname Screenshot")
    if _MESSENGER_NAME.search(name):
        reasons.append("Dateiname Messenger")
    if fmt in {"PNG", "GIF", "WEBP"}:
        reasons.append(f"Format {fmt}")
    w, h = rec.get("w"), rec.get("h")
    if w and h and frozenset((w, h)) in SCREEN_SIZES:
        reasons.append(f"Bildschirmgröße {w}×{h}")
    if w and h and max(w, h) < 1200:
        reasons.append("kleine Auflösung")
    no_camera = not rec.get("cam")
    if no_camera:
        reasons.append("keine Kamera")
    if not rec.get("exif"):
        reasons.append("keine Belichtungsdaten")
    if "Dateiname Screenshot" in reasons:
        return reasons
    if no_camera and len(reasons) >= 3:
        return reasons
    return []


def keep_score(rec: dict[str, Any], folder_ok: bool) -> int:
    """Higher = more work in it, so keep this copy of a duplicate group."""
    return (
        (4 if rec.get("edited") else 0) + int(rec.get("r") or 0) + (2 if rec.get("pick") == 1 else 0)
        + (1 if rec.get("kw") else 0) + (1 if rec.get("label") else 0) + (2 if rec.get("copies") else 0)
        + (3 if folder_ok else 0)
    )


# What a JPEG can hold that its RAW lacks. The first four can be carried over to the RAW
# (jpeg_raw_transfer), and so can album membership; edits, virtual copies and publishing cannot.
PAIR_LABELS = {"rating": "Sterne", "flag": "Markierung", "keywords": "Stichwörter", "label": "Farbmarkierung",
               "edits": "Bearbeitung", "copies": "virtuelle Kopien", "collections": "Sammlung",
               "published": "veröffentlicht"}
TRANSFERABLE = ("rating", "flag", "keywords", "label", "collections")
RAW_MISSING = "RAW-Datei fehlt"


def pair_work(rec: dict[str, Any]) -> dict[str, Any]:
    """The work in one photo, part by part, to compare a JPEG with its RAW."""
    return {"rating": int(rec.get("r") or 0), "flag": 1 if rec.get("pick") == 1 else 0,
            "keywords": int(rec.get("kw") or 0), "label": 1 if rec.get("label") else 0,
            "edits": 1 if rec.get("edited") else 0, "copies": 1 if rec.get("copies") else 0}


class _Item:
    """One photo in the indexes of the pair search (slots: there is one per photo of the catalog)."""

    __slots__ = ("cam", "edge", "fmt", "id", "parts", "path", "serial", "size", "t", "work")

    def __init__(self, rec: dict[str, Any]) -> None:
        self.id = rec["id"]
        self.path = rec.get("path") or ""
        self.fmt = (rec.get("fmt") or "").upper()
        self.t = rec.get("t") or ""
        self.cam = rec.get("cam") or ""
        self.serial = rec.get("serial") or ""
        self.edge = max(rec.get("w") or 0, rec.get("h") or 0)
        self.size = rec.get("size")
        self.work = keep_score(rec, False)
        self.parts = tuple(pair_work(rec).items())

    @property
    def raw(self) -> bool:
        # Lightroom reports some .dng files (phone DNGs) as JPEG: by its extension the file is still a RAW,
        # and next to another RAW of the same second it is a second copy, never that RAW's JPEG
        return self.fmt in RAW_FORMATS or PurePosixPath(self.path).suffix.lower() in RAW_EXTENSIONS

    @property
    def folder(self) -> PurePosixPath:
        return PurePosixPath(self.path).parent

    @property
    def stem(self) -> str:
        return PurePosixPath(self.path).stem.lower()

    def brief(self) -> dict[str, Any]:
        return {"id": self.id, "file": PurePosixPath(self.path).name, "folder": short_folder(self.path)}


def seconds_apart(a: str, b: str) -> float | None:
    try:
        return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).total_seconds())
    except ValueError:
        return None


def jpeg_extra(jpg: dict[str, Any], raw: dict[str, Any]) -> list[str]:
    """The parts in which the JPEG holds more than the RAW (keys of PAIR_LABELS)."""
    return [k for k, v in jpg.items() if v > raw.get(k, 0)]


def pair_reason(has: list[str]) -> str:
    return "JPEG hat mehr als das RAW: " + ", ".join(PAIR_LABELS.get(k, k) for k in has)


def set_pair_check(entry: dict[str, Any]) -> None:
    """check and check_reason of a JPEG+RAW finding from its raw_missing and jpeg_has fields."""
    has = entry.get("jpeg_has") or []
    if not has:
        entry.pop("jpeg_has", None)
    if entry.get("raw_missing"):
        entry["check"], entry["check_reason"] = True, RAW_MISSING
    elif entry.get("uncertain"):  # found by name only, with a doubt: a person decides
        entry["check"], entry["check_reason"] = True, entry["uncertain"]
    elif has:
        entry["check"], entry["check_reason"] = True, pair_reason(has)
    else:
        entry.pop("check", None)
        entry.pop("check_reason", None)


PAIR_KINDS = ("jpeg_with_raw", "reimported_export", "heic_with_jpeg")


def transferable(entry: dict[str, Any]) -> bool:
    """The JPEG holds stars, keywords or albums that jpeg_raw_transfer can carry over to its partner."""
    return (not entry.get("raw_missing") and not entry.get("uncertain")
            and bool(set(entry.get("jpeg_has") or []) & set(TRANSFERABLE)))


def pair_counts(findings: dict[str, list[dict[str, Any]]]) -> dict[str, int]:
    pairs = [f for k in PAIR_KINDS for f in findings.get(k) or []]
    return {
        **{f"{k}_to_check": sum(1 for f in findings.get(k) or [] if f.get("check")) for k in PAIR_KINDS},
        "raw_file_missing": sum(1 for f in pairs if f.get("check_reason") == RAW_MISSING),
        "jpeg_with_raw_transferable": sum(1 for f in findings.get("jpeg_with_raw") or [] if transferable(f)),
        "heic_with_jpeg_transferable": sum(1 for f in findings.get("heic_with_jpeg") or [] if transferable(f)),
    }


def duplicate_key(rec: dict[str, Any]) -> tuple | None:
    """Same moment, camera, pixel size and file type. RAW+JPEG pairs differ in type."""
    if rec.get("vc"):
        return None
    if rec.get("t"):
        return ("t", rec["t"], rec.get("cam") or "", rec.get("serial") or "", rec.get("w"), rec.get("h"),
                (rec.get("fmt") or "").upper())
    name = PurePosixPath(rec.get("path") or "").name.lower()
    return ("name", name, rec.get("size")) if name and rec.get("size") else None


_COPY_SUFFIX = re.compile(r"(?:[ _-]\d{1,2}|\s*\(\d+\)|[ _-]?(?:kopie|copy))$")


def same_name(a: str, b: str) -> bool:
    """IMG_5.jpg and IMG_5-2.jpg / IMG_5 (1).jpg / IMG_5 Kopie.jpg are one name; IMG_5 and IMG_6 not."""
    x, y = PurePosixPath(a).stem.lower(), PurePosixPath(b).stem.lower()
    return x == y or _COPY_SUFFIX.sub("", x) == y or _COPY_SUFFIX.sub("", y) == x


def fingerprint(path: str) -> str | None:
    """SHA-256 over size, the first and the last MiB. None when the file cannot be read."""
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            h = hashlib.sha256(str(size).encode())
            h.update(fh.read(FINGERPRINT_BYTES))
            if size > 2 * FINGERPRINT_BYTES:
                fh.seek(-FINGERPRINT_BYTES, os.SEEK_END)
                h.update(fh.read(FINGERPRINT_BYTES))
            return h.hexdigest()
    except OSError:
        return None


def raw_file_state(path: str, folders: dict[str, bool] | None = None) -> str:
    """Whether a RAW file is really there: "ok", "missing" or "unknown".

    "missing" only when its folder can be read and the file is not in it; an offline volume or a folder the
    service may not read gives "unknown", so a NAS that is switched off does not look like lost files.
    folders caches the answer per folder.
    """
    if not path:
        return "unknown"
    try:
        os.stat(path)
        return "ok"
    except PermissionError:
        return "unknown"
    except OSError:
        pass
    parent = os.path.dirname(path)
    if folders is None or parent not in folders:
        readable = os.path.isdir(parent) and os.access(parent, os.R_OK | os.X_OK)
        if folders is None:
            return "missing" if readable else "unknown"
        folders[parent] = readable
    return "missing" if folders[parent] else "unknown"


def _entry(rec: dict[str, Any], **extra: Any) -> dict[str, Any]:
    out = {"id": rec["id"], "file": PurePosixPath(rec.get("path") or "").name,
           "folder": short_folder(rec.get("path") or ""), "captured": rec.get("t") or None,
           "bytes": rec.get("size")}
    return {**out, **{k: v for k, v in extra.items() if v is not None}}


def _name_clusters(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    clusters: list[list[dict[str, Any]]] = []
    for item in items:
        home = next((c for c in clusters if any(same_name(item["path"], o["path"]) for o in c)), None)
        if home is None:
            clusters.append([item])
        else:
            home.append(item)
    return clusters


class Analysis:
    """Streaming analysis: folder findings per record, duplicate index of small tuples."""

    def __init__(self, year: int | None = None, check_files: bool = False, today: str | None = None) -> None:
        self.year = str(year) if year else None
        self.check_files = check_files
        self.today = today
        self.scanned = 0
        self.bytes_total = 0
        self.bytes_by_year: dict[str, int] = defaultdict(int)
        self.considered = 0
        self.virtual_copies = 0
        self.findings: dict[str, list[dict[str, Any]]] = {k: [] for k in KINDS}
        self.file_check_denied = 0
        self.unreadable = 0
        self.raw_unverified = 0  # JPEG+RAW pairs whose RAW file could not be looked at (volume offline, no access)
        self._dupes: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
        self._moments: dict[tuple, list[_Item]] = defaultdict(list)
        self._names: dict[tuple[str, str], list[_Item]] = defaultdict(list)  # (folder, file stem) -> photos
        self.rows: list[list[Any]] = []  # compact catalog snapshot (SNAPSHOT_FIELDS), see save_snapshot
        self._prints_old: dict[str, list[Any]] | None = None  # fingerprints of earlier runs, by path
        self._prints_new: dict[str, list[Any]] = {}

    def _fingerprint(self, path: str) -> str | None:
        """fingerprint(), but a file of unchanged size and change time is not read over the NAS again."""
        if self._prints_old is None:
            self._prints_old = load_fingerprints()
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = [st.st_size, st.st_mtime_ns]
        old = self._prints_old.get(path)
        fp = old[2] if isinstance(old, list) and len(old) == 3 and old[:2] == key else fingerprint(path)
        if fp:
            self._prints_new[path] = [*key, fp]
        return fp

    def in_scope(self, rec: dict[str, Any]) -> bool:
        if not self.year:
            return True
        return (rec.get("t") or "")[:4] == self.year or folder_dates(rec.get("path") or "")[0] == self.year

    def add(self, rec: dict[str, Any]) -> None:
        self.scanned += 1
        if "\\" in (rec.get("path") or ""):  # Lightroom on Windows: Z:\Fotos\2024 -> Z:/Fotos/2024, as on a Mac
            rec["path"] = rec["path"].replace("\\", "/")
        if not rec.get("id") or not self.in_scope(rec):
            return
        if rec.get("vc"):
            self.virtual_copies += 1  # moves with its master; not a file of its own
            return
        self.considered += 1
        self.rows.append(snapshot_row(rec))
        size = int(rec.get("size") or 0)
        self.bytes_total += size
        self.bytes_by_year[(rec.get("t") or "")[:4] or folder_dates(rec.get("path") or "")[0] or "ohne Datum"] += size
        finding = classify(rec, self.today)
        if finding:
            kind = finding.pop("kind")
            self.findings[kind].append(_entry(rec, **finding))
        if self.check_files and rec.get("path"):
            state = rec.get("_fs")  # kept with the record, so a resumed or quick run need not ask the NAS again
            if state is None:
                try:
                    os.stat(rec["path"])
                    state = "ok"
                except PermissionError:
                    state = "denied"
                except OSError:
                    state = "missing"
                rec["_fs"] = state
            if state == "denied":
                self.file_check_denied += 1
            elif state == "missing":
                self.findings["missing_file"].append(_entry(rec))
        if reasons := non_photo_reasons(rec):
            self.findings["non_photo"].append(_entry(rec, reasons=reasons))
        if rec.get("path"):
            item = _Item(rec)
            self._names[(str(item.folder), item.stem)].append(item)
            if item.t and (item.raw or item.fmt in JPEG_FORMATS):
                self._moments[(item.t, item.cam, item.serial)].append(item)
        if key := duplicate_key(rec):
            self._dupes[key].append({
                "id": rec["id"], "path": rec.get("path") or "", "size": rec.get("size"), "t": rec.get("t"),
                "score": keep_score(rec, finding is None),
            })

    def finish(self, progress: Callable[[int, int], None] | None = None) -> None:
        self.finish_pairs()
        self.finish_duplicates(progress)

    def _pair(self, kind: str, jpg: _Item, keep: _Item, folders: dict[str, bool], match: str | None = None,
              uncertain: str | None = None) -> None:
        entry: dict[str, Any] = {"id": jpg.id, "file": PurePosixPath(jpg.path).name, "bytes": jpg.size,
                                 "folder": short_folder(jpg.path), "captured": jpg.t or keep.t or None,
                                 "raw": keep.brief()}
        if match:
            entry["match"] = match
        if uncertain:
            entry["uncertain"] = uncertain
        state = raw_file_state(keep.path, folders)
        self.raw_unverified += state == "unknown"
        if state == "missing":
            entry["raw_missing"] = True
        entry["jpeg_has"] = jpeg_extra(dict(jpg.parts), dict(keep.parts))
        set_pair_check(entry)
        self.findings[kind].append(entry)

    def finish_pairs(self) -> None:
        """JPEGs shot together with a RAW (camera RAW+JPEG), and exports imported again.

        A JPEG belongs to a RAW of the same second and camera with the same file name. In the RAW's
        folder at (nearly) full size it is the camera's JPEG; elsewhere or clearly smaller it is an
        export that came back into the catalog. A JPEG is marked check=True (with check_reason) instead of
        being offered for removal when it holds something its RAW lacks (jpeg_has: more stars, a pick
        flag, more keywords, a colour label, edits, virtual copies) or when the RAW's file is gone
        (raw_missing), because then the JPEG is the only copy of the picture.

        Pairs the strict rule misses are found in two more ways (match): "name" = a RAW of the same name in
        the same folder whose time is at most two seconds off or whose camera is written differently; "moment"
        = the only RAW and the only JPEG of one second and camera in one folder under different names. A
        "moment" pair, and a RAW of the same name whose time is whole hours off (time zone) or missing, is
        marked uncertain and so always goes to "erst prüfen" (it may be a merged HDR or panorama DNG).

        heic_with_jpeg: the JPEG copy an iPhone (or an export) left next to its HEIC of the same second and name.
        """
        folders: dict[str, bool] = {}
        paired: set[str] = set()

        def kind_of(jpg: _Item, raw: _Item) -> str:
            full_size = not raw.edge or jpg.edge >= 0.9 * raw.edge
            return "jpeg_with_raw" if jpg.folder == raw.folder and full_size else "reimported_export"

        for (_taken, cam, _serial), items in self._moments.items():
            raws = [i for i in items if i.raw]
            stills = [i for i in items if not i.raw]
            for jpg in stills if raws else []:
                named = [r for r in raws if same_name(jpg.path, r.path)]
                if not named:
                    continue
                # of several copies of the RAW: the one in the JPEG's folder, then the one worked on
                raw = max(named, key=lambda r: (r.folder == jpg.folder, r.work))
                self._pair(kind_of(jpg, raw), jpg, raw, folders)
                paired.add(jpg.id)
            # one RAW and one JPEG of this second and camera in one folder: a pair under two names
            if cam and len(raws) == 1 and len(stills) == 1 and stills[0].id not in paired:
                jpg, raw = stills[0], raws[0]
                if jpg.folder == raw.folder and (not raw.edge or jpg.edge >= 0.9 * raw.edge):
                    self._pair("jpeg_with_raw", jpg, raw, folders, match="moment",
                               uncertain="anderer Dateiname als das RAW (gleiche Sekunde und Kamera)")
                    paired.add(jpg.id)
            heics = [i for i in stills if i.fmt in HEIC_FORMATS]
            # Lightroom reports some .HEIC files with another format; a second HEIC is a copy, not the JPEG of one
            for jpg in (i for i in stills if i.fmt not in HEIC_FORMATS and i.id not in paired
                        and PurePosixPath(i.path).suffix.lower() in JPEG_EXTENSIONS) if heics else ():
                named = [h for h in heics if same_name(jpg.path, h.path)]
                if named:
                    heic = max(named, key=lambda h: (h.folder == jpg.folder, h.work))
                    self._pair("heic_with_jpeg", jpg, heic, folders)
                    paired.add(jpg.id)
        self._moments.clear()
        self._pairs_by_name(paired, folders)
        self._iphone_extras()
        self._names.clear()

    def _pairs_by_name(self, paired: set[str], folders: dict[str, bool]) -> None:
        for (folder, stem), items in self._names.items():
            for jpg in items:
                if jpg.fmt not in JPEG_FORMATS or jpg.raw or jpg.id in paired:
                    continue
                base = _COPY_SUFFIX.sub("", stem)
                raws = [i for i in items if i.raw]
                if base != stem:
                    raws += [i for i in self._names.get((folder, base), ()) if i.raw]
                if not raws:
                    continue
                if not jpg.t or not any(r.t for r in raws):
                    raw = max(raws, key=lambda r: r.work)
                    self._pair("jpeg_with_raw", jpg, raw, folders, match="name",
                               uncertain="Aufnahmezeit fehlt: nur am Dateinamen als Paar erkannt")
                    continue
                gap, raw = min(((seconds_apart(jpg.t, r.t), r) for r in raws if r.t),
                               key=lambda x: (x[0] is None, x[0] or 0, -x[1].work))
                if gap is None:
                    continue
                full_size = not raw.edge or jpg.edge >= 0.9 * raw.edge
                kind = "jpeg_with_raw" if full_size else "reimported_export"
                if gap <= PAIR_TIME_SLACK:
                    self._pair(kind, jpg, raw, folders, match="name")
                elif gap % 3600 == 0 and gap <= 86400:
                    self._pair(kind, jpg, raw, folders, match="name",
                               uncertain=f"Aufnahmezeit weicht um {int(gap // 3600)} h vom RAW ab (Zeitzone?)")

    def _iphone_extras(self) -> None:
        """Edited versions (IMG_E1234 next to IMG_1234) and the clips of Live Photos (IMG_1234.MOV)."""
        for (folder, stem), items in self._names.items():
            if m := _IPHONE_EDIT.match(stem):
                originals = [i for i in self._names.get((folder, "img_" + m.group(1)), ()) if i.fmt != "VIDEO"]
                for item in (i for i in items if i.fmt != "VIDEO") if originals else ():
                    self.findings["iphone_edited"].append({
                        "id": item.id, "file": PurePosixPath(item.path).name, "bytes": item.size,
                        "folder": short_folder(item.path), "captured": item.t or None,
                        "original": originals[0].brief()})
            stills = [i for i in items if i.fmt in JPEG_FORMATS or i.raw]
            if not stills:
                continue
            for clip in items:
                if (clip.fmt == "VIDEO" and PurePosixPath(clip.path).suffix.lower() in (".mov", ".mp4")
                        and 0 < int(clip.size or 0) <= LIVE_PHOTO_MAX_BYTES):
                    self.findings["live_photo_video"].append({
                        "id": clip.id, "file": PurePosixPath(clip.path).name, "bytes": clip.size,
                        "folder": short_folder(clip.path), "captured": stills[0].t or None,
                        "photo": stills[0].brief()})

    def finish_duplicates(self, progress: Callable[[int, int], None] | None = None) -> None:
        groups = [g for g in self._dupes.values() if len(g) > 1]
        self._dupes.clear()
        to_check = sum(len(g) for g in groups)
        done = 0
        for group in groups:
            by_size: dict[Any, list[dict[str, Any]]] = defaultdict(list)
            for item in group:
                by_size[item["size"]].append(item)
            loose = [i for same in by_size.values() if len(same) == 1 for i in same]
            for same in (s for s in by_size.values() if len(s) > 1):
                by_print: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
                for item in same:
                    fp = self._fingerprint(item["path"])
                    self.unreadable += fp is None
                    by_print[fp].append(item)
                    done += 1
                    if progress:
                        progress(done, to_check)
                for fp, items in by_print.items():
                    if fp is None or len(items) == 1:
                        loose += items  # unreadable or different content: only "possible"
                        continue
                    self.findings["duplicates"].append(self._group(items, verified=True))
            # Same second, camera and size but different bytes is usually a burst. Only copies that
            # also share the file name (IMG_1.jpg, IMG_1-2.jpg) are worth a look; when the file sizes
            # are within 1 % it is the same image with other metadata (near_duplicates).
            for items in _name_clusters(loose):
                if len(items) > 1:
                    sizes = [int(i.get("size") or 0) for i in items]
                    near = min(sizes) > 0 and max(sizes) - min(sizes) <= NEAR_DUPLICATE_SIZE * max(sizes)
                    self.findings["near_duplicates" if near else "possible_duplicates"].append(
                        self._group(items, verified=False))

        if self._prints_new:
            # a one-year run adds to the kept fingerprints, a run over everything replaces them
            save_fingerprints({**(self._prints_old or {}), **self._prints_new} if self.year else self._prints_new)

    @staticmethod
    def _group(items: list[dict[str, Any]], verified: bool) -> dict[str, Any]:
        # With equal work in them, the copy in a date folder stays: a video has no capture date, so its copy
        # under "ohne Datum" must not win over the one somebody already sorted into a year.
        ranked = sorted(items, key=lambda i: (-i["score"], folder_dates(i["path"])[0] is None,
                                              len(i["path"]), i["path"]))

        def brief(i: dict[str, Any]) -> dict[str, Any]:
            return {"id": i["id"], "file": PurePosixPath(i["path"]).name, "folder": short_folder(i["path"]),
                    "bytes": i["size"]}

        return {"captured": ranked[0]["t"], "verified": verified, "keep": brief(ranked[0]),
                "remove": [brief(i) for i in ranked[1:]]}

    def summary(self) -> dict[str, Any]:
        counts = {k: len(v) for k, v in self.findings.items()}
        counts["duplicates_to_remove"] = sum(len(g["remove"]) for g in self.findings["duplicates"])
        counts["near_duplicates_to_remove"] = sum(len(g["remove"]) for g in self.findings["near_duplicates"])
        counts["date_in_name_folder_wrong"] = sum(1 for f in self.findings["date_in_name"] if not f.get("folder_fits"))
        counts.update(pair_counts(self.findings))
        levels: dict[str, int] = defaultdict(int)
        by_year: dict[str, int] = defaultdict(int)
        for f in self.findings["wrong_folder"]:
            levels[f["level"]] += 1
            by_year[f["expected"][:4]] += 1
        gb = 1024 ** 3

        def total(items: list[dict[str, Any]]) -> float:
            return round(sum(int(i.get("bytes") or 0) for i in items) / gb, 2)

        storage = {
            "total_gb": round(self.bytes_total / gb, 1),
            "by_year_gb": {y: round(b / gb, 1) for y, b in sorted(self.bytes_by_year.items())},
            "freeable_gb": {
                "duplicates": total([r for g in self.findings["duplicates"] for r in g["remove"]]),
                "near_duplicates": total([r for g in self.findings["near_duplicates"] for r in g["remove"]]),
                "jpeg_with_raw": total([f for f in self.findings["jpeg_with_raw"] if not f.get("check")]),
                "heic_with_jpeg": total([f for f in self.findings["heic_with_jpeg"] if not f.get("check")]),
                "reimported_export": total([f for f in self.findings["reimported_export"] if not f.get("check")]),
                "non_photo": total(self.findings["non_photo"]),
            },
        }
        storage["freeable_gb"]["sum"] = round(sum(storage["freeable_gb"].values()), 2)
        if self.findings["live_photo_video"]:  # not counted as freeable: whether the clips go is a matter of taste
            storage["live_photo_videos_gb"] = total(self.findings["live_photo_video"])
        return {"photos_scanned": self.scanned, "photos_considered": self.considered, "storage": storage,
                "virtual_copies_skipped": self.virtual_copies, "counts": counts,
                "wrong_folder_by_level": dict(levels), "wrong_folder_by_target_year": dict(sorted(by_year.items())),
                **({"file_check_denied": self.file_check_denied} if self.file_check_denied else {}),
                **({"duplicate_files_unreadable": self.unreadable} if self.unreadable else {}),
                **({"raw_files_unverified": self.raw_unverified} if self.raw_unverified else {})}


# ---------------------------------------------------------------- catalog snapshot
# One compact row per photo of the last run (virtual copies left out), so archive candidates, gear statistics,
# spots and the folder move list can be computed later without asking Lightroom again. Stays on the Mac.
SNAPSHOT_FIELDS = ("id", "t", "r", "pick", "kw", "edited", "label", "copies", "size", "fmt", "cam", "lens", "fl",
                   "lat", "lon", "folder", "file", "w", "h", "cw", "ch", "iso", "ap", "ss", "serial")


def snapshot_row(rec: dict[str, Any]) -> list[Any]:
    path = PurePosixPath(rec.get("path") or "")
    values = {**rec, "folder": str(path.parent) if rec.get("path") else None, "file": path.name or None}
    return [values.get(k) for k in SNAPSHOT_FIELDS]


def snapshot_path():
    return config_dir() / "audit" / "snapshot.json.gz"


def save_snapshot(rows: list[list[Any]], meta: dict[str, Any]) -> None:
    path = snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6) as fh:
        fh.write(json.dumps({**meta, "fields": list(SNAPSHOT_FIELDS), "rows": rows},
                            ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    os.replace(tmp, path)


def load_snapshot() -> dict[str, Any] | None:
    """{"finished_at", "year", "fields", "photos": [dict per photo]} of the last run, None when there is none."""
    try:
        with gzip.open(snapshot_path(), "rb") as fh:
            data = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    fields = data.get("fields") or list(SNAPSHOT_FIELDS)
    data["photos"] = [dict(zip(fields, row, strict=False)) for row in data.pop("rows", [])]
    return data


def result_path():
    return config_dir() / "audit" / "latest.json"


def fingerprints_path():
    return config_dir() / "audit" / "fingerprints.json"


def load_fingerprints() -> dict[str, list[Any]]:
    try:
        data = json.loads(fingerprints_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_fingerprints(prints: dict[str, list[Any]]) -> None:
    _write_json(fingerprints_path(), prints)


# ---------------------------------------------------------------- records on disk
# The records Lightroom gave for a run, page by page. While a run over the whole catalog is going they are its
# checkpoint (audit/partial): after a restart of the service the run goes on behind the last photo read
# instead of starting again. Of a finished run they stay (audit/records) as the base of a quick check, which
# asks Lightroom only for what changed. Stays on the Mac.
RESUME_MAX_AGE = 72 * 3600


class RecordStore:
    """One JSON line per photo, in gzip members that are appended, plus meta.json about them."""

    def __init__(self, folder) -> None:
        self.folder = folder
        self.data = folder / "records.jsonl.gz"
        self.meta_file = folder / "meta.json"

    def meta(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.meta_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def reset(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    def append(self, records: list[dict[str, Any]], **meta: Any) -> None:
        """Add records, then note in meta how far the file is good (a write cut short is trimmed away)."""
        self.folder.mkdir(parents=True, exist_ok=True)
        lines = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records)
        fd = os.open(self.data, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as fh:
            if records:
                fh.write(gzip.compress(lines.encode("utf-8"), compresslevel=6))
            fh.flush()
            size = fh.tell()
        _write_json(self.meta_file, {**meta, "bytes": size, "updated": time.time()})

    def trim(self) -> None:
        meta = self.meta() or {}
        try:
            if isinstance(meta.get("bytes"), int) and self.data.stat().st_size > meta["bytes"]:
                os.truncate(self.data, meta["bytes"])
        except OSError:
            pass

    def read(self) -> Iterator[dict[str, Any]]:
        try:
            with gzip.open(self.data, "rt", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        return
                    if isinstance(rec, dict):
                        yield rec
        except (OSError, EOFError, zlib.error):
            return

    def move_to(self, folder) -> RecordStore:
        shutil.rmtree(folder, ignore_errors=True)
        folder.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.folder, folder)
        return RecordStore(folder)


def partial_store() -> RecordStore:
    return RecordStore(config_dir() / "audit" / "partial")


def record_store() -> RecordStore:
    return RecordStore(config_dir() / "audit" / "records")


def resumable() -> dict[str, Any] | None:
    """The checkpoint of a run over the whole catalog that stopped part-way, if it can still be continued."""
    meta = partial_store().meta()
    if not meta or meta.get("cursor") is None or time.time() - float(meta.get("updated") or 0) > RESUME_MAX_AGE:
        return None
    return meta


def quick_blocker() -> str | None:
    """Why a quick check is not possible, None when it is."""
    meta = record_store().meta()
    if not meta or not meta.get("finished_at"):
        return "A quick check needs one finished check of the whole catalog first: catalog_audit_start()."
    if not meta.get("lids"):
        return "The last full check ran with a plug-in before 0.1.33: run catalog_audit_start() once more."
    return None


def reanalyse_blocker() -> str | None:
    """Why the last run cannot be analysed again from its records, None when it can."""
    meta = record_store().meta()
    if not meta or not meta.get("finished_at"):
        return ("No records of a finished check of the whole catalog are kept yet (they are since plug-in "
                "0.1.33): run catalog_audit_start() once.")
    return None


def load_result() -> dict[str, Any] | None:
    try:
        return json.loads(result_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def history_path():
    return config_dir() / "audit" / "history.json"


def load_history() -> dict[str, Any]:
    """Summary of the last run per scope: "all" (whole catalog) or a year ("2020")."""
    try:
        data = json.loads(history_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- clean-up log
# What was done when: every finished check with its open points, every set of review collections and every
# transfer from JPEG to RAW. So the state of a clean-up that takes weeks can be read without a new check.
LOG_KEEP = 500
OPEN_KEYS = ("jpeg_with_raw", "heic_with_jpeg", "duplicates_to_remove", "near_duplicates_to_remove",
             "reimported_export", "non_photo", "no_date", "video_no_date", "date_in_name")


def log_path():
    return config_dir() / "audit" / "cleanup-log.json"


def load_log() -> list[dict[str, Any]]:
    try:
        data = json.loads(log_path().read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def log_event(what: str, **detail: Any) -> None:
    entry = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "what": what,
             **{k: v for k, v in detail.items() if v is not None}}
    _write_json(log_path(), (load_log() + [entry])[-LOG_KEEP:])


def open_points(summary: dict[str, Any]) -> dict[str, Any]:
    """The numbers a clean-up brings down, from the summary of a check."""
    counts, levels = summary.get("counts") or {}, summary.get("wrong_folder_by_level") or {}
    out: dict[str, Any] = {k: int(counts.get(k) or 0) for k in OPEN_KEYS}
    out["wrong_year"] = int(levels.get("year") or 0) + int(levels.get("decade") or 0)
    out["wrong_month_or_day"] = sum(int(levels.get(k) or 0) for k in ("month", "day", "no_day"))
    storage = summary.get("storage") or {}
    out["total_gb"] = storage.get("total_gb")
    out["freeable_gb"] = (storage.get("freeable_gb") or {}).get("sum")
    return out


def log_progress(limit: int = 15) -> dict[str, Any] | None:
    """The last events and, over the checks of the whole catalog, what went down since the first one."""
    log = load_log()
    if not log:
        return None
    out: dict[str, Any] = {"events": log[::-1][:limit]}
    checks = [e for e in log if e.get("what") == "check" and e.get("scope") == "all" and e.get("open")]
    if len(checks) > 1:
        first, last = checks[0]["open"], checks[-1]["open"]
        out["since_first_check"] = {
            "first": checks[0]["at"], "latest": checks[-1]["at"],
            "open_points": {k: {"first": first.get(k), "now": last.get(k)} for k in last
                            if first.get(k) != last.get(k) and (first.get(k) or last.get(k))}}
    return out


def save_result(result: dict[str, Any]) -> None:
    history = load_history()
    scope = str(result.get("year") or "all")
    entry: dict[str, Any] = {"finished_at": result.get("finished_at"), "summary": result.get("summary")}
    before = history.get(scope)
    if isinstance(before, dict) and before.get("summary"):  # the run before this one, to show progress
        entry["previous"] = {"finished_at": before.get("finished_at"), "summary": before.get("summary")}
    history[scope] = entry
    _write_json(history_path(), history)
    _write_json(result_path(), result)
    log_event("check", scope=scope, seconds=result.get("seconds"), quick=result.get("quick"),
              open=open_points(result.get("summary") or {}))


def _write_json(path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


class Cancelled(Exception):
    """The run was stopped by catalog_audit_cancel."""


class Job:
    """One background run.

    ``fetch(offset, limit, refresh)`` returns an audit_page dict. With a year, ``scan(year, start)``
    walks the catalog's capture dates and paths in steps (progress is visible, the run can be stopped
    between steps); it returns {"total", "next_start", "done", "hits"}.

    A run over the whole catalog writes every page to audit/partial. With ``page_after(after, limit, refresh)``
    (plug-in 0.1.33: pages in the order of Lightroom's photo numbers) such a run can go on after a restart:
    the records on disk are analysed again, then Lightroom is asked for the photos behind the last one.

    quick: instead of every photo, ``index(start)`` gives numbers and paths of all photos and
    ``page_lids(lids)`` the records of the new ones (and of the photos in pair findings, whose stars and
    keywords decide what may go); everything else comes from the records of the last full run.
    """

    def __init__(self, fetch: Callable[[int, int, bool], dict[str, Any]], year: int | None,
                 check_files: bool, scan: Callable[[int, int], dict[str, Any]] | None = None, *,
                 page_after: Callable[[int, int, bool], dict[str, Any]] | None = None,
                 page_lids: Callable[[list[int]], dict[str, Any]] | None = None,
                 index: Callable[[int], dict[str, Any]] | None = None,
                 restart: bool = False, quick: bool = False, reanalyse: bool = False) -> None:
        self.fetch = fetch
        self.reanalyse = reanalyse and not year
        self.scan = scan if year else None
        self.page_after, self.page_lids, self.index = page_after, page_lids, index
        self.quick = quick and not year and not self.reanalyse
        self.partial = None if year or self.quick or self.reanalyse else partial_store()
        self.resume = None
        if self.partial is not None and not restart and page_after is not None:
            self.resume = resumable()
        base = (record_store().meta() or {}) if self.quick or self.reanalyse else (self.resume or {})
        if self.quick or self.resume or self.reanalyse:
            check_files = bool(base.get("check_files"))  # as in the run this one builds on
        self.analysis = Analysis(year, check_files)
        self.state: dict[str, Any] = {"status": "running", "phase": "reading catalog", "year": year,
                                      "check_files": check_files, "started": time.time(), "total": None,
                                      "read": 0}
        if self.quick:
            self.state["quick"] = True
        if self.reanalyse:
            self.state.update(reanalyse=True, phase="analysing", total=base.get("count"))
        if self.resume:
            done = int(self.resume.get("read") or 0)
            self.state.update(read=done, total=self.resume.get("total"), resumed_from=done)
        self.unsupported: set[str] = set(base.get("unsupported") or []) if self.resume or self.reanalyse else set()
        self.before = float((self.resume or {}).get("elapsed") or 0)  # seconds of the part before a restart
        self.changes: dict[str, int] = {}
        self._seen: set[str] = set()
        self._all_lids = True
        self._finished_store: RecordStore | None = None
        self.cancelled = threading.Event()
        self.thread = threading.Thread(target=self._run, name="catalog-audit", daemon=True)

    def start(self) -> Job:
        self.thread.start()
        return self

    def cancel(self) -> None:
        """Stop at the next step (a Lightroom call that is already running finishes first)."""
        self.cancelled.set()
        if self.state["status"] == "running":
            self.state["cancel_requested"] = True

    def _check(self) -> None:
        if self.cancelled.is_set():
            raise Cancelled

    def _retry(self, call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """A slow or busy Lightroom gets two more tries before the run fails."""
        for attempt in range(3):
            self._check()
            try:
                return call()
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(RETRY_SECONDS)
        raise AssertionError("unreachable")

    def _fetch(self, offset: int) -> dict[str, Any]:
        # after a year scan the photo list is reused; otherwise the first page reads it
        refresh = offset == 0 and self.scan is None
        return self._retry(lambda: self.fetch(offset, PAGE, refresh))

    def _scan_year(self) -> None:
        assert self.scan is not None
        scan, year, start = self.scan, int(self.state["year"]), 0
        self.state["phase"] = "scanning catalog by capture year"
        self.state["note"] = "the first step reads the photo list of the whole catalog (1-3 minutes)"
        while True:
            step = self._retry(lambda s=start: scan(year, s))
            self.state.pop("note", None)
            self.state.update(scanned=int(step["next_start"]), total_photos=int(step["total"]),
                              matches=int(step["hits"]))
            if step.get("done") or int(step["next_start"]) <= start:
                break
            start = int(step["next_start"])
        self.state["phase"] = "reading catalog"

    def _run(self) -> None:
        with keep_awake.awake() as held:  # a run takes hours: no idle sleep meanwhile
            self.state["keep_awake"] = held
            self._work()

    def _add(self, rec: dict[str, Any]) -> bool:
        """Analyse one record; False when the photo was already seen (a page read twice after a restart)."""
        rid = rec.get("id")
        if not rid or rid in self._seen:
            return False
        self._seen.add(rid)
        self._all_lids = self._all_lids and rec.get("lid") is not None
        self.analysis.add(rec)
        return True

    def _elapsed(self) -> float:
        return self.before + time.time() - self.state["started"]

    def _read_catalog(self) -> None:
        store, cursor, first = self.partial, None, True
        if self.resume and store is not None:
            self.state["phase"] = "resuming"
            store.trim()
            for rec in store.read():
                self._add(rec)
            cursor = self.resume["cursor"]
            self.state["phase"] = "reading catalog"
        elif store is not None:
            store.reset()
        offset = 0
        while True:
            self._check()
            if cursor is not None:
                assert self.page_after is not None
                page = self._retry(lambda c=cursor, f=first: self.page_after(c, PAGE, f))
            else:
                page = self._fetch(offset)
            first = False
            self.unsupported.update(page.get("unsupported") or [])
            records = page.get("photos") or []
            fresh = [rec for rec in records if self._add(rec)]
            total, nxt, last = int(page["total"]), int(page["next_offset"]), page.get("last")
            self.state["total"] = total
            self.state["read"] = nxt
            by_number = self.page_after is not None and bool(page.get("sorted")) and last is not None
            if store is not None:
                store.append(fresh, cursor=last if by_number else None, read=nxt, total=total,
                             check_files=self.state["check_files"], unsupported=sorted(self.unsupported),
                             elapsed=round(self._elapsed()))
            if not records or nxt >= total or (not by_number and nxt <= offset):
                break
            if by_number:
                cursor = last
            offset = nxt
        self._finished_store = store

    def _quick_read(self) -> None:
        assert self.index is not None and self.page_lids is not None
        index, page_lids, base = self.index, self.page_lids, record_store()
        self.state["phase"] = "reading photo list"
        paths: dict[int, str] = {}
        start = 0
        while True:
            step = self._retry(lambda s=start: index(s))
            for lid, path in step.get("rows") or []:
                paths[int(lid)] = path
            self.state.update(read=int(step["next_start"]), total=int(step["total"]))
            if step.get("done") or int(step["next_start"]) <= start:
                break
            start = int(step["next_start"])
        # photos whose stars, keywords or edits decide whether a JPEG may go are read again
        wanted: set[str] = set()
        for kind in PAIR_KINDS:
            for f in ((load_result() or {}).get("findings") or {}).get(kind) or []:
                wanted.update(i for i in (f.get("id"), (f.get("raw") or {}).get("id")) if i)
        known: set[int] = set()
        again: set[int] = set()
        for rec in base.read():
            lid = rec.get("lid")
            if lid is None:
                continue
            known.add(lid)
            if rec.get("id") in wanted and lid in paths:
                again.add(lid)
        new = [lid for lid in paths if lid not in known]
        todo = sorted(again | set(new))
        self.changes = {"new": len(new), "removed": len(known - paths.keys()), "read_again": len(again), "moved": 0}
        self.state.update(phase="reading changed photos", read=0, total=len(todo), **self.changes)
        fetched: dict[int, dict[str, Any]] = {}
        for at in range(0, len(todo), PAGE):
            page = self._retry(lambda part=todo[at:at + PAGE]: page_lids(part))
            self.unsupported.update(page.get("unsupported") or [])
            for rec in page.get("photos") or []:
                if rec.get("lid") is not None:
                    fetched[int(rec["lid"])] = rec
            self.state["read"] = min(at + PAGE, len(todo))
        self.state.update(phase="analysing", read=0, total=len(paths))
        out = RecordStore(config_dir() / "audit" / "quick")
        out.reset()
        buffer: list[dict[str, Any]] = []

        def keep(rec: dict[str, Any]) -> None:
            if self._add(rec):
                buffer.append(rec)
                self.state["read"] += 1
            if len(buffer) >= 5000:
                out.append(buffer)
                buffer.clear()

        for rec in base.read():
            self._check()
            lid = rec.get("lid")
            if lid not in paths:
                continue  # no longer in the catalog
            if lid in fetched:
                rec = fetched.pop(lid)
            elif paths[lid] and paths[lid] != rec.get("path"):
                rec = {k: v for k, v in rec.items() if k != "_fs"}  # moved or renamed: look at the file again
                rec["path"] = paths[lid]
                self.changes["moved"] += 1
            keep(rec)
        for rec in list(fetched.values()):
            keep(rec)
        out.append(buffer)
        self.state.update(moved=self.changes["moved"])
        self._finished_store = out

    def _reanalyse(self) -> None:
        """No Lightroom call: the records of the last run, through the rules as they are now."""
        for n, rec in enumerate(record_store().read(), 1):
            if n % 2000 == 0:
                self._check()
            self._add(rec)
            self.state["read"] = n

    def _work(self) -> None:
        try:
            if self.reanalyse:
                self._reanalyse()
            elif self.quick:
                self._quick_read()
            else:
                if self.scan:
                    self._scan_year()
                self._read_catalog()
            self._check()
            self.state["phase"] = "checking duplicate candidates"

            def progress(done: int, total: int) -> None:
                self._check()
                self.state["fingerprints"] = f"{done}/{total}"

            self.analysis.finish(progress)
            finished = time.time()
            result = {
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(finished)),
                "seconds": round(self.before + finished - self.state["started"]),
                "year": self.state["year"], "check_files": self.state["check_files"],
                "unsupported_keys": sorted(self.unsupported),
                "summary": self.analysis.summary(), "findings": self.analysis.findings,
            }
            if self.quick:
                result["quick"] = True
                result["based_on"] = (record_store().meta() or {}).get("full_run")
                result["changes"] = self.changes
            if self.reanalyse:
                meta = record_store().meta() or {}
                result["reanalysed"] = True
                result["based_on"] = meta.get("finished_at")  # how old the catalog data is
            save_result(result)
            if not result["year"]:  # a one-year run must not replace the snapshot of the whole catalog
                save_snapshot(self.analysis.rows, {"finished_at": result["finished_at"], "year": None})
                if self._finished_store is not None:  # the records become the base of the next quick check
                    self._finished_store.append(
                        [], finished_at=result["finished_at"], check_files=result["check_files"],
                        lids=self._all_lids, count=len(self._seen), unsupported=result["unsupported_keys"],
                        full_run=result.get("based_on") or result["finished_at"])
                    self._finished_store.move_to(record_store().folder)
            self.analysis.rows = []
            self.state.update(status="done", phase="done", seconds=result["seconds"])
        except Cancelled:
            self.state.update(status="cancelled", phase="cancelled")
            self.state.pop("cancel_requested", None)
        except Exception as exc:  # noqa: BLE001 - reported through catalog_audit_status
            self.state.update(status="failed", error=f"{type(exc).__name__}: {exc}")

    def status(self) -> dict[str, Any]:
        out = {k: v for k, v in self.state.items() if k != "started"}
        elapsed = time.time() - self.state["started"]
        out["elapsed_seconds"] = round(elapsed)
        if self.state["status"] != "running":
            return out
        phase = self.state["phase"]
        if phase.startswith("scanning"):
            total, done = self.state.get("total_photos"), self.state.get("scanned") or 0
        else:
            total, done = self.state.get("total"), self.state.get("read") or 0
        if total and done and phase in ("reading catalog", "scanning catalog by capture year",
                                        "reading photo list", "reading changed photos", "analysing"):
            out["percent"] = round(100 * done / total, 1)
            since = done - int(self.state.get("resumed_from") or 0)  # read since this start, not before a restart
            if phase == "reading catalog" and since > 0:
                out["eta_seconds"] = round(elapsed * (total - done) / since)
        return out


_lock = threading.Lock()
_job: Job | None = None


def start(fetch: Callable[[int, int, bool], dict[str, Any]], year: int | None, check_files: bool,
          scan: Callable[[int, int], dict[str, Any]] | None = None, **more: Any) -> tuple[bool, Job]:
    """Start a run unless one is running. Returns (started, job). more: see Job (page_after, quick, ...)."""
    global _job
    with _lock:
        if _job is not None and _job.state["status"] == "running":
            return False, _job
        _job = Job(fetch, year, check_files, scan, **more).start()
        return True, _job


def current() -> Job | None:
    return _job


def cancel() -> Job | None:
    """Ask the running job to stop; returns it (None when nothing is running)."""
    with _lock:
        job = _job
        if job is None or job.state["status"] != "running":
            return None
        job.cancel()
        return job


# ---------------------------------------------------------------- review collections
ROOT_SET = "Prüfen"
MAX_GROUPS_PER_DAY_MODE = 300
SINGLE = {
    "non_photo": "keine Kamera-Fotos",
    "reimported_export": "Export wieder importiert",
    "no_date": "ohne Aufnahmedatum",
    "implausible_date": "Datum unplausibel",
    "unrecognised_folder": "kein Datumsordner",
    "missing_file": "Datei fehlt",
    "video_no_date": "Videos ohne Aufnahmedatum",
    "date_in_name": "Datum steht im Dateinamen",
    "live_photo_video": "Live-Photo-Videos",
}


LEVELS = ("year", "month", "day", "decade", "no_day", "years")


def level_matches(finding: dict[str, Any], level: str | None) -> bool:
    """level "years" = the photo sits in the wrong year or decade (year + decade), whatever its month or day."""
    if not level:
        return True
    if level == "years":
        return finding.get("level") in ("year", "decade")
    return finding.get("level") == level


def review_groups(result: dict[str, Any], kind: str, year: int | None = None,
                  level: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """Collections to create for one kind: [{set, name, photo_ids}], plus how they are cut.

    level (wrong_folder only): year, month, day, decade, no_day, or years (year + decade, one collection per
    target year).
    """
    findings = result["findings"]
    if kind == "wrong_folder":
        items = [f for f in findings["wrong_folder"]
                 if (not year or f["expected"][:4] == str(year)) and level_matches(f, level)]
        if level == "years":  # years first: one collection per target year, to drag onto the year folder
            by_year: dict[str, list[str]] = defaultdict(list)
            for f in items:
                by_year[f["expected"][:4]].append(f["id"])
            return [{"set": "Jahr falsch", "name": f"→ {y}", "photo_ids": ids}
                    for y, ids in sorted(by_year.items())], "one collection per target year"
        by_day: dict[str, list[str]] = defaultdict(list)
        for f in items:
            by_day[f["expected"]].append(f["id"])
        if len(by_day) <= MAX_GROUPS_PER_DAY_MODE:
            groups = {f"→ {d}": ids for d, ids in by_day.items()}
            mode = "one collection per target day folder"
        else:
            by_month: dict[str, list[str]] = defaultdict(list)
            for d, ids in by_day.items():
                by_month[d[:7]] += ids
            groups = {f"→ {m}": ids for m, ids in by_month.items()}
            mode = "one collection per target month (sort by capture time, drag day by day)"
        return [{"set": "Ordner falsch", "name": n, "photo_ids": ids} for n, ids in sorted(groups.items())], mode
    if kind == "duplicates":
        ids = [r["id"] for g in findings["duplicates"] for r in g["remove"]]
        keep = [g["keep"]["id"] for g in findings["duplicates"]]
        return [{"set": "Duplikate", "name": "entfernen", "photo_ids": ids},
                {"set": "Duplikate", "name": "behalten (Gegenstück)", "photo_ids": keep}], "remove + keep"
    if kind == "near_duplicates":
        groups = findings.get("near_duplicates", [])
        return [{"set": "Duplikate", "name": "nahezu gleich – entfernen",
                 "photo_ids": [r["id"] for g in groups for r in g["remove"]]},
                {"set": "Duplikate", "name": "nahezu gleich – behalten",
                 "photo_ids": [g["keep"]["id"] for g in groups]}], "remove + keep"
    if kind == "possible_duplicates":
        ids = [i for g in findings["possible_duplicates"] for i in [g["keep"]["id"]] + [r["id"] for r in g["remove"]]]
        return [{"set": "Duplikate", "name": "möglich – bitte ansehen", "photo_ids": ids}], "one collection"
    if kind == "jpeg_with_raw":
        items = findings.get(kind, [])
        return [{"set": "Duplikate", "name": "JPEG neben RAW – entfernen",
                 "photo_ids": [f["id"] for f in items if not f.get("check")]},
                {"set": "Duplikate", "name": "JPEG neben RAW – erst prüfen",
                 "photo_ids": [f["id"] for f in items if f.get("check")]}], "remove + check"
    if kind == "heic_with_jpeg":
        items = findings.get(kind, [])
        return [{"set": "Duplikate", "name": "JPEG neben HEIC – entfernen",
                 "photo_ids": [f["id"] for f in items if not f.get("check")]},
                {"set": "Duplikate", "name": "JPEG neben HEIC – erst prüfen",
                 "photo_ids": [f["id"] for f in items if f.get("check")]}], "remove + check"
    if kind == "iphone_edited":
        items = findings.get(kind, [])
        return [{"set": "iPhone", "name": "bearbeitete Fassung (IMG_E)", "photo_ids": [f["id"] for f in items]},
                {"set": "iPhone", "name": "Original zur bearbeiteten Fassung",
                 "photo_ids": list(dict.fromkeys(f["original"]["id"] for f in items))}], "edited + original"
    if kind == "reimported_export":
        items = findings.get(kind, [])
        return [{"set": "Sonstiges", "name": SINGLE[kind],
                 "photo_ids": [f["id"] for f in items if not f.get("check")]},
                {"set": "Sonstiges", "name": SINGLE[kind] + " – erst prüfen",
                 "photo_ids": [f["id"] for f in items if f.get("check")]}], "remove + check"
    if kind in SINGLE:
        return [{"set": "Sonstiges", "name": SINGLE[kind],
                 "photo_ids": [f["id"] for f in findings.get(kind, [])]}], "one collection"
    raise ValueError(f"unknown kind {kind}")


def chunk_groups(groups: list[dict[str, Any]], max_photos: int = 5000, max_groups: int = 300) -> list[list[dict[str, Any]]]:
    """Split into plugin calls; a big collection is filled over several calls (same name)."""
    calls: list[list[dict[str, Any]]] = [[]]
    used = 0
    for g in groups:
        ids = g["photo_ids"]
        for start in range(0, max(len(ids), 1), max_photos):
            part = ids[start:start + max_photos]
            if used + len(part) > max_photos or len(calls[-1]) >= max_groups:
                calls.append([])
                used = 0
            calls[-1].append({**g, "photo_ids": part})
            used += len(part)
    return [c for c in calls if c]

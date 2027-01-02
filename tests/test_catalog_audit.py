"""Catalog audit: wrong date folders, duplicates, review collections."""

import dataclasses

import anyio
import pytest
from mhphotos_lightroom_mcp import catalog_audit as ca
from mhphotos_lightroom_mcp import http_service, server

pytestmark = pytest.mark.anyio


def rec(pid, path, t="2021-07-14T10:00:00", **kw):
    return {"id": pid, "path": path, "t": t, "size": 100, "w": 6000, "h": 4000, "fmt": "DNG",
            "cam": "Canon", **kw}


ROOT = "/Volumes/NAS/Fotos/2020-2029"  # decade folder; the photos below are from 2020-2029


@pytest.mark.parametrize(("path", "dates"), [
    (f"{ROOT}/2021/2021-07/2021-07-14/a.dng", ("2021", "2021-07", "2021-07-14")),
    (f"{ROOT}/2021/2021-07/2021-07-14 Hochzeit/a.dng", ("2021", "2021-07", "2021-07-14")),
    (f"{ROOT}/2021/Urlaub/a.dng", ("2021", None, None)),
    (f"{ROOT}/Import/a.dng", (None, None, None)),
    ("/Volumes/NAS/2021-07-14/a.dng", (None, None, "2021-07-14")),
    (f"{ROOT}/2021/20210714_123.dng", ("2021", None, None)),  # file name is not a folder
])
def test_folder_dates(path, dates):
    assert ca.folder_dates(path) == dates


@pytest.mark.parametrize(("path", "taken", "expected"), [
    (f"{ROOT}/2021/2021-07/2021-07-14/a.dng", "2021-07-14T23:59:00", None),
    (f"{ROOT}/2021/2021-07/2021-07-13/a.dng", "2021-07-14T00:30:00", {"level": "day", "day_diff": 1}),
    (f"{ROOT}/2021/2021-06/2021-06-14/a.dng", "2021-07-14T10:00:00", {"level": "month"}),
    (f"{ROOT}/2020/2020-07/2020-07-14/a.dng", "2021-07-14T10:00:00", {"level": "year"}),
    (f"{ROOT}/2021/2020-07/a.dng", "2021-07-14T10:00:00", {"level": "year"}),
    (f"{ROOT}/2021/Urlaub/a.dng", "2021-07-14T10:00:00", {"level": "no_day"}),  # year right, no day folder
    (f"{ROOT}/2021/2021-07/a.dng", "2021-07-14T10:00:00", {"level": "no_day"}),
    ("/Volumes/NAS/Fotos/2021/2021-07/2021-07-14/a.dng", "2021-07-14T10:00:00", {"level": "decade"}),  # no decade
    ("/Volumes/NAS/Fotos/2000-2009/2021/2021-07/2021-07-14/a.dng", "2021-07-14T10:00:00", {"level": "decade"}),
    ("/Volumes/NAS/Fotos/1900-1999/1999/1999-05/1999-05-01/a.dng", "1999-05-01T10:00:00", None),
    ("/Volumes/NAS/Fotos/2010-2019/2019/2019-12/2019-12-31/a.dng", "2019-12-31T23:59:00", None),
])
def test_classify_wrong_folder(path, taken, expected):
    got = ca.classify(rec("x", path, taken), today="2026-11-03")
    if expected is None:
        assert got is None
    else:
        assert got["kind"] == "wrong_folder"
        assert got["expected"] == taken[:10]
        assert {k: got[k] for k in expected} == expected


def test_classify_other_kinds():
    good = f"{ROOT}/2021/2021-07/2021-07-14/a.dng"
    assert ca.classify(rec("x", good, ""), "2026-11-03")["kind"] == "no_date"
    assert ca.classify(rec("x", good, "1970-01-01T00:00:00"), "2026-11-03")["kind"] == "implausible_date"
    assert ca.classify(rec("x", good, "2027-01-01T00:00:00"), "2026-11-03")["kind"] == "implausible_date"
    assert ca.classify(rec("x", f"{ROOT}/Import/a.dng"), "2026-11-03")["kind"] == "unrecognised_folder"


def test_duplicates_are_verified_by_fingerprint(tmp_path):
    a, b, c = tmp_path / "2021-07-14" / "IMG_1.dng", tmp_path / "Import" / "IMG_1.dng", tmp_path / "IMG_1-2.dng"
    for p in (a, b, c):
        p.parent.mkdir(parents=True, exist_ok=True)
    a.write_bytes(b"same" * 1000)
    b.write_bytes(b"same" * 1000)
    c.write_bytes(b"diff" * 1000)  # same size, other content: a burst or a re-save
    an = ca.Analysis(today="2026-11-03")
    an.add(rec("a", str(a), size=4000))
    an.add(rec("b", str(b), size=4000, r=5, edited=True))  # more work in it: keep this one
    an.add(rec("c", str(c), size=4000))
    an.add(rec("v", str(a), size=4000, vc=True))  # virtual copy: never a duplicate
    an.add(rec("raw", str(a), size=4000, fmt="JPG"))  # RAW+JPEG pair: different file type
    an.finish_duplicates()
    [group] = an.findings["duplicates"]
    assert group["verified"] is True
    assert group["keep"]["id"] == "b"
    assert [r["id"] for r in group["remove"]] == ["a"]
    assert an.findings["possible_duplicates"] == []  # c has no partner with other bytes
    assert an.summary()["virtual_copies_skipped"] == 1


def test_resaved_copy_is_a_possible_duplicate(tmp_path):
    an = ca.Analysis(today="2026-11-03")
    an.add(rec("a", f"{tmp_path}/IMG_5.jpg", size=4000, fmt="JPG"))
    an.add(rec("b", f"{tmp_path}/IMG_5-2.jpg", size=4100, fmt="JPG", kw=3))
    an.finish_duplicates()
    [possible] = an.findings["possible_duplicates"]
    assert possible["verified"] is False and possible["keep"]["id"] == "b"


def test_burst_with_other_names_is_not_a_possible_duplicate(tmp_path):
    an = ca.Analysis(today="2026-11-03")
    an.add(rec("a", f"{tmp_path}/IMG_0001.dng", size=4000))
    an.add(rec("b", f"{tmp_path}/IMG_0002.dng", size=4100))
    an.finish_duplicates()
    assert an.findings["duplicates"] == [] and an.findings["possible_duplicates"] == []


def test_missing_file_and_year_scope(tmp_path):
    present = tmp_path / "2021" / "2021-07" / "2021-07-14" / "a.dng"
    present.parent.mkdir(parents=True)
    present.write_bytes(b"x")
    an = ca.Analysis(year=2021, check_files=True, today="2026-11-03")
    an.add(rec("ok", str(present)))
    an.add(rec("gone", str(tmp_path / "2021" / "2021-07" / "2021-07-14" / "b.dng")))
    an.add(rec("other", str(tmp_path / "2019" / "2019-01" / "2019-01-01" / "c.dng"), "2019-01-01T10:00:00"))
    assert [f["id"] for f in an.findings["missing_file"]] == ["gone"]
    assert an.considered == 2 and an.scanned == 3


def test_review_groups_switch_to_months_when_there_are_many_days():
    findings = {k: [] for k in ca.KINDS}
    findings["wrong_folder"] = [{"id": f"p{i}", "expected": f"2021-{1 + i // 28:02d}-{1 + i % 28:02d}"}
                                for i in range(301)]
    groups, mode = ca.review_groups({"findings": findings}, "wrong_folder")
    assert "month" in mode and len(groups) == 11 and groups[0]["name"] == "→ 2021-01"
    findings["wrong_folder"] = findings["wrong_folder"][:3]
    groups, mode = ca.review_groups({"findings": findings}, "wrong_folder")
    assert "day" in mode and [g["name"] for g in groups] == ["→ 2021-01-01", "→ 2021-01-02", "→ 2021-01-03"]


def test_chunk_groups_splits_big_collections():
    groups = [{"set": "S", "name": "big", "photo_ids": [str(i) for i in range(12000)]},
              {"set": "S", "name": "small", "photo_ids": ["a"]}]
    calls = ca.chunk_groups(groups)
    assert [sum(len(g["photo_ids"]) for g in c) for c in calls] == [5000, 5000, 2000 + 1]
    assert all(g["name"] == "big" for g in calls[0])


async def _finish():
    for _ in range(200):
        st = await server.catalog_audit_status()
        if st["status"] != "running":
            return st
        await anyio.sleep(0.01)
    raise AssertionError("audit did not finish")


async def test_tools_end_to_end_on_mock(monkeypatch):
    assert (await server.catalog_audit_results())["error"].startswith("No finished")
    started = await server.catalog_audit_start()
    assert started["started"] is True
    st = await _finish()
    assert st["status"] == "done", st
    summary = st["last_result"]["summary"]
    assert summary["photos_scanned"] == 5 and summary["counts"]["wrong_folder"] == 1
    res = await server.catalog_audit_results("wrong_folder")
    assert res["total"] == 1
    item = res["items"][0]
    assert item["id"] == "p3" and item["level"] == "day" and item["expected"] == "2026-05-02"
    assert item["folder"] == "2026/2026-05/2026-05-01"
    assert (await server.catalog_audit_results("wrong_folder", year=2025))["total"] == 0
    assert "error" in await server.catalog_audit_results("nonsense")

    assert (await server.catalog_audit_collections("wrong_folder", confirm=True))["code"] == "disabled"
    monkeypatch.setenv("MHPHOTOS_ALLOW_WRITES", "1")
    dry = await server.catalog_audit_collections("wrong_folder")
    assert dry["dry_run"] is True and dry["photos"] == 1 and dry["first_collections"] == ["Ordner falsch › → 2026-05-02 (1)"]
    assert server._adapter.review_collections == []
    done = await server.catalog_audit_collections("wrong_folder", confirm=True)
    assert done["applied"] is True and done["photos_added"] == 1
    [made] = server._adapter.review_collections
    assert (made["root"], made["set"], made["name"], made["photo_ids"]) == ("Prüfen", "Ordner falsch", "→ 2026-05-02", ["p3"])
    assert (await server.catalog_audit_collections("duplicates"))["nothing_to_do"] is True


async def test_only_one_run_at_a_time(monkeypatch):
    gate_open = __import__("threading").Event()
    adapter = server._adapter
    original = adapter.audit_page

    def slow(offset, limit, refresh=False, year=None):
        gate_open.wait(5)
        return original(offset, limit, refresh, year)

    monkeypatch.setattr(adapter, "audit_page", slow)
    assert (await server.catalog_audit_start())["started"] is True
    second = await server.catalog_audit_start(year=2020)
    assert second["started"] is False and "hint" in second
    gate_open.set()
    assert (await _finish())["status"] == "done"


async def test_failed_page_is_retried_then_reported(monkeypatch):
    monkeypatch.setattr(ca, "RETRY_SECONDS", 0)
    calls = []

    def broken(offset, limit, refresh=False, year=None):
        calls.append(offset)
        raise RuntimeError("Lightroom did not answer")

    monkeypatch.setattr(server._adapter, "audit_page", broken)
    await server.catalog_audit_start()
    st = await _finish()
    assert st["status"] == "failed" and "did not answer" in st["error"] and len(calls) == 3


def test_http_service_offers_audit_tools():
    assert {"catalog_audit_start", "catalog_audit_status", "catalog_audit_results"} <= set(http_service.READ_TOOLS)
    assert "catalog_audit_collections" in http_service.WRITE_TOOLS
    assert "catalog_audit_collections" in http_service.ADDITIVE_TOOLS


@pytest.mark.parametrize(("record", "flagged"), [
    ({"path": "/x/Screenshot 2024-01-02 at 10.00.png", "fmt": "PNG", "w": 2880, "h": 1800}, True),
    ({"path": "/x/IMG_0001.PNG", "fmt": "PNG", "w": 1170, "h": 2532}, True),  # iPhone screenshot
    ({"path": "/x/IMG-20210714-WA0003.jpg", "fmt": "JPG", "w": 1600, "h": 1200}, True),
    ({"path": "/x/download.jpg", "fmt": "JPG", "w": 800, "h": 600}, True),
    ({"path": "/x/IMG_1234.HEIC", "fmt": "HEIC", "w": 4032, "h": 3024, "cam": "iPhone 15", "exif": True}, False),
    ({"path": "/x/scan_001.tif", "fmt": "TIFF", "w": 5000, "h": 3500}, False),  # scan: big, no camera only
    ({"path": "/x/clip.mov", "fmt": "VIDEO", "w": 1920, "h": 1080}, False),
])
def test_non_photo(record, flagged):
    assert bool(ca.non_photo_reasons(record)) is flagged


def test_jpeg_next_to_raw_and_reimported_export():
    an = ca.Analysis(today="2026-11-03")
    day = f"{ROOT}/2021/2021-07/2021-07-14"
    an.add(rec("raw", f"{day}/IMG_1.CR3", fmt="RAW"))
    an.add(rec("jpg", f"{day}/IMG_1.JPG", fmt="JPG"))
    an.add(rec("exp", f"{ROOT}/Exporte/IMG_1-2.jpg", fmt="JPG", w=2048, h=1365))
    an.add(rec("raw2", f"{day}/IMG_2.CR3", fmt="RAW", t="2021-07-14T10:00:01"))
    an.add(rec("jpg2", f"{day}/IMG_2.JPG", fmt="JPG", t="2021-07-14T10:00:01", r=4))  # work only on the JPEG
    an.add(rec("other", f"{day}/IMG_3.JPG", fmt="JPG"))  # same second, other name: a different shot
    an.finish()
    pairs = {f["id"]: f for f in an.findings["jpeg_with_raw"]}
    assert set(pairs) == {"jpg", "jpg2"}
    assert pairs["jpg"]["raw"]["id"] == "raw" and "check" not in pairs["jpg"]
    assert pairs["jpg2"]["check"] is True
    assert [f["id"] for f in an.findings["reimported_export"]] == ["exp"]
    groups, _ = ca.review_groups({"findings": an.findings}, "jpeg_with_raw")
    assert [(g["name"], g["photo_ids"]) for g in groups] == [
        ("JPEG neben RAW – entfernen", ["jpg"]), ("JPEG neben RAW – erst prüfen", ["jpg2"])]
    assert an.summary()["counts"]["jpeg_with_raw_to_check"] == 1
    assert an.findings["duplicates"] == []  # a RAW+JPEG pair is not a duplicate


def test_old_result_files_without_new_kinds_still_work():
    groups, _ = ca.review_groups({"findings": {"duplicates": []}}, "non_photo")
    assert groups[0]["photo_ids"] == []


async def test_year_run_reads_only_that_year(monkeypatch):
    seen = []
    original = server._adapter.audit_page

    def spy(offset, limit, refresh=False, year=None):
        seen.append(year)
        return original(offset, limit, refresh, year)

    monkeypatch.setattr(server._adapter, "audit_page", spy)
    await server.catalog_audit_start(year=2026)
    st = await _finish()
    assert st["status"] == "done" and seen and set(seen) == {2026}
    assert 0 < st["read"] < len(server._adapter._photos) or st["read"] == st["total"]
    assert all(str(r["t"])[:4] == "2026" for r in server._adapter.audit_page(0, 100, False, 2026)["photos"])


async def test_year_run_scans_in_steps_and_reports_progress(monkeypatch):
    adapter = server._adapter
    original = adapter.audit_scan
    steps, release = [], __import__("threading").Event()

    def scan(year, start):
        steps.append(start)
        if len(steps) == 2:
            release.wait(5)
        return original(year, start)

    monkeypatch.setattr(adapter, "audit_scan", scan)
    await server.catalog_audit_start(year=2026)
    for _ in range(200):
        st = await server.catalog_audit_status()
        if len(steps) >= 2:
            break
        await anyio.sleep(0.01)
    assert st["phase"] == "scanning catalog by capture year"
    assert st["scanned"] == 2 and st["total_photos"] == 5 and st["percent"] == 40.0
    release.set()
    done = await _finish()
    assert done["status"] == "done" and steps == [0, 2, 4]


async def test_cancel_stops_a_run_and_allows_a_new_one(monkeypatch):
    assert (await server.catalog_audit_cancel())["cancelled"] is False
    gate = __import__("threading").Event()
    original = server._adapter.audit_page

    def slow(offset, limit, refresh=False, year=None):
        gate.wait(5)
        return original(offset, limit, refresh, year)

    monkeypatch.setattr(server._adapter, "audit_page", slow)
    assert (await server.catalog_audit_start())["started"] is True
    cancelled = await server.catalog_audit_cancel()
    assert cancelled["cancelled"] is True and cancelled["cancel_requested"] is True
    gate.set()
    st = await _finish()
    assert st["status"] == "cancelled", st
    monkeypatch.setattr(server._adapter, "audit_page", original)
    assert (await server.catalog_audit_start())["started"] is True
    assert (await _finish())["status"] == "done"


async def test_cancel_during_year_scan(monkeypatch):
    gate = __import__("threading").Event()
    original = server._adapter.audit_scan

    def scan(year, start):
        gate.wait(5)
        return original(year, start)

    monkeypatch.setattr(server._adapter, "audit_scan", scan)
    await server.catalog_audit_start(year=2026)
    await server.catalog_audit_cancel()
    gate.set()
    assert (await _finish())["status"] == "cancelled"


def test_classify_reports_the_full_target_path():
    got = ca.classify(rec("x", "/Volumes/NAS/Fotos/2021/2021-07/2021-07-14/a.dng", "2026-10-01T08:00:00"), "2026-11-03")
    assert got["level"] == "year" and got["expected_path"] == "2020-2029/2026/2026-10/2026-10-01"


@pytest.mark.parametrize(("year", "folder"), [(1985, "1900-1999"), (1999, "1900-1999"), (2000, "2000-2009"),
                                              (2019, "2010-2019"), (2026, "2020-2029")])
def test_decade_folder(year, folder):
    assert ca.decade_folder(year) == folder


@pytest.mark.parametrize(("name", "expected"), [
    ("2019-12-08_19-35-23_000.jpeg", "2019-12-08T19:35:23"),
    ("IMG_20191208_193523.jpg", "2019-12-08T19:35:23"),
    ("20191208.png", "2019-12-08"),
    ("2019-11-17_16-32-47_000 (2020-01-20T05_55_48.164).jpeg", "2019-11-17T16:32:47"),
    ("IMG_3259.MP4", None),
    ("2019-13-45_x.jpg", None),  # not a date
    ("DSC_4711.jpg", None),
    ("2031-01-01_x.jpg", None),  # in the future
    ("1899-01-01_17-54-10_000 (2020-06-24T20_07_34.106).jpeg", None),  # placeholder first, export time in brackets
    ("1970-01-01_00-00-00_000.jpeg", None),
    ("2020-04-07_08-02-48_000 (2020-06-24T11_34_14.910).jpeg", "2020-04-07T08:02:48"),
])
def test_name_date(name, expected):
    assert ca.name_date("/x/" + name, today="2026-11-03") == expected


def test_videos_and_dates_in_names_are_not_plain_no_date():
    good = f"{ROOT}/2020/2020-01/2020-01-04/"
    assert ca.classify(rec("v", good + "IMG_3259.MP4", "", fmt="VIDEO"), "2026-11-03")["kind"] == "video_no_date"
    got = ca.classify(rec("n", good + "2020-01-04_23-25-28_000.jpeg", "", fmt="JPG"), "2026-11-03")
    assert got == {"kind": "date_in_name", "name_date": "2020-01-04T23:25:28", "folder_fits": True}
    other = ca.classify(rec("n", f"{ROOT}/2020/2020-01/2020-01-05/2020-01-04_23-25-28.jpeg", "", fmt="JPG"), "2026-11-03")
    assert other["folder_fits"] is False
    assert ca.classify(rec("p", good + "IMG_1.png", "", fmt="PNG"), "2026-11-03")["kind"] == "no_date"


def test_near_duplicates_are_split_from_possible_ones(tmp_path):
    an = ca.Analysis(today="2026-11-03")
    an.add(rec("a", f"{tmp_path}/IMG_7.jpg", size=4_648_733, fmt="JPG"))
    an.add(rec("b", f"{tmp_path}/IMG_7-2.jpg", size=4_649_752, fmt="JPG"))  # 0.02 % apart: same image
    an.add(rec("c", f"{tmp_path}/IMG_8.jpg", "2021-07-14T10:00:01", size=4_000, fmt="JPG"))
    an.add(rec("d", f"{tmp_path}/IMG_8-2.jpg", "2021-07-14T10:00:01", size=4_300, fmt="JPG"))  # 7 % apart
    an.finish_duplicates()
    [near] = an.findings["near_duplicates"]
    assert {near["keep"]["id"], near["remove"][0]["id"]} == {"a", "b"}
    [possible] = an.findings["possible_duplicates"]
    assert {possible["keep"]["id"], possible["remove"][0]["id"]} == {"c", "d"}
    summary = an.summary()
    assert summary["counts"]["near_duplicates_to_remove"] == 1 and "near_duplicates" in summary["storage"]["freeable_gb"]


def test_review_groups_filter_by_level_and_cover_near_duplicates():
    findings = {k: [] for k in ca.KINDS}
    findings["wrong_folder"] = [
        {"id": "p1", "expected": "2021-07-14", "level": "decade"},
        {"id": "p2", "expected": "2021-07-14", "level": "no_day"},
        {"id": "p3", "expected": "2021-07-15", "level": "day"}]
    groups, _ = ca.review_groups({"findings": findings}, "wrong_folder", level="decade")
    assert [(g["name"], g["photo_ids"]) for g in groups] == [("→ 2021-07-14", ["p1"])]
    findings["near_duplicates"] = [{"keep": {"id": "k"}, "remove": [{"id": "r"}]}]
    groups, _ = ca.review_groups({"findings": findings}, "near_duplicates")
    assert [(g["name"], g["photo_ids"]) for g in groups] == [
        ("nahezu gleich – entfernen", ["r"]), ("nahezu gleich – behalten", ["k"])]
    assert ca.review_groups({"findings": findings}, "video_no_date")[0][0]["set"] == "Sonstiges"


def summary_counts(an):
    return an.summary()["counts"]


def test_jpeg_is_kept_for_review_when_the_raw_file_is_gone_or_has_less_work(tmp_path):
    day = tmp_path / "2020-2029/2021/2021-07/2021-07-14"
    day.mkdir(parents=True)
    for name in ("A.CR3", "A.JPG", "B.JPG", "C.CR3", "C.JPG"):  # B.CR3 is in the catalog but not on disk
        (day / name).write_bytes(b"x")
    an = ca.Analysis()
    for stem, t, raw_kw, jpg_kw in (("A", "10:00:00", {}, {}), ("B", "10:00:01", {"r": 5}, {}),
                                    ("C", "10:00:02", {"kw": 1}, {"r": 5})):
        an.add(rec(f"raw{stem}", f"{day}/{stem}.CR3", fmt="RAW", t=f"2021-07-14T{t}", **raw_kw))
        an.add(rec(f"jpg{stem}", f"{day}/{stem}.JPG", fmt="JPG", t=f"2021-07-14T{t}", **jpg_kw))
    an.finish()
    pairs = {f["id"]: f for f in an.findings["jpeg_with_raw"]}
    assert "check" not in pairs["jpgA"]
    assert pairs["jpgB"]["check_reason"] == "RAW-Datei fehlt"
    assert pairs["jpgC"]["jpeg_has"] == ["rating"]  # 5 stars against one keyword on the RAW
    assert pairs["jpgC"]["check_reason"] == "JPEG hat mehr als das RAW: Sterne"
    assert summary_counts(an)["jpeg_with_raw_transferable"] == 1
    summary = an.summary()
    assert summary["counts"]["jpeg_with_raw_to_check"] == 2 and summary["counts"]["raw_file_missing"] == 1
    assert "raw_files_unverified" not in summary
    groups, _ = ca.review_groups({"findings": an.findings}, "jpeg_with_raw")
    assert groups[0]["photo_ids"] == ["jpgA"] and sorted(groups[1]["photo_ids"]) == ["jpgB", "jpgC"]


def test_offline_volume_is_unverified_not_missing():
    assert ca.raw_file_state("/Volumes/not-mounted/2021/a.cr3") == "unknown"
    an = ca.Analysis()
    an.add(rec("raw", "/Volumes/not-mounted/2021/IMG_1.CR3", fmt="RAW"))
    an.add(rec("jpg", "/Volumes/not-mounted/2021/IMG_1.JPG", fmt="JPG"))
    an.add(rec("exp", "/Volumes/not-mounted/Export/IMG_1.JPG", fmt="JPG", r=3))  # an export with stars
    an.finish()
    assert "check" not in an.findings["jpeg_with_raw"][0]
    assert an.summary()["raw_files_unverified"] == 2
    groups, _ = ca.review_groups({"findings": an.findings}, "reimported_export")
    assert [(g["name"], g["photo_ids"]) for g in groups] == [
        ("Export wieder importiert", []), ("Export wieder importiert – erst prüfen", ["exp"])]


async def _pairs_on_mock(monkeypatch):
    """Two JPEGs next to the mock's RAWs: j1 is plain but sits in an album, j2 has more stars than its RAW."""
    from mhphotos_lightroom_mcp.adapters import Collection, Photo
    a = server._adapter
    a._photos["j1"] = Photo("j1", "IMG_0001.jpg", 0, "none", (), "2026-05-01T10:15:00", "Canon EOS R5")
    a._photos["j2"] = Photo("j2", "IMG_0002.jpg", 5, "picked", ("portrait", "best"), "2026-05-01T10:17:30",
                            "Canon EOS R5", {"title": "Blick"})
    a._collections[2] = Collection("c3", "Leer", ("j1",))
    monkeypatch.setenv("MHPHOTOS_ALLOW_WRITES", "1")
    await server.catalog_audit_start()
    st = await _finish()
    assert st["last_result"]["summary"]["counts"]["jpeg_with_raw"] == 2
    return a


async def test_jpeg_in_an_album_is_not_offered_for_removal(monkeypatch):
    a = await _pairs_on_mock(monkeypatch)
    first = {f["id"]: f for f in (await server.catalog_audit_results("jpeg_with_raw"))["items"]}
    assert "check" not in first["j1"] and first["j2"]["jpeg_has"] == ["rating"]
    dry = await server.catalog_audit_collections("jpeg_with_raw")
    assert dry["albums_checked"] == {"checked": 2, "in_album": 1, "published": 0}
    assert dry["first_collections"] == ["Duplikate › JPEG neben RAW – erst prüfen (2)"]
    after = {f["id"]: f for f in (await server.catalog_audit_results("jpeg_with_raw"))["items"]}
    assert after["j1"]["check_reason"] == "JPEG hat mehr als das RAW: Sammlung"
    assert after["j1"]["in_collections"] == ["Leer"]
    # taken out of the album again, the next look clears it
    a._collections[2] = type(a._collections[2])("c3", "Leer", ())
    assert (await server.catalog_audit_collections("jpeg_with_raw"))["albums_checked"]["in_album"] == 1  # kept answer
    server._usage_run["done_at"] -= server.PAIR_USAGE_KEEP + 1
    again = await server.catalog_audit_collections("jpeg_with_raw")
    assert again["albums_checked"]["in_album"] == 0
    assert again["first_collections"][0] == "Duplikate › JPEG neben RAW – entfernen (1)"


async def test_transfer_from_jpeg_to_raw_makes_the_jpeg_removable(monkeypatch):
    a = await _pairs_on_mock(monkeypatch)
    a.published = {"j1": ["MHPhotos/Inbox"]}
    dry = await server.jpeg_raw_transfer()
    assert dry["dry_run"] is True and dry["candidates"] == 2 and dry["pairs_with_changes"] == 2
    by_file = {c["jpeg"]: c for c in dry["changes"]}
    assert by_file["IMG_0002.jpg"]["rating"] == 5 and by_file["IMG_0002.jpg"]["keywords"] == ["best"]
    assert by_file["IMG_0001.jpg"]["collections"] == ["Leer"] and by_file["IMG_0001.jpg"]["published"]
    assert a.get_photo("p2").rating == 3  # a dry run changes nothing
    done = await server.jpeg_raw_transfer(confirm=True)
    assert done["applied"] is True and done["raws_changed"] == 2 and done["remaining"] == 0
    assert done["now_removable"] == 1 and done["still_to_check_because"] == {"veröffentlicht": 1}
    raw = a.get_photo("p2")
    assert (raw.rating, raw.flag, raw.keywords, raw.extra["title"]) == (5, "picked", ("portrait", "best"), "Blick")
    assert a.get_photo("p1").rating == 5  # untouched: its JPEG had nothing more
    assert "p1" in a._collections[2].photo_ids
    assert (await server.jpeg_raw_transfer())["nothing_to_do"] is True
    groups = (await server.catalog_audit_collections("jpeg_with_raw"))["first_collections"]
    assert groups == ["Duplikate › JPEG neben RAW – entfernen (1)", "Duplikate › JPEG neben RAW – erst prüfen (1)"]
    log = (await server.list_changes())["changes"][0]
    assert log["tool"] == "jpeg_raw_transfer"


async def test_slow_album_question_runs_in_the_background(monkeypatch):
    """Lightroom needs longer than one call may take: the call says so, the next one picks the answer up."""
    import threading
    a = await _pairs_on_mock(monkeypatch)
    release, calls, real = threading.Event(), [], a.pair_usage

    def slow(*args):
        calls.append(1)
        release.wait(10)
        return real(*args)

    monkeypatch.setattr(a, "pair_usage", slow)
    monkeypatch.setattr(server, "PAIR_USAGE_WAIT", 0.2)
    first = await server.catalog_audit_collections("jpeg_with_raw", confirm=True)
    assert first["albums_check_running"] is True and "applied" not in first
    assert (await server.jpeg_raw_transfer())["albums_check_running"] is True
    release.set()
    monkeypatch.setattr(server, "PAIR_USAGE_WAIT", 5.0)
    dry = await server.catalog_audit_collections("jpeg_with_raw")
    assert dry["albums_checked"] == {"checked": 2, "in_album": 1, "published": 0}
    assert len(calls) == 1  # asked once, the second call picked the answer up
    assert (await server.jpeg_raw_transfer())["candidates"] == 2


async def test_pair_tools_with_a_plug_in_that_cannot_answer(monkeypatch):
    from mhphotos_lightroom_mcp.bridge import BridgeError
    a = await _pairs_on_mock(monkeypatch)

    def old_plugin(*_args):
        raise BridgeError("unknown command: pair_usage")

    monkeypatch.setattr(a, "pair_usage", old_plugin)
    dry = await server.catalog_audit_collections("jpeg_with_raw")
    assert "unknown command" in dry["albums_checked"]["skipped"] and "0.1.31" in dry["albums_checked"]["hint"]
    assert (await server.jpeg_raw_transfer())["code"] == "plugin_error"
    assert server._usage_run is None  # a failed question is not kept
    monkeypatch.setattr(a, "pair_usage", lambda *_a: {"usage": {}, "published_error": "no publish services"})
    partly = (await server.catalog_audit_collections("jpeg_with_raw"))["albums_checked"]
    assert partly["published_not_checked"] == "no publish services" and partly["checked"] == 2
    monkeypatch.delenv("MHPHOTOS_ALLOW_WRITES")
    assert (await server.jpeg_raw_transfer(confirm=True))["code"] == "disabled"


def test_http_service_offers_the_transfer_only_with_writes():
    assert "jpeg_raw_transfer" in http_service.WRITE_TOOLS
    assert "jpeg_raw_transfer" not in http_service.ADDITIVE_TOOLS



# ---------------------------------------------------------------- pairs the strict rule misses, iPhone
def _pairs(an):
    an.finish_pairs()
    return {f["id"]: f for k in ca.PAIR_KINDS for f in an.findings[k]}


def test_pairs_by_name_when_the_second_or_the_camera_differs():
    day = f"{ROOT}/2021/2021-07/2021-07-14"
    an = ca.Analysis()
    an.add(rec("r1", f"{day}/A.ARW", fmt="RAW", cam="ILCE-7M3"))
    an.add(rec("j1", f"{day}/A.JPG", "2021-07-14T10:00:01", fmt="JPG", cam="ILCE-7M3"))  # one second later
    an.add(rec("r2", f"{day}/B.ARW", fmt="RAW", cam="ILCE-7M3", serial="123"))
    an.add(rec("j2", f"{day}/B.JPG", fmt="JPG", cam="Sony ILCE-7M3"))  # camera written differently, no serial
    an.add(rec("r3", f"{day}/C.ARW", "2021-07-14T12:00:00", fmt="RAW"))
    an.add(rec("j3", f"{day}/C.JPG", "2021-07-14T10:00:00", fmt="JPG"))  # two hours off: time zone
    an.add(rec("r4", f"{day}/D.ARW", "2021-07-14T12:00:00", fmt="RAW"))
    an.add(rec("j4", f"{day}/D.JPG", "2021-07-10T09:13:00", fmt="JPG"))  # another day: the counter rolled over
    an.add(rec("r5", f"{day}/E.ARW", fmt="RAW", t=None))
    an.add(rec("j5", f"{day}/E-2.jpg", fmt="JPG", t=None))  # no time at all, copy suffix
    found = _pairs(an)
    assert set(found) == {"j1", "j2", "j3", "j5"}
    assert found["j1"]["match"] == "name" and "check" not in found["j1"]
    assert found["j2"]["raw"]["id"] == "r2" and "check" not in found["j2"]
    assert found["j3"]["check"] and "2 h" in found["j3"]["check_reason"]
    assert found["j5"]["check"] and "Aufnahmezeit fehlt" in found["j5"]["uncertain"]
    assert not ca.transferable({**found["j3"], "jpeg_has": ["rating"]})
    counts = an.summary()["counts"]
    assert counts["jpeg_with_raw"] == 4 and counts["jpeg_with_raw_to_check"] == 2


def test_pair_of_one_moment_under_two_names_needs_a_look():
    day = f"{ROOT}/2010/2010-04/2010-04-05"
    an = ca.Analysis()
    an.add(rec("r", f"{day}/DSC08117.srf", "2010-04-05T14:50:20", fmt="RAW", cam="DSC-F828"))
    an.add(rec("j", f"{day}/2010-04-05_14-50-20_000.jpg", "2010-04-05T14:50:20", fmt="JPG", cam="DSC-F828"))
    # a burst: two RAWs and two JPEGs in one second are not guessed at
    for n in (1, 2):
        an.add(rec(f"br{n}", f"{day}/X{n}.srf", "2010-04-05T15:00:00", fmt="RAW", cam="DSC-F828"))
        an.add(rec(f"bj{n}", f"{day}/Y{n}.jpg", "2010-04-05T15:00:00", fmt="JPG", cam="DSC-F828"))
    found = _pairs(an)
    assert set(found) == {"j"}
    assert found["j"]["match"] == "moment" and found["j"]["check"] and "Dateiname" in found["j"]["check_reason"]


def test_a_raw_file_lightroom_calls_a_jpeg_is_not_the_jpeg_of_a_raw():
    day = f"{ROOT}/2010/2010-04/2010-04-05"
    an = ca.Analysis()
    an.add(rec("r", f"{day}/DSC08124.srf", "2010-04-05T14:50:20", fmt="RAW"))
    an.add(rec("d", f"{day}/DSC08124.dng", "2010-04-05T14:50:20", fmt="JPG"))
    assert not _pairs(an)  # two RAW files of one shot: a copy, whatever Lightroom calls its format


def test_iphone_jpeg_next_to_heic_edited_version_and_live_photo_clip():
    day = "/Volumes/NAS/Fotos/2020-2029/2023/2023-08/2023-08-01"
    an = ca.Analysis()
    an.add(rec("h", f"{day}/IMG_1234.HEIC", "2023-08-01T12:00:00", fmt="HEIC", cam="iPhone 14", size=2_000_000))
    an.add(rec("j", f"{day}/IMG_1234.JPG", "2023-08-01T12:00:00", fmt="JPG", cam="iPhone 14", size=3_000_000))
    an.add(rec("e", f"{day}/IMG_E1234.JPG", "2023-08-01T12:00:00", fmt="JPG", cam="iPhone 14", size=2_500_000))
    # a second copy of the HEIC that Lightroom reports with another format: a duplicate, not its JPEG
    an.add(rec("copy", f"{day}/IMG_1234-2.HEIC", "2023-08-01T12:00:00", fmt="JPG", cam="iPhone 14", size=2_000_100))
    an.add(rec("v", f"{day}/IMG_1234.MOV", None, fmt="VIDEO", cam=None, size=4_000_000))
    an.add(rec("h2", f"{day}/IMG_2000.HEIC", "2023-08-01T13:00:00", fmt="HEIC", cam="iPhone 14"))
    an.add(rec("j2", f"{day}/IMG_2000.JPG", "2023-08-01T13:00:00", fmt="JPG", cam="iPhone 14", r=4))  # has stars
    an.add(rec("film", f"{day}/IMG_3000.MOV", None, fmt="VIDEO", cam=None, size=4_000_000))  # no photo of that name
    an.add(rec("h4", f"{day}/IMG_4000.HEIC", "2023-08-01T14:00:00", fmt="HEIC", cam="iPhone 14"))
    an.add(rec("long", f"{day}/IMG_4000.MOV", None, fmt="VIDEO", cam=None, size=300_000_000))  # a real video
    an.finish_pairs()
    pairs = {f["id"]: f for f in an.findings["heic_with_jpeg"]}
    assert set(pairs) == {"j", "j2"} and pairs["j"]["raw"]["file"] == "IMG_1234.HEIC"
    assert "check" not in pairs["j"] and pairs["j2"]["jpeg_has"] == ["rating"]
    [edited] = an.findings["iphone_edited"]
    assert edited["id"] == "e" and edited["original"]["id"] in ("h", "j")
    [clip] = an.findings["live_photo_video"]
    assert clip["id"] == "v" and clip["photo"]["file"].startswith("IMG_1234")
    summary = an.summary()
    assert summary["counts"]["heic_with_jpeg_to_check"] == 1 and summary["counts"]["heic_with_jpeg_transferable"] == 1
    assert summary["storage"]["freeable_gb"]["heic_with_jpeg"] == round(3_000_000 / 1024 ** 3, 2)
    assert "live_photo_videos_gb" in summary["storage"]
    result = {"findings": an.findings}
    assert [(g["name"], g["photo_ids"]) for g in ca.review_groups(result, "heic_with_jpeg")[0]] == [
        ("JPEG neben HEIC – entfernen", ["j"]), ("JPEG neben HEIC – erst prüfen", ["j2"])]
    assert [g["photo_ids"] for g in ca.review_groups(result, "iphone_edited")[0]] == [["e"], [edited["original"]["id"]]]
    assert ca.review_groups(result, "live_photo_video")[0][0]["photo_ids"] == ["v"]


async def test_cleanup_log_records_checks_collections_and_transfers(monkeypatch):
    await _pairs_on_mock(monkeypatch)
    await server.jpeg_raw_transfer(confirm=True)
    await server.catalog_audit_collections("jpeg_with_raw", confirm=True)
    await server.catalog_audit_start()
    await _finish()
    log = ca.load_log()
    assert [e["what"] for e in log] == ["check", "transfer", "collections", "check"]
    assert log[0]["scope"] == "all" and log[0]["open"]["jpeg_with_raw"] == 2
    assert log[1]["pairs"] == 2 and log[2]["kind"] == "jpeg_with_raw" and log[2]["photos"] >= 1
    plan = await server.cleanup_plan()
    assert plan["log"]["events"][0]["what"] == "check" and len(plan["log"]["events"]) == 4
    ca.log_event("check", scope="all", open={**log[0]["open"], "jpeg_with_raw": 0})
    since = ca.log_progress()["since_first_check"]["open_points"]
    assert since["jpeg_with_raw"] == {"first": 2, "now": 0}


# ---------------------------------------------------------------- resume, quick check, kept fingerprints
async def test_a_stopped_run_goes_on_behind_the_last_photo_read(monkeypatch):
    monkeypatch.setattr(ca, "PAGE", 2)
    monkeypatch.setattr(ca, "RETRY_SECONDS", 0)
    a = server._adapter
    first_pages, real_after = [], a.audit_page_after
    real_page = a.audit_page

    def page(offset, limit, refresh=False, year=None):
        first_pages.append(offset)
        return real_page(offset, limit, refresh, year)

    def dead(*_args):
        raise RuntimeError("Lightroom closed")

    monkeypatch.setattr(a, "audit_page", page)
    monkeypatch.setattr(a, "audit_page_after", dead)
    await server.catalog_audit_start(check_files=True)
    st = await _finish()
    assert st["status"] == "failed" and st["resumable"]["read"] == 2 and st["resumable"]["total"] == 5
    assert st["resumable"]["check_files"] is True

    seen = []

    def after(cursor, limit, refresh=False):
        seen.append((cursor, refresh))
        return real_after(cursor, limit, refresh)

    monkeypatch.setattr(a, "audit_page_after", after)
    again = await server.catalog_audit_start()
    assert again["resumed_from"] == 2 and again["check_files"] is True, "goes on as the stopped run was started"
    st = await _finish()
    assert st["status"] == "done" and "resumable" not in st
    assert first_pages == [0], "the first page is not asked for again"
    assert seen[0] == (2, True) and [c for c, _ in seen] == [2, 4]
    assert st["last_result"]["summary"]["photos_considered"] == 5
    meta = ca.record_store().meta()
    assert meta["count"] == 5 and meta["lids"] is True and ca.partial_store().meta() is None
    assert {r["id"] for r in ca.record_store().read()} == {"p1", "p2", "p3", "p4", "p5"}
    assert all(r["_fs"] == "missing" for r in ca.record_store().read()), "the file check is kept with the record"


async def test_restart_starts_from_the_first_photo(monkeypatch):
    monkeypatch.setattr(ca, "PAGE", 2)
    a = server._adapter
    await server.catalog_audit_start()
    await _finish()
    ca.partial_store().append([{"id": "old", "lid": 1}], cursor=1, read=1, total=5, check_files=False)
    assert (await server.catalog_audit_status())["resumable"]["read"] == 1
    calls, real = [], a.audit_page

    def page(offset, limit, refresh=False, year=None):
        calls.append(offset)
        return real(offset, limit, refresh, year)

    monkeypatch.setattr(a, "audit_page", page)
    started = await server.catalog_audit_start(restart=True)
    assert "resumed_from" not in started
    st = await _finish()
    assert calls == [0] and st["last_result"]["summary"]["photos_considered"] == 5


def test_record_store_drops_a_write_that_was_cut_short(tmp_path):
    store = ca.RecordStore(tmp_path / "partial")
    store.append([{"id": "a"}, {"id": "b"}], cursor=2)
    with open(store.data, "ab") as fh:
        fh.write(b"\x1f\x8b\x08 half a page")
    assert [r["id"] for r in store.read()] == ["a", "b"], "reading stops at the damage"
    store.trim()
    store.append([{"id": "c"}], cursor=3)
    assert [r["id"] for r in store.read()] == ["a", "b", "c"] and store.meta()["cursor"] == 3


async def test_quick_check_reads_only_what_changed(monkeypatch):
    from mhphotos_lightroom_mcp.adapters import Photo
    assert (await server.catalog_audit_start(quick=True))["code"] == "no_full_run"
    assert "whole catalog" in (await server.catalog_audit_start(quick=True, year=2026))["error"]
    a = await _pairs_on_mock(monkeypatch)  # a full run: 7 photos, j1 and j2 are JPEGs next to the RAWs p1 and p2
    full = (await server.catalog_audit_status())["last_result"]
    assert full["summary"]["counts"]["wrong_folder"] == 1 and "quick" not in full

    del a._photos["j1"]  # removed in Lightroom
    a._photos["n1"] = Photo("n1", "IMG_0009.jpg", 0, "none", (), "2026-05-03T09:00:00", "Canon EOS R5")  # imported
    a.moved["p3"] = "/Volumes/NAS/Fotos/2020-2029/2026/2026-05/2026-05-02/IMG_0003.dng"  # dragged to its day
    a._photos["j2"] = dataclasses.replace(a._photos["j2"], rating=0)  # stars carried over, JPEG now plain
    pages, lids = [], []
    real_lids = a.audit_page_lids
    monkeypatch.setattr(a, "audit_page", lambda *args: pages.append(args))
    monkeypatch.setattr(a, "audit_page_lids", lambda wanted: lids.append(list(wanted)) or real_lids(wanted))
    started = await server.catalog_audit_start(quick=True)
    assert started["started"] is True and started["quick"] is True
    st = await _finish()
    assert st["status"] == "done" and pages == [], "no page of the whole catalog is read"
    last = st["last_result"]
    assert last["quick"] is True and last["based_on"] == full["finished_at"]
    assert last["changes"] == {"new": 1, "removed": 1, "read_again": 3, "moved": 1}
    assert len(lids) == 1 and len(lids[0]) == 4, "the new photo and the photos of the pair findings"
    counts = last["summary"]["counts"]
    assert last["summary"]["photos_considered"] == 7 and counts["wrong_folder"] == 0
    assert counts["jpeg_with_raw"] == 1 and counts["jpeg_with_raw_to_check"] == 0
    assert {p["id"] for p in ca.load_snapshot()["photos"]} == {"p1", "p2", "p3", "p4", "p5", "j2", "n1"}
    assert ca.load_log()[-1]["quick"] is True
    # the records of the quick run are the base of the next one
    meta = ca.record_store().meta()
    assert meta["count"] == 7 and meta["full_run"] == full["finished_at"]
    await server.catalog_audit_start(quick=True)
    again = (await _finish())["last_result"]
    assert again["changes"] == {"new": 0, "removed": 0, "read_again": 2, "moved": 0}
    assert again["based_on"] == full["finished_at"]


def test_fingerprints_are_kept_between_runs(tmp_path, monkeypatch):
    for name in ("a.dng", "b.dng"):
        (tmp_path / name).write_bytes(b"same bytes")

    def run():
        an = ca.Analysis()
        an.add(rec("a", f"{tmp_path}/a.dng", size=10))
        an.add(rec("b", f"{tmp_path}/b.dng", size=10))
        an.finish_duplicates()
        return an.findings["duplicates"]

    assert len(run()) == 1 and len(ca.load_fingerprints()) == 2
    monkeypatch.setattr(ca, "fingerprint", lambda _path: pytest.fail("the file was read again"))
    assert len(run()) == 1
    (tmp_path / "b.dng").write_bytes(b"other bytes")  # same size, new change time: must be read again
    with pytest.raises(pytest.fail.Exception):
        run()


def test_video_copy_in_a_date_folder_is_kept_over_the_one_without_date(tmp_path):
    loose, sorted_ = tmp_path / "ohne Datum" / "IMG_1.mov", tmp_path / "2010-2019" / "2016" / "2016-12" / "IMG_1.mov"
    for p in (loose, sorted_):
        p.parent.mkdir(parents=True)
        p.write_bytes(b"clip" * 1000)
    an = ca.Analysis(today="2026-11-03")
    an.add(rec("loose", str(loose), t=None, size=4000, fmt="VIDEO"))
    an.add(rec("sorted", str(sorted_), t=None, size=4000, fmt="VIDEO"))
    an.finish_duplicates()
    [group] = an.findings["duplicates"]
    assert group["keep"]["id"] == "sorted"
    assert [r["id"] for r in group["remove"]] == ["loose"]


async def test_reanalyse_runs_the_kept_records_through_the_rules_again(monkeypatch):
    assert (await server.catalog_audit_start(reanalyse=True))["code"] == "no_records"
    assert "whole catalog" in (await server.catalog_audit_start(reanalyse=True, year=2026))["error"]
    a = await _pairs_on_mock(monkeypatch)
    full = (await server.catalog_audit_status())["last_result"]
    for name in ("audit_page", "audit_page_after", "audit_page_lids", "audit_index", "audit_scan"):
        monkeypatch.setattr(a, name, lambda *args: pytest.fail("Lightroom must not be asked"))
    # a rule changed with an update: nothing counts as a pair any more
    monkeypatch.setattr(ca.Analysis, "finish_pairs", lambda self: None)
    started = await server.catalog_audit_start(reanalyse=True)
    assert started["started"] is True and started["reanalyse"] is True
    st = await _finish()
    last = st["last_result"]
    assert st["status"] == "done" and last["reanalysed"] is True and last["based_on"] == full["finished_at"]
    assert last["summary"]["photos_considered"] == full["summary"]["photos_considered"]
    assert full["summary"]["counts"]["jpeg_with_raw"] == 2 and last["summary"]["counts"]["jpeg_with_raw"] == 0
    assert ca.record_store().meta()["finished_at"] == full["finished_at"], "the records stay as they were"


def test_a_dng_that_lightroom_calls_jpeg_is_not_the_jpeg_of_another_raw():
    an = ca.Analysis()
    day = f"{ROOT}/2022/2022-12"
    an.add(rec("raw", f"{day}/IMG_0988.DNG", "2022-12-17T11:15:00", fmt="DNG", cam="iPhone 14", size=30_000_000))
    an.add(rec("copy", f"{day}/2022-12-17_11-15-00_887.dng", "2022-12-17T11:15:00", fmt="JPG", cam="iPhone 14",
               size=3_000_000))
    an.add(rec("raw2", f"{day}/IMG_0990.DNG", "2022-12-17T12:10:56", fmt="DNG", cam="iPhone 14", size=30_000_000))
    an.add(rec("copy2", f"{day}/IMG_0990-2.dng", "2022-12-17T12:10:56", fmt="JPG", cam="iPhone 14", size=3_000_000))
    assert not _pairs(an)


def test_windows_paths_are_read_like_mac_paths():
    an = ca.Analysis()
    an.add(rec("ok", r"Z:\Fotos\2020-2029\2021\2021-07\2021-07-14\a.dng"))
    an.add(rec("bad", r"Z:\Fotos\2020-2029\2019\2019-01\2019-01-01\b.dng"))
    assert [f["id"] for f in an.findings["wrong_folder"]] == ["bad"]
    assert an.findings["wrong_folder"][0]["folder"] == "2019/2019-01/2019-01-01"

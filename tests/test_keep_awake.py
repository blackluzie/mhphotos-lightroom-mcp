"""Long jobs keep the Mac awake with caffeinate (macOS only, tied to the service's process)."""

import os
import subprocess

import pytest
from mhphotos_lightroom_mcp import catalog_audit as ca
from mhphotos_lightroom_mcp import keep_awake


class FakeProc:
    def __init__(self, args, **_kw):
        self.args, self.ended = args, []

    def terminate(self):
        self.ended.append("terminate")

    def wait(self, timeout=None):
        self.ended.append("wait")

    def kill(self):
        self.ended.append("kill")


@pytest.fixture
def mac(monkeypatch):
    started = []

    def popen(args, **kw):
        started.append(FakeProc(args, **kw))
        return started[-1]

    monkeypatch.setattr(keep_awake.sys, "platform", "darwin")
    monkeypatch.setattr(keep_awake.shutil, "which", lambda _name: "/usr/bin/caffeinate")
    monkeypatch.setattr(keep_awake.subprocess, "Popen", popen)
    return started


def test_caffeinate_runs_for_the_block_and_is_tied_to_this_process(mac):
    with keep_awake.awake() as held:
        assert held is True
        [proc] = mac
        assert proc.args == ["/usr/bin/caffeinate", "-di", "-w", str(os.getpid())] and proc.ended == []
    assert proc.ended == ["terminate", "wait"]


def test_ends_even_when_the_job_fails_or_caffeinate_hangs(mac, monkeypatch):
    with pytest.raises(RuntimeError), keep_awake.awake():
        raise RuntimeError("job failed")
    assert mac[0].ended == ["terminate", "wait"]

    def stuck(self, timeout=None):
        raise subprocess.TimeoutExpired("caffeinate", timeout)

    monkeypatch.setattr(FakeProc, "wait", stuck)
    with keep_awake.awake():
        pass
    assert mac[1].ended == ["terminate", "kill"]


def test_off_on_other_systems_by_switch_or_without_caffeinate(mac, monkeypatch):
    monkeypatch.setenv("MHPHOTOS_KEEP_AWAKE", "0")
    with keep_awake.awake() as held:
        assert held is False
    monkeypatch.delenv("MHPHOTOS_KEEP_AWAKE")
    monkeypatch.setattr(keep_awake.sys, "platform", "linux")
    assert keep_awake.start() is None
    monkeypatch.setattr(keep_awake.sys, "platform", "darwin")

    def missing(*_a, **_kw):
        raise FileNotFoundError("caffeinate")

    monkeypatch.setattr(keep_awake.subprocess, "Popen", missing)
    assert keep_awake.start() is None and mac == []
    keep_awake.stop(None)  # nothing to stop is fine


def test_catalog_check_holds_the_mac_awake_and_says_so(mac):
    page = {"total": 0, "next_offset": 0, "photos": []}
    job = ca.Job(lambda _offset, _limit, _refresh: page, None, False).start()
    job.thread.join(timeout=10)
    assert job.status()["status"] == "done" and job.status()["keep_awake"] is True
    assert mac[0].ended == ["terminate", "wait"]


def test_windows_asks_for_no_sleep_and_takes_it_back():
    calls = []

    def set_state(flags):
        calls.append(flags)
        return 1

    held = keep_awake._windows_start(set_state)
    assert held and calls == [keep_awake.ES_CONTINUOUS | keep_awake.ES_SYSTEM_REQUIRED | keep_awake.ES_DISPLAY_REQUIRED]
    keep_awake.stop(held)
    assert calls[-1] == keep_awake.ES_CONTINUOUS and len(calls) == 2
    assert keep_awake._windows_start(lambda flags: 0) is None  # Windows refused

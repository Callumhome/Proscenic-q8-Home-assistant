"""Tests for live-map auto-start transitions (offline, fake clock)."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "proscenic_q8"
spec = importlib.util.spec_from_file_location(
    "auto_start", ROOT / "services" / "auto_start.py"
)
auto = importlib.util.module_from_spec(spec)
sys.modules["auto_start"] = auto
spec.loader.exec_module(auto)


class FakeManager:
    def __init__(self):
        self.running = False
        self.starts = 0
        self.stops = 0
        self.fail_start = False

    def start(self, **kwargs):
        if self.fail_start:
            raise ValueError("credentials incomplete")
        self.starts += 1
        self.running = True
        return {"running": True}

    def stop(self):
        self.stops += 1
        self.running = False
        return {"running": False}

    def status(self):
        return {"running": self.running}


class Harness:
    def __init__(self, enabled=True):
        self.state = "charging"
        self.now = 1000.0
        self.manager = FakeManager()
        self.watcher = auto.AutoStartWatcher(
            enabled=enabled,
            status_provider=lambda: self.state,
            manager=self.manager,
            start_kwargs={"device_id": "d", "device_ip": "192.0.2.10"},
            poll_interval=20,
            stop_delay=120,
            clock=lambda: self.now,
        )

    def tick(self, state, advance=20):
        self.state = state
        self.now += advance
        return self.watcher.tick()


def test_start_on_cleaning_no_double_start():
    h = Harness()
    h.tick("charging")
    assert h.manager.starts == 0
    h.watcher._status_provider = lambda: h.state
    h.tick("cleaning")
    assert h.manager.starts == 1 and h.manager.running
    h.tick("cleaning")
    h.tick("returning")
    assert h.manager.starts == 1
    assert h.watcher.status()["last_action"] == "auto_start"
    assert h.watcher.status()["last_state"] == "returning"


def test_keep_through_paused_and_offline():
    h = Harness()
    h.tick("cleaning")
    h.tick("paused", advance=600)
    h.tick("offline", advance=600)
    h.tick("unknown", advance=600)
    assert h.manager.running and h.manager.stops == 0


def test_stop_after_sustained_charging():
    h = Harness()
    h.tick("cleaning")
    h.tick("charging")            # idle timer starts
    h.tick("charging", advance=100)
    assert h.manager.running      # not yet 120s sustained
    h.tick("charging", advance=30)
    assert not h.manager.running and h.manager.stops == 1
    assert h.watcher.status()["last_action"] == "auto_stop"


def test_idle_timer_resets_if_cleaning_resumes():
    h = Harness()
    h.tick("cleaning")
    h.tick("stopped")
    h.tick("stopped", advance=100)
    h.tick("cleaning")            # resumes: timer cleared, already running
    assert h.manager.starts == 1
    h.tick("charging")
    h.tick("charging", advance=100)
    assert h.manager.running
    h.tick("charging", advance=30)
    assert not h.manager.running


def test_manual_stop_suppresses_until_next_clean():
    h = Harness()
    h.tick("cleaning")
    assert h.manager.running
    h.manager.stop()              # endpoint also calls watcher.manual_stop()
    h.watcher.manual_stop()
    assert h.watcher.status()["suppressed"] is True
    h.tick("cleaning")
    h.tick("paused")
    h.tick("cleaning")
    assert h.manager.starts == 1 and not h.manager.running
    h.tick("charging")            # clean ends: suppression clears
    assert h.watcher.status()["suppressed"] is False
    h.tick("cleaning")            # next clean auto-starts again
    assert h.manager.starts == 2 and h.manager.running


def test_manual_start_clears_suppression():
    h = Harness()
    h.watcher.manual_stop()
    h.watcher.manual_start()
    assert h.watcher.status()["suppressed"] is False


def test_offline_and_provider_errors_are_resilient():
    h = Harness()
    h.watcher._status_provider = lambda: (_ for _ in ()).throw(RuntimeError("cloud down"))
    assert h.watcher.tick() == "offline"
    assert h.manager.starts == 0
    h.watcher._status_provider = lambda: h.state
    h.tick("cleaning")
    assert h.manager.running


def test_start_failure_retries_next_poll():
    h = Harness()
    h.manager.fail_start = True
    h.tick("cleaning")
    assert not h.manager.running
    assert "auto_start_failed" in h.watcher.status()["last_action"]
    h.manager.fail_start = False
    h.tick("cleaning")
    assert h.manager.running


def test_disabled_never_starts():
    h = Harness(enabled=False)
    h.tick("cleaning")
    assert h.manager.starts == 0
    assert h.watcher.status()["enabled"] is False
    h.watcher.start_watching()    # no-op, no thread
    assert h.watcher.status()["watcher_running"] is False

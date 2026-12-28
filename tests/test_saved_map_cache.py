"""Offline tests for the saved-map fallback cache (no network)."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "proscenic_q8"
spec = importlib.util.spec_from_file_location(
    "saved_map_cache", ROOT / "services" / "saved_map_cache.py"
)
module = importlib.util.module_from_spec(spec)
sys.modules["saved_map_cache"] = module
spec.loader.exec_module(module)
SavedMapCache = module.SavedMapCache


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_success_is_cached_until_ttl_expires():
    clock = FakeClock()
    calls = []

    def fetch():
        calls.append(clock.now)
        return b"png-%d" % len(calls)

    cache = SavedMapCache(fetch, ttl_seconds=900, clock=clock)
    assert cache.get() == b"png-1"
    clock.now = 899
    assert cache.get() == b"png-1"
    assert len(calls) == 1
    clock.now = 901
    assert cache.get() == b"png-2"
    assert len(calls) == 2


def test_failure_is_not_retried_immediately():
    clock = FakeClock()
    calls = []

    def fetch():
        calls.append(clock.now)
        raise RuntimeError("cloud unavailable")

    cache = SavedMapCache(fetch, failure_ttl_seconds=60, clock=clock)
    with pytest.raises(RuntimeError):
        cache.get()
    clock.now = 30
    with pytest.raises(RuntimeError):
        cache.get()
    assert len(calls) == 1
    clock.now = 61
    with pytest.raises(RuntimeError):
        cache.get()
    assert len(calls) == 2


def test_stale_map_is_served_when_refresh_fails():
    clock = FakeClock()
    outcomes = [b"good-png", RuntimeError("cloud unavailable")]

    def fetch():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    cache = SavedMapCache(fetch, ttl_seconds=900, failure_ttl_seconds=60, clock=clock)
    assert cache.get() == b"good-png"
    clock.now = 1000
    # Refresh fails: the dashboard keeps the last good map.
    assert cache.get() == b"good-png"
    clock.now = 1030
    assert cache.get() == b"good-png"
    assert outcomes == []


def test_empty_render_counts_as_failure():
    clock = FakeClock()
    cache = SavedMapCache(lambda: b"", clock=clock)
    with pytest.raises(ValueError):
        cache.get()

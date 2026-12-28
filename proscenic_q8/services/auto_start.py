"""Auto-start the P2P live map while the Q8 is cleaning.

A background watcher polls the robot's cloud status (read-only; it never
sends robot commands) and drives the live-map manager:

* start the stream when the Q8 is cleaning or returning to dock;
* keep it running through paused;
* stop it after charging/stopped has been sustained for STOP_DELAY, so
  the final path and docking are captured;
* a manual stop suppresses auto-restart until the current clean ends
  (state reaches charging/stopped), so the next clean starts afresh.

Cloud errors are treated as "offline": the watcher backs off to the next
poll and never crashes the app or stops a running stream on a blip.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

POLL_INTERVAL = 20.0  # seconds between cloud status polls
STOP_DELAY = 120.0  # sustained charging/stopped before auto-stop

ACTIVE_STATES = {"cleaning", "returning"}
IDLE_STATES = {"charging", "stopped"}


class AutoStartWatcher:
    """Poll robot state and start/stop the live-map manager to match."""

    def __init__(
        self,
        *,
        enabled: bool,
        status_provider: Callable[[], str],
        manager: Any,
        start_kwargs: dict[str, Any],
        poll_interval: float = POLL_INTERVAL,
        stop_delay: float = STOP_DELAY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._enabled = enabled
        self._status_provider = status_provider
        self._manager = manager
        self._start_kwargs = dict(start_kwargs)
        self._poll_interval = poll_interval
        self._stop_delay = stop_delay
        self._clock = clock
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_state: str | None = None
        self._last_action: str | None = None
        self._suppressed = False
        self._idle_since: float | None = None
        self._we_started = False

    # -- lifecycle ------------------------------------------------------

    def start_watching(self) -> None:
        """Start the watcher thread (idempotent; no-op when disabled)."""
        if not self._enabled:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, name="q8_live_auto_start", daemon=True
            )
            self._thread.start()

    def stop_watching(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as err:  # never take the app down
                _LOGGER.warning("Live-map auto-start tick failed: %s", err)
            self._stop_event.wait(self._poll_interval)

    # -- manual override --------------------------------------------------

    def manual_stop(self) -> None:
        """Suppress auto-restart until the current clean has ended."""
        with self._lock:
            self._suppressed = True
            self._we_started = False
            self._idle_since = None
            self._last_action = "manual_stop"

    def manual_start(self) -> None:
        """A manual start clears any suppression."""
        with self._lock:
            self._suppressed = False
            self._last_action = "manual_start"

    # -- state machine ----------------------------------------------------

    def _running(self) -> bool:
        try:
            return bool(self._manager.status().get("running"))
        except Exception:
            return False

    def tick(self) -> str:
        """One poll + transition. Returns the observed robot state."""
        try:
            state = str(self._status_provider() or "unknown").lower()
        except Exception as err:
            _LOGGER.debug("Live-map auto-start status poll failed: %s", err)
            state = "offline"

        with self._lock:
            self._last_state = state
            if not self._enabled:
                return state

            if state in IDLE_STATES:
                # The clean (if any) is over: suppression resets so the
                # next clean auto-starts again.
                self._suppressed = False
                if self._running():
                    now = self._clock()
                    if self._idle_since is None:
                        self._idle_since = now
                    elif now - self._idle_since >= self._stop_delay:
                        self._idle_since = None
                        self._we_started = False
                        self._last_action = "auto_stop"
                        self._manager.stop()
                else:
                    self._idle_since = None
                return state

            if state in ACTIVE_STATES:
                self._idle_since = None
                if not self._suppressed and not self._running():
                    try:
                        self._manager.start(**self._start_kwargs)
                    except Exception as err:
                        # e.g. credentials/IP not configured yet; retry
                        # on the next poll rather than crashing.
                        self._last_action = f"auto_start_failed: {err}"[:200]
                        _LOGGER.warning("Live-map auto-start failed: %s", err)
                    else:
                        self._we_started = True
                        self._last_action = "auto_start"
                return state

            # paused / unknown / offline: keep any running stream as-is
            # and do not count towards the stop delay.
            if state == "paused":
                self._idle_since = None
            return state

    # -- reporting ----------------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "watcher_running": bool(
                    self._thread is not None and self._thread.is_alive()
                ),
                "last_state": self._last_state,
                "last_action": self._last_action,
                "suppressed": self._suppressed,
            }

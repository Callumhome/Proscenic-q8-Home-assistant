"""Cached saved-map PNG for the dashboard when no live frame exists yet.

Home Assistant's Generic Camera polls the render endpoint every few
seconds. Fetching the saved map from Tuya's cloud on every poll would
hammer the cloud API, so a successful render is reused for a while and
a failed fetch is not retried immediately. If a refresh fails after a
map was fetched successfully, the stale copy is served rather than
letting the dashboard card go unavailable.
"""

import threading
import time


class SavedMapCache:
    """Thread-safe TTL cache around a callable returning PNG bytes."""

    def __init__(self, fetch, ttl_seconds=900, failure_ttl_seconds=60, clock=time.monotonic):
        self._fetch = fetch
        self._ttl = ttl_seconds
        self._failure_ttl = failure_ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._png = None
        self._expires_at = 0.0
        self._retry_after = 0.0
        self._last_error = None

    def version(self):
        """Identity of the cached PNG without fetching, or None if empty.

        Lets the MJPEG stream notice a refreshed saved map without
        triggering a cloud fetch just to check.
        """
        with self._lock:
            if self._png is None:
                return None
            return (id(self._png), len(self._png))

    def get(self) -> bytes:
        """Return the saved-map PNG, fetching/refreshing only when due.

        Raises the fetch error only when no copy has ever been fetched.
        """
        with self._lock:
            now = self._clock()
            if self._png is not None and now < self._expires_at:
                return self._png
            if now < self._retry_after:
                if self._png is not None:
                    return self._png
                raise self._last_error
            try:
                png = self._fetch()
            except Exception as err:
                self._last_error = err
                self._retry_after = now + self._failure_ttl
                if self._png is not None:
                    return self._png
                raise
            if not png:
                err = ValueError("Saved map render returned no image.")
                self._last_error = err
                self._retry_after = now + self._failure_ttl
                if self._png is not None:
                    return self._png
                raise err
            self._png = png
            self._expires_at = now + self._ttl
            self._retry_after = 0.0
            self._last_error = None
            return png

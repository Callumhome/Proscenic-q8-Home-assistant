"""MJPEG live-map stream for Home Assistant.

Home Assistant's picture-entity card only refreshes a still-image
camera about every 10 seconds, so the PNG live-render endpoint looks
steppy even though the robot pushes new map data roughly every 3 s.
This module serves the same render as a multipart MJPEG stream (up to
~5 fps) that can be used as a Generic Camera Stream Source (or an
MJPEG IP Camera), with the robot icon interpolated between updates.

Frames are only re-rendered when something changed: a new streamed
file, an interpolation tick while the icon is gliding, or a heartbeat
repeat of the last frame so the connection (and HA) stays happy.
Before the first live frame the cached saved map is streamed; if that
is unavailable too, a generated placeholder keeps the stream up
instead of HA marking the camera unavailable.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from typing import Any, AsyncIterator, Awaitable, Callable

BOUNDARY = "frame"
MEDIA_TYPE = f"multipart/x-mixed-replace; boundary={BOUNDARY}"
MAX_FPS = 5.0
HEARTBEAT_SECONDS = 2.0


class MapFrameSource:
    """JPEG frames from the live manager, saved-map cache, or placeholder.

    ``render()`` is synchronous and may block briefly (rendering, or a
    saved-map cloud fetch on a cold cache), so the async generator runs
    it in a thread. A small cache keyed by frame version (plus the
    interpolation tick while moving) keeps multiple stream clients
    from rendering the same frame repeatedly.
    """

    def __init__(self, manager: Any, saved_map_cache: Any) -> None:
        self._manager = manager
        self._saved_map_cache = saved_map_cache
        self._lock = threading.Lock()
        self._cached_key: Any = None
        self._cached_frame: tuple[bytes, str] | None = None
        self._saved_jpeg_key: Any = None
        self._saved_jpeg: bytes | None = None
        self._placeholder: bytes | None = None

    def version(self) -> Any:
        """Cheap identity of what ``render()`` would serve right now."""
        live = self._manager.frame_version()
        if live is not None:
            return ("live", live)
        saved = self._saved_map_cache.version()
        if saved is not None:
            return ("saved", saved)
        return ("placeholder", None)

    def moving(self) -> bool:
        """True while the robot icon is interpolating (live frames only)."""
        return self.version()[0] == "live" and self._manager.icon_moving()

    def render(self) -> tuple[bytes, str]:
        """Return (jpeg_bytes, source) where source is live/saved/placeholder."""
        version = self.version()
        # While the icon glides, each 5 fps tick is a distinct frame;
        # otherwise the version alone identifies the frame.
        tick = int(time.monotonic() * MAX_FPS) if self.moving() else None
        key = (version, tick)
        with self._lock:
            if self._cached_frame is not None and self._cached_key == key:
                return self._cached_frame
            frame = self._render_uncached(version[0])
            # Never cache the placeholder: the next heartbeat should
            # retry the saved map (its cache failure TTL prevents
            # hammering the cloud) and pick it up once available.
            if frame[1] != "placeholder":
                self._cached_key = key
                self._cached_frame = frame
            return frame

    def _render_uncached(self, source: str) -> tuple[bytes, str]:
        from services.map_renderer import png_to_jpeg, render_placeholder_jpeg

        if source == "live":
            try:
                jpeg = self._manager.render_jpeg()
            except Exception:  # noqa: BLE001 - stream must stay up on a bad frame
                jpeg = None
            if jpeg is not None:
                return jpeg, "live"
            source = "saved"  # fall through to the fallback chain
        if source in ("saved", "placeholder"):
            # "placeholder" here just means the saved cache is cold;
            # still try fetching it (failure TTL prevents hammering).
            try:
                png = self._saved_map_cache.get()
            except Exception:  # noqa: BLE001 - placeholder below
                png = None
            if png:
                digest = hashlib.sha256(png).hexdigest()
                if self._saved_jpeg is None or self._saved_jpeg_key != digest:
                    self._saved_jpeg = png_to_jpeg(png)
                    self._saved_jpeg_key = digest
                return self._saved_jpeg, "saved"
        if self._placeholder is None:
            self._placeholder = render_placeholder_jpeg()
        return self._placeholder, "placeholder"


def _chunk(jpeg: bytes) -> bytes:
    header = (
        f"--{BOUNDARY}\r\n"
        "Content-Type: image/jpeg\r\n"
        f"Content-Length: {len(jpeg)}\r\n"
        "\r\n"
    ).encode("ascii")
    return header + jpeg + b"\r\n"


async def mjpeg_frames(
    source: MapFrameSource,
    *,
    fps: float = MAX_FPS,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    max_frames: int | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[bytes]:
    """Yield MJPEG chunks at up to ``fps``, heartbeating when idle.

    A frame is sent immediately, then again whenever the frame version
    changes or the icon is interpolating; otherwise the last frame is
    repeated every ``heartbeat_seconds``. While serving the saved map
    or placeholder, each heartbeat re-renders so the stream picks up
    the live map (or a recovered saved map) without reconnecting.
    Cancellation (client disconnect) simply ends the generator; no
    threads are owned here — renders run via ``asyncio.to_thread``.
    """
    interval = 1.0 / max(0.1, min(fps, MAX_FPS))
    sent = 0
    last_version: Any = None
    last_frame: bytes | None = None
    last_sent_at = 0.0
    while max_frames is None or sent < max_frames:
        now = clock()
        version = source.version()
        heartbeat_due = last_frame is not None and now - last_sent_at >= heartbeat_seconds
        changed = version != last_version
        if last_frame is None or changed or source.moving() or heartbeat_due:
            if heartbeat_due and not changed and not source.moving() \
                    and version[0] == "live" and last_frame is not None:
                frame = last_frame  # idle live frame: repeat, don't re-render
            else:
                jpeg, _source = await asyncio.to_thread(source.render)
                frame = _chunk(jpeg)
            yield frame
            sent += 1
            last_frame = frame
            last_version = version
            last_sent_at = clock()
            if max_frames is not None and sent >= max_frames:
                return
        await sleep(interval)

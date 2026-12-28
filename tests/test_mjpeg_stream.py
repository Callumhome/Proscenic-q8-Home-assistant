"""Offline tests for the MJPEG stream + icon interpolation (no network)."""

import asyncio
import importlib.util
import io
import struct
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "proscenic_q8"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


services = types.ModuleType("services")
services.__path__ = [str(ROOT / "services")]
sys.modules["services"] = services
_load("services.mobile_credentials", ROOT / "services" / "mobile_credentials.py")
mr = _load("services.map_renderer", ROOT / "services" / "map_renderer.py")
p2p = _load("services.p2p_live", ROOT / "services" / "p2p_live.py")
smc = _load("services.saved_map_cache", ROOT / "services" / "saved_map_cache.py")
ls = _load("services.live_stream", ROOT / "services" / "live_stream.py")


def _path_file(points):
    header = bytearray(13)
    struct.pack_into(">H", header, 7, len(points))
    return bytes(header) + b"".join(struct.pack(">hh", x, y) for x, y in points)


def _synthetic_map(width=40, height=30):
    import lz4.block

    grid = bytearray(width * height)
    room_bytes = [0x0F, 0x17, 0x1F, 0x2F]
    for row in range(5, 25):
        for col in range(5, 35):
            quadrant = (row >= 15) * 2 + (col >= 20)
            grid[row * width + col] = room_bytes[quadrant]
    compressed = lz4.block.compress(bytes(grid), store_size=False)
    header = struct.pack(
        ">12H", 1, 1, width, height, 100, 150, 5, 100, 100,
        0, len(grid), len(compressed),
    )
    return header + compressed


# ── interpolation math ──────────────────────────────────────────────


def test_interpolation_extrapolates_and_clamps():
    # Moving +3 cells per 3 s sample interval (1 cell/s).
    previous = (10.0, 10.0, 0.0)
    current = (13.0, 10.0, 3.0)
    pos, heading, moving = p2p.interpolated_robot_position(previous, current, 4.5)
    assert pos == (14.5, 10.0) and heading == (1.0, 0.0) and moving is True
    # Capped at one interval ahead, then frozen (not moving).
    pos, _h, moving = p2p.interpolated_robot_position(previous, current, 8.0)
    assert pos == (16.0, 10.0) and moving is False
    # Stale data: back to the last reported position.
    pos, _h, moving = p2p.interpolated_robot_position(previous, current, 9.1)
    assert pos == (13.0, 10.0) and moving is False


def test_interpolation_snaps_without_velocity():
    current = (13.0, 10.0, 3.0)
    assert p2p.interpolated_robot_position(None, current, 4.0) == (
        (13.0, 10.0), None, False,
    )
    # Stationary and implausibly fast samples do not extrapolate.
    still = (13.0, 10.0, 0.0)
    assert p2p.interpolated_robot_position(still, current, 4.0)[0] == (13.0, 10.0)
    teleport = (0.0, 10.0, 2.9)
    pos, heading, moving = p2p.interpolated_robot_position(teleport, current, 4.0)
    assert pos == (13.0, 10.0) and heading is None and moving is False


def test_manager_samples_snap_on_turn_jump_and_new_clean(monkeypatch):
    manager = p2p.LiveMapManager()
    clock = [1000.0]
    monkeypatch.setattr(p2p.time, "monotonic", lambda: clock[0])
    manager._on_file("map.bin.stream", _synthetic_map())
    # Robot cells: (15,15) then (20,15) — x = col*10-100, y = 150-row*10.
    manager._on_file("cleanPath.bin.stream", _path_file([(50, 0)] * 10))
    assert manager._robot_current[:2] == (15.0, 15.0)
    clock[0] += 3
    manager._on_file("cleanPath.bin.stream", _path_file([(50, 0)] * 9 + [(100, 0)]))
    assert manager._robot_prev[:2] == (15.0, 15.0)
    assert manager.icon_moving(clock[0] + 1) is True
    # Sharp turn back west: previous sample dropped, icon snaps.
    clock[0] += 3
    manager._on_file("cleanPath.bin.stream", _path_file([(100, 0)] * 9 + [(50, 0)]))
    assert manager._robot_prev is None
    assert manager._robot_current[:2] == (15.0, 15.0)
    # New clean: path shrinks a lot, samples reset.
    clock[0] += 3
    manager._on_file("cleanPath.bin.stream", _path_file([(100, 0)] * 10))
    clock[0] += 3
    manager._on_file("cleanPath.bin.stream", _path_file([(150, 0)] * 2))
    assert manager._robot_prev is None
    assert manager._robot_current[:2] == (25.0, 15.0)


# ── rendering ───────────────────────────────────────────────────────


def test_render_live_map_jpeg_and_override():
    from PIL import Image

    map_bytes = _synthetic_map()
    clean = _path_file([(0, 50), (50, 25), (100, 0)])
    jpeg = mr.render_live_map(map_bytes, clean, None, image_format="JPEG")
    assert jpeg[:2] == b"\xff\xd8"  # JPEG SOI
    image = Image.open(io.BytesIO(jpeg))
    assert image.format == "JPEG" and image.mode == "RGB"
    # Override position renders without error and changes the frame.
    moved = mr.render_live_map(
        map_bytes, clean, None,
        robot_override=(10.0, 10.0), heading_override=(1.0, 0.0),
        image_format="JPEG",
    )
    assert moved[:2] == b"\xff\xd8" and moved != jpeg
    # Saved map + PNG->JPEG conversion + placeholder are valid JPEGs.
    assert mr.render_saved_map(map_bytes, image_format="JPEG")[:2] == b"\xff\xd8"
    assert mr.png_to_jpeg(mr.render_saved_map(map_bytes))[:2] == b"\xff\xd8"
    placeholder = mr.render_placeholder_jpeg()
    assert placeholder[:2] == b"\xff\xd8"
    assert Image.open(io.BytesIO(placeholder)).size == (640, 480)


def test_manager_render_jpeg_and_version():
    manager = p2p.LiveMapManager()
    assert manager.frame_version() is None and manager.render_jpeg() is None
    manager._on_file("map.bin.stream", _synthetic_map())
    manager._on_file("cleanPath.bin.stream", _path_file([(0, 50), (100, 0)]))
    version = manager.frame_version()
    assert version is not None and ("cleanPath.bin.stream", 1) in version
    assert manager.render_jpeg()[:2] == b"\xff\xd8"
    manager._on_file("cleanPath.bin.stream", _path_file([(0, 50), (110, 0)]))
    assert manager.frame_version() != version


# ── frame source fallback ───────────────────────────────────────────


def test_frame_source_placeholder_then_saved_then_live():
    manager = p2p.LiveMapManager()
    saved_png = mr.render_saved_map(_synthetic_map())
    outcomes = [RuntimeError("cloud down"), saved_png]
    cache = smc.SavedMapCache(
        lambda: (_ for _ in ()).throw(outcomes.pop(0))
        if isinstance(outcomes[0], Exception) else outcomes.pop(0),
        failure_ttl_seconds=0,
    )
    source = ls.MapFrameSource(manager, cache)
    jpeg, kind = source.render()
    assert kind == "placeholder" and jpeg[:2] == b"\xff\xd8"
    # Placeholder is not cached: the next render retries and gets saved.
    jpeg, kind = source.render()
    assert kind == "saved" and jpeg[:2] == b"\xff\xd8"
    assert source.version()[0] == "saved"
    # Once a live frame streams, it wins over the saved map.
    manager._on_file("map.bin.stream", _synthetic_map())
    manager._on_file("cleanPath.bin.stream", _path_file([(0, 50), (100, 0)]))
    jpeg, kind = source.render()
    assert kind == "live" and jpeg[:2] == b"\xff\xd8"
    assert source.version()[0] == "live"


# ── MJPEG generator ─────────────────────────────────────────────────


class _FakeSource:
    def __init__(self):
        self.ver = ("live", 1)
        self.is_moving = False
        self.renders = 0

    def version(self):
        return self.ver

    def moving(self):
        return self.is_moving

    def render(self):
        self.renders += 1
        return b"\xff\xd8fake-jpeg-%d\xff\xd9" % self.renders, "live"


def test_mjpeg_framing_and_content_type():
    assert ls.MEDIA_TYPE == "multipart/x-mixed-replace; boundary=frame"
    source = _FakeSource()

    async def collect():
        chunks = []
        async for chunk in ls.mjpeg_frames(source, max_frames=1):
            chunks.append(chunk)
        return chunks

    (chunk,) = asyncio.run(collect())
    header, _, body = chunk.partition(b"\r\n\r\n")
    assert header.startswith(b"--frame\r\nContent-Type: image/jpeg\r\n")
    assert b"Content-Length: " in header
    assert body.startswith(b"\xff\xd8") and chunk.endswith(b"\r\n")
    declared = int(header.split(b"Content-Length: ")[1])
    assert declared == len(body) - 2  # minus trailing CRLF


def test_mjpeg_heartbeat_repeats_without_rerender_and_change_rerenders():
    source = _FakeSource()
    now = [0.0]

    async def fake_sleep(seconds):
        now[0] += seconds
        if now[0] >= 2.0:
            source.ver = ("live", 2)  # robot pushed a new frame

    async def collect():
        chunks = []
        async for chunk in ls.mjpeg_frames(
            source, heartbeat_seconds=1.0, max_frames=3,
            sleep=fake_sleep, clock=lambda: now[0],
        ):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(collect())
    # Frame 1, heartbeat repeat of frame 1, then the changed frame 2.
    assert chunks[0] == chunks[1]
    assert chunks[2] != chunks[0]
    assert source.renders == 2  # heartbeat did not re-render


def test_mjpeg_moving_rerenders_each_tick():
    source = _FakeSource()
    source.is_moving = True
    now = [0.0]

    async def fake_sleep(seconds):
        now[0] += seconds

    async def collect():
        chunks = []
        async for chunk in ls.mjpeg_frames(
            source, max_frames=3, sleep=fake_sleep, clock=lambda: now[0],
        ):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(collect())
    assert len(set(chunks)) == 3 and source.renders == 3


def test_manager_map_refresh_does_not_clear_velocity(monkeypatch):
    manager = p2p.LiveMapManager()
    clock = [2000.0]
    monkeypatch.setattr(p2p.time, "monotonic", lambda: clock[0])
    manager._on_file("cleanPath.bin.stream", _path_file([(50, 0)] * 10))
    manager._on_file("map.bin.stream", _synthetic_map())  # path arrived first
    assert manager._robot_current[:2] == (15.0, 15.0)
    clock[0] += 3
    manager._on_file("cleanPath.bin.stream", _path_file([(50, 0)] * 9 + [(100, 0)]))
    assert manager._robot_prev[:2] == (15.0, 15.0)
    # Map refresh alone (same path) must not disturb the samples.
    clock[0] += 1
    manager._on_file("map.bin.stream", _synthetic_map())
    assert manager._robot_prev[:2] == (15.0, 15.0)
    assert manager._robot_current == (20.0, 15.0, 2003.0)
    assert manager.icon_moving(2004.0) is True

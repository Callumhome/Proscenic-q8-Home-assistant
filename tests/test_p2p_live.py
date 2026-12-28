"""Offline tests for the P2P live map (no network, no secrets)."""

import importlib.util
import io
import json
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


# ── STUN ────────────────────────────────────────────────────────────


def test_stun_build_parse_integrity():
    key = b"ice-password"
    txid = b"\x01" * 12
    attrs = [(0x0006, b"ufrag:rufrag"), (0x0025, b"")]
    packet = p2p.stun_build(0x0001, txid, attrs, key)
    parsed = p2p.stun_parse(packet)
    assert parsed is not None
    mtype, got_txid, got_attrs = parsed
    assert mtype == 0x0001 and got_txid == txid
    assert got_attrs[0x0006] == b"ufrag:rufrag"
    assert 0x0025 in got_attrs  # USE-CANDIDATE present
    assert p2p.stun_integrity_ok(packet, key)
    assert not p2p.stun_integrity_ok(packet, b"wrong-password")
    assert p2p.stun_parse(b"not stun at all......") is None
    assert not p2p.stun_integrity_ok(b"short", key)


# ── crypto / KCP ────────────────────────────────────────────────────


def test_crypto_roundtrip():
    crypto = p2p._Crypto(b"0123456789abcdef")
    blob = crypto.encrypt(b"hello live map")
    assert blob != b"hello live map"
    assert crypto.decrypt(blob) == b"hello live map"


def test_kcp_roundtrip_and_ack():
    sent = []
    receiver_packets = []
    sender = p2p._Kcp(p2p._Crypto(b"0123456789abcdef"), sent.append)
    receiver = p2p._Kcp(p2p._Crypto(b"0123456789abcdef"), receiver_packets.append)

    payload = b"x" * 2500  # spans multiple MSS segments
    sender.send(5, payload)
    assert len(sent) == 3
    for packet in sent:
        assert receiver.input(packet) is True
    assert bytes(receiver.conv(5).stream) == payload
    # Receiver ACKed each segment; feeding ACKs back clears unacked.
    assert len(receiver_packets) == 3
    for ack in receiver_packets:
        assert sender.input(ack) is False
    assert sender.conv(5).unacked == {}
    # Tampered packet is dropped (bad HMAC tag).
    bad = bytearray(sent[0])
    bad[30] ^= 0xFF
    assert receiver.input(bytes(bad)) is False


def _file_chunk(name: bytes, data: bytes, last: bool) -> bytes:
    header = bytearray(80)
    header[20:20 + len(name)] = name
    struct.pack_into("<I", header, 68, len(data))
    struct.pack_into("<I", header, 76, 1 if last else 0)
    return bytes(header) + data


def test_take_files_reassembly():
    stream = bytearray()
    stream += _file_chunk(b"map.bin.stream", b"part1-", last=False)
    stream += _file_chunk(b"cleanPath.bin.stream", b"pathdata", last=True)
    stream += _file_chunk(b"map.bin.stream", b"part2", last=True)
    partial = {}
    files = dict(p2p.P2PSession._take_files(stream, partial))
    assert files == {
        "cleanPath.bin.stream": b"pathdata",
        "map.bin.stream": b"part1-part2",
    }
    assert len(stream) == 0 and partial == {}

    # Incomplete chunk stays buffered.
    stream = bytearray(_file_chunk(b"map.bin.stream", b"abc", last=True)[:60])
    assert list(p2p.P2PSession._take_files(stream, {})) == []
    assert len(stream) == 60


def test_auth_hash_and_messages():
    import hashlib

    assert p2p.auth_hash("deadbeef", "0123456789abcdef") == hashlib.md5(
        b"deadbeef||0123456789abcdef"
    ).hexdigest()
    assert p2p.msg_auth("a" * 32)[8:13] == b"admin"
    assert b"ipc_sweeper_robot" in p2p.msg_query()
    download = p2p.msg_download()
    for name in p2p.STREAM_FILES:
        assert name in download


# ── path parsing ────────────────────────────────────────────────────


def _path_file(points, header_len=13):
    header = bytearray(header_len)
    struct.pack_into(">H", header, 7, len(points))
    return bytes(header) + b"".join(struct.pack(">hh", x, y) for x, y in points)


def test_parse_path_file_13_and_14_byte_headers():
    points = [(i * 10, 100 - i * 5) for i in range(20)]
    assert mr.parse_path_file(_path_file(points, 13)) == points
    assert mr.parse_path_file(_path_file(points, 14)) == points
    assert mr.parse_path_file(b"") == []
    assert mr.parse_path_file(None) == []
    assert mr.parse_path_file(b"\x00" * 10) == []


# ── live render ─────────────────────────────────────────────────────


def _synthetic_map(width=40, height=30):
    import lz4.block

    grid = bytearray(width * height)
    room_bytes = [0x0F, 0x17, 0x1F, 0x2F]
    for row in range(5, 25):
        for col in range(5, 35):
            quadrant = (row >= 15) * 2 + (col >= 20)
            grid[row * width + col] = room_bytes[quadrant]
    # Room 4 artefact outside the rooms; must not render or affect crop.
    grid[0] = 0x27
    compressed = lz4.block.compress(bytes(grid), store_size=False)
    header = struct.pack(
        ">12H",
        1, 1, width, height,
        100, 150,      # origin x/y (robot units)
        5,             # resolution cm/cell -> 10 robot units per cell
        100, 100,      # charger at cell (10, 10)
        0, len(grid), len(compressed),
    )
    return header + compressed


def test_render_live_map_png_with_marker():
    from PIL import Image

    map_bytes = _synthetic_map()
    header = mr.parse_map_header(map_bytes)
    assert header["width"] == 40 and header["charger"] == (10.0, 10.0)
    # Robot at cell (20, 15): x = 20*10-100, y = 150-15*10.
    points = [(0, 50), (50, 25), (100, 0)]
    clean = _path_file(points)
    assert mr.robot_cell(clean, header) == (20.0, 15.0)

    png = mr.render_live_map(map_bytes, clean, None)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    image = Image.open(io.BytesIO(png)).convert("RGBA")
    # Robot marker colour present somewhere in the image.
    colours = {pixel[:3] for pixel in image.getdata()}
    assert mr.ROBOT_BODY_COLOUR[:3] in colours  # vacuum body, not a dot
    assert mr.CHARGER_COLOUR[:3] in colours
    assert mr.PATH_COLOUR[:3] in colours
    # Saved-map render still works on the same bytes.
    assert mr.render_saved_map(map_bytes)[:8] == b"\x89PNG\r\n\x1a\n"
    # Missing paths render rooms + charger only.
    assert mr.render_live_map(map_bytes, None, b"short")[:8] == b"\x89PNG\r\n\x1a\n"


def test_room_labels_env_override(monkeypatch):
    assert mr._room_label(1) == "Room 1"
    monkeypatch.setenv("ROOM_LABELS", "1=Alpha, 5=Beta")
    assert mr._room_label(1) == "Alpha"
    assert mr._room_label(5) == "Beta"
    assert mr._room_label(2) == "Room 2"


# ── manager status ──────────────────────────────────────────────────


def test_manager_status_redaction_and_files():
    manager = p2p.LiveMapManager()
    status = manager.status()
    assert status["stage"] == "idle" and status["running"] is False
    assert status["files"] == {} and status["robot_cell"] is None
    assert manager.render_png() is None

    manager._on_file("map.bin.stream", _synthetic_map())
    manager._on_file("cleanPath.bin.stream", _path_file([(0, 50), (100, 0)]))
    manager._on_file("cleanPath.bin.stream", _path_file([(0, 50), (100, 0)]))
    status = manager.status()
    assert status["files"]["map.bin.stream"]["count"] == 1
    assert status["files"]["cleanPath.bin.stream"]["count"] == 2
    assert status["files"]["map.bin.stream"]["size"] > 24
    assert status["robot_cell"] == {"col": 20.0, "row": 15.0}
    assert manager.render_png()[:8] == b"\x89PNG\r\n\x1a\n"
    # No credential-shaped material in status output.
    dumped = json.dumps(status)
    assert "local_key" not in dumped and "password" not in dumped


def test_manager_start_validation(tmp_path, monkeypatch):
    manager = p2p.LiveMapManager()
    monkeypatch.setenv("Q8_CREDENTIALS_FILE", str(tmp_path / "missing.json"))
    try:
        manager.start(device_id="d", device_ip="")
    except ValueError as err:
        assert "tuya_device_ip" in str(err)
    else:
        raise AssertionError("expected ValueError")
    try:
        manager.start(device_id="d", device_ip="192.0.2.10")
    except ValueError as err:
        assert "credentials" in str(err)
    else:
        raise AssertionError("expected ValueError")

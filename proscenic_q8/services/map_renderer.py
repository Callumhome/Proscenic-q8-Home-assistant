"""Read-only decoder and PNG renderer for Proscenic Q8 map files.

Handles the saved ``app_map`` download and the live P2P streams
(``map.bin.stream`` uses the same layout; ``cleanPath.bin.stream`` /
``navPath.bin.stream`` carry the path). Path parsing and the robot
coordinate transform are adapted from the MIT-licensed
Tkd-Alex/tuya-vacuum-local project (map_decoder.py); the room cell
values, names, and colours are generic defaults, overridable via ROOM_LABELS.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import struct
import threading
from collections import defaultdict
from typing import Any

import lz4.block
from PIL import Image, ImageDraw, ImageFont


# Observed on a saved Q8 map. The low three bits are not a room ID:
# each room has a distinct byte value in this firmware's grid.
ROOM_CELL_IDS = {
    0x0F: 1,
    0x17: 2,
    0x1F: 3,
    0x27: 4,  # invalid outside-map artefact; deliberately not rendered
    0x2F: 5,
}
# Generic labels; set ROOM_LABELS="1=Name,2=Name,..." (add-on option
# room_labels) to use your own room names without putting them in git.
ROOMS = {
    1: ("Room 1", (245, 198, 66, 255)),
    2: ("Room 2", (67, 145, 230, 255)),
    3: ("Room 3", (238, 137, 57, 255)),
    5: ("Room 5", (220, 126, 190, 255)),
}


def _room_label(room_id: int) -> str:
    for pair in os.getenv("ROOM_LABELS", "").split(","):
        key, sep, name = pair.partition("=")
        if sep and key.strip() == str(room_id) and name.strip():
            return name.strip()
    return ROOMS[room_id][0]

PATH_COLOUR = (30, 30, 30, 255)
NAV_COLOUR = (120, 120, 120, 200)
ROBOT_COLOUR = (220, 30, 30, 255)  # front-bumper accent on the robot icon
ROBOT_BODY_COLOUR = (38, 41, 46, 255)
ROBOT_TRIM_COLOUR = (210, 216, 222, 255)
CHARGER_COLOUR = (20, 160, 60, 255)
MAX_PATH_STEP = 150  # robot units (75 cm): larger jumps start a new segment


def parse_map_header(data: bytes) -> dict[str, Any]:
    """Parse the 24-byte big-endian map header (12 x uint16).

    [2]/[3] width/height, [4]/[5] origin x/y, [6] resolution (cm/cell),
    [7]/[8] charger x/y in cell units x10, [10] uncompressed size,
    [11] compressed size (as observed on the Q8 saved map).
    """
    if len(data) < 24:
        raise ValueError("Map file is shorter than its 24-byte header.")
    header = struct.unpack(">12H", data[:24])
    width, height = header[2], header[3]
    uncompressed_size, compressed_size = header[10], header[11]
    if not width or not height or width * height > 2_000_000:
        raise ValueError("Map dimensions are invalid.")
    if compressed_size <= 0 or 24 + compressed_size > len(data):
        raise ValueError("Map compressed payload is truncated.")
    if uncompressed_size < width * height or uncompressed_size > 8_000_000:
        raise ValueError("Map decompressed size is invalid.")
    return {
        "width": width,
        "height": height,
        "origin_x": header[4],
        "origin_y": header[5],
        "resolution": header[6] or 5,
        "charger": (header[7] / 10, header[8] / 10),
        "uncompressed_size": uncompressed_size,
        "compressed_size": compressed_size,
    }


def _decode_grid(data: bytes, header: dict[str, Any]) -> bytes:
    decoded = lz4.block.decompress(
        data[24:24 + header["compressed_size"]],
        uncompressed_size=header["uncompressed_size"],
    )
    if len(decoded) != header["uncompressed_size"]:
        raise ValueError("Map decompressed to an unexpected size.")
    return decoded[:header["width"] * header["height"]]


def parse_path_file(raw: bytes | None) -> list[tuple[int, int]]:
    """Parse a cleanPath/navPath stream (normally a 13-byte header).

    Rarely the header is one byte longer, shifting every point by a byte.
    Real paths move in small steps while a misaligned read jumps by
    thousands, so use the header size that gives the smoothest path.
    """
    if not raw or len(raw) < 17:
        return []
    n = struct.unpack(">H", raw[7:9])[0]

    def points(off: int) -> list[tuple[int, int]]:
        cnt = min(n, (len(raw) - off) // 4)
        return [struct.unpack(">hh", raw[off + 4 * i:off + 4 + 4 * i]) for i in range(cnt)]

    def roughness(pts: list[tuple[int, int]]) -> float:
        sample = pts[:64]
        if len(sample) < 2:
            return 0.0
        return sum(abs(x1 - x0) + abs(y1 - y0)
                   for (x0, y0), (x1, y1) in zip(sample, sample[1:])) / (len(sample) - 1)

    best = points(13)
    if roughness(best) > 1000:  # 13 is right normally; only then look further
        for off in (14, 12, 15):
            cand = points(off)
            if cand and roughness(cand) < roughness(best) / 4:
                best = cand
                break
    return best


def to_cell(x: float, y: float, header: dict[str, Any]) -> tuple[float, float]:
    """Robot coordinates (1 unit = 5 mm) to (col, row) map cells."""
    upc = header["resolution"] * 2  # robot units per cell
    return (x + header["origin_x"]) / upc, (header["origin_y"] - y) / upc


def robot_cell(
    clean_path: bytes | None, header: dict[str, Any]
) -> tuple[float, float] | None:
    """Last on-map cleanPath point as (col, row), i.e. the robot position."""
    for x, y in reversed(parse_path_file(clean_path)[-20:]):
        col, row = to_cell(x, y, header)
        if 0 <= col < header["width"] and 0 <= row < header["height"]:
            return col, row
    return None


def _path_segments(
    points: list[tuple[int, int]], header: dict[str, Any]
) -> list[list[tuple[float, float]]]:
    """Split a path into drawable (col, row) segments, dropping garbage."""
    segments: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    prev: tuple[int, int] | None = None
    for x, y in points:
        col, row = to_cell(x, y, header)
        inside = 0 <= col < header["width"] and 0 <= row < header["height"]
        jump = prev is not None and abs(x - prev[0]) + abs(y - prev[1]) > MAX_PATH_STEP
        if not inside or jump:
            if len(current) > 1:
                segments.append(current)
            current = []
        if inside:
            current.append((col, row))
            prev = (x, y)
        else:
            prev = None
    if len(current) > 1:
        segments.append(current)
    return segments


def _render_rooms(grid: bytes, width: int, height: int):
    """Confirmed rooms on transparency, cropped/scaled/labelled.

    Returns (image, bounds, scale); bounds is the crop box in cells.
    """
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    pixels = image.load()
    centres = defaultdict(list)

    for index, cell in enumerate(grid):
        room_id = ROOM_CELL_IDS.get(cell)
        if room_id not in ROOMS:
            continue
        x, y = index % width, index // width
        pixels[x, y] = ROOMS[room_id][1]
        centres[room_id].append((x, y))

    if not centres:
        raise ValueError("No recognised room cells were found in the map.")

    # Crop to confirmed rooms, preserving the original map orientation.
    bounds = image.getbbox()
    image = image.crop(bounds)
    scale = max(2, min(5, 900 // max(image.width, image.height)))
    image = image.resize((image.width * scale, image.height * scale), Image.Resampling.NEAREST)

    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", max(10, 4 * scale))
    except OSError:
        font = ImageFont.load_default()

    left, top, _, _ = bounds
    for room_id, points in centres.items():
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        cx = (sum(xs) / len(xs) - left) * scale
        cy = (sum(ys) / len(ys) - top) * scale
        label = _room_label(room_id)
        box = draw.textbbox((0, 0), label, font=font, stroke_width=2)
        tw, th = box[2] - box[0], box[3] - box[1]
        draw.text(
            (int(cx - tw / 2), int(cy - th / 2)),
            label,
            font=font,
            fill=(35, 35, 35, 255),
            stroke_width=2,
            stroke_fill=(255, 255, 255, 230),
        )
    return image, bounds, scale


# JPEG has no transparency; composite onto the dashboard's dark card
# colour so the MJPEG stream matches the PNG still on a dark dashboard.
JPEG_BACKGROUND = (24, 29, 43)
JPEG_QUALITY = 80


def _encode(image: Image.Image, image_format: str = "PNG") -> bytes:
    output = io.BytesIO()
    if image_format.upper() in ("JPEG", "JPG"):
        background = Image.new("RGB", image.size, JPEG_BACKGROUND)
        if image.mode == "RGBA":
            background.paste(image, mask=image.split()[3])
        else:
            background.paste(image.convert("RGB"))
        background.save(output, format="JPEG", quality=JPEG_QUALITY)
    else:
        image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def _to_png(image: Image.Image) -> bytes:
    return _encode(image, "PNG")


def png_to_jpeg(png: bytes) -> bytes:
    """Convert a rendered PNG (e.g. the saved-map fallback) to JPEG."""
    with Image.open(io.BytesIO(png)) as image:
        return _encode(image.convert("RGBA"), "JPEG")


def render_placeholder_jpeg() -> bytes:
    """Simple 'waiting' frame so an MJPEG client stays connected.

    Used before any live or saved map is available; Home Assistant then
    shows this instead of marking the camera unavailable.
    """
    image = Image.new("RGBA", (640, 480), (*JPEG_BACKGROUND, 255))
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 28)
        small = ImageFont.truetype("DejaVuSans.ttf", 18)
    except OSError:
        font = small = ImageFont.load_default()
    _draw_robot_vacuum(image, (320, 200), 56, None)
    for text, y, fnt, fill in (
        ("Q8 map", 292, font, (238, 238, 238, 255)),
        ("Waiting for the first map frame...", 336, small, (170, 176, 190, 255)),
    ):
        box = draw.textbbox((0, 0), text, font=fnt)
        draw.text(((640 - (box[2] - box[0])) / 2, y), text, font=fnt, fill=fill)
    return _encode(image, "JPEG")


# The rooms layer (per-cell loop + labels) is identical for every frame
# of a session, and the MJPEG stream renders up to 5 fps, so cache it
# keyed by the map bytes and configured labels. Single entry: a new map
# (new clean / remap) simply replaces it.
_rooms_cache_lock = threading.Lock()
_rooms_cache: dict[str, Any] = {}


def _render_rooms_cached(map_bytes: bytes, grid: bytes, width: int, height: int):
    key = hashlib.sha256(map_bytes).hexdigest() + "|" + os.getenv("ROOM_LABELS", "")
    with _rooms_cache_lock:
        cached = _rooms_cache.get("entry")
        if cached is not None and cached[0] == key:
            _key, image, bounds, scale = cached
            return image.copy(), bounds, scale
    image, bounds, scale = _render_rooms(grid, width, height)
    with _rooms_cache_lock:
        _rooms_cache["entry"] = (key, image, bounds, scale)
    return image.copy(), bounds, scale


def _robot_heading(
    clean_path: bytes | None, header: dict[str, Any]
) -> tuple[float, float] | None:
    """Direction of travel in cell space from the recent clean path."""
    points = [to_cell(x, y, header) for x, y in parse_path_file(clean_path)]
    points = [(c, r) for c, r in points
              if 0 <= c < header["width"] and 0 <= r < header["height"]]
    if len(points) < 2:
        return None
    end = points[-1]
    for start in reversed(points[:-1]):
        dx, dy = end[0] - start[0], end[1] - start[1]
        if math.hypot(dx, dy) >= 2:  # ~10 cm of travel: stable heading
            return dx, dy
    return None


def _draw_robot_vacuum(
    image: Image.Image,
    centre: tuple[float, float],
    radius: float,
    heading: tuple[float, float] | None,
) -> None:
    """Draw a top-down robot vacuum (body, bumper, lidar turret).

    Drawn facing up on a supersampled layer, rotated to the direction of
    travel when known, then composited so edges stay smooth at map scale.
    """
    ss = 4
    size = int(radius * 2 * ss) + 8 * ss
    icon = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(icon)
    c = size / 2
    r = radius * ss
    # Soft shadow, then the round body with a pale outline so it reads on
    # every room colour.
    draw.ellipse([c - r, c - r + 2 * ss, c + r, c + r + 2 * ss],
                 fill=(0, 0, 0, 70))
    draw.ellipse([c - r, c - r, c + r, c + r], fill=ROBOT_BODY_COLOUR,
                 outline=(255, 255, 255, 255), width=2 * ss)
    draw.ellipse([c - r * 0.82, c - r * 0.82, c + r * 0.82, c + r * 0.82],
                 outline=(90, 97, 105, 255), width=max(1, ss))
    # Front bumper arc (the direction of travel) in the accent colour.
    draw.arc([c - r * 0.94, c - r * 0.94, c + r * 0.94, c + r * 0.94],
             start=215, end=325, fill=ROBOT_COLOUR, width=3 * ss)
    # Lidar turret, slightly behind centre, with its lens slit.
    tx, ty, tr = c, c + r * 0.18, r * 0.34
    draw.ellipse([tx - tr, ty - tr, tx + tr, ty + tr],
                 fill=(58, 63, 70, 255), outline=ROBOT_TRIM_COLOUR,
                 width=max(1, ss))
    draw.arc([tx - tr * 0.72, ty - tr * 0.72, tx + tr * 0.72, ty + tr * 0.72],
             start=200, end=340, fill=(120, 200, 235, 255), width=2 * ss)
    draw.ellipse([tx - tr * 0.16, ty - tr * 0.16, tx + tr * 0.16, ty + tr * 0.16],
                 fill=ROBOT_TRIM_COLOUR)
    # Two top buttons ahead of the turret.
    for bx in (c - r * 0.30, c + r * 0.30):
        br = r * 0.11
        by = c - r * 0.48
        draw.ellipse([bx - br, by - br, bx + br, by + br],
                     fill=(58, 63, 70, 255), outline=ROBOT_TRIM_COLOUR,
                     width=max(1, ss // 2))
    if heading is not None:
        angle = math.degrees(math.atan2(heading[0], -heading[1]))
        icon = icon.rotate(-angle, resample=Image.Resampling.BICUBIC)
    icon = icon.resize((size // ss, size // ss), Image.Resampling.LANCZOS)
    image.alpha_composite(
        icon,
        (int(centre[0] - icon.width / 2), int(centre[1] - icon.height / 2)),
    )


def render_saved_map(data: bytes, image_format: str = "PNG") -> bytes:
    """Decode the LZ4 map grid and render the confirmed rooms.

    PNG (transparent) by default; JPEG composites onto a dark background.
    """
    header = parse_map_header(data)
    grid = _decode_grid(data, header)
    image, _bounds, _scale = _render_rooms_cached(
        data, grid, header["width"], header["height"]
    )
    return _encode(image, image_format)


def render_live_map(
    map_bytes: bytes,
    clean_path: bytes | None = None,
    nav_path: bytes | None = None,
    robot_override: tuple[float, float] | None = None,
    heading_override: tuple[float, float] | None = None,
    image_format: str = "PNG",
) -> bytes:
    """Render a live frame: rooms + paths + charger + robot marker.

    Missing/short path files are fine (rooms + charger only). The robot
    marker is the last on-map cleanPath point, unless ``robot_override``
    (col, row in cells) is given — used for icon interpolation between
    the robot's ~3 s updates, with ``heading_override`` as its direction.
    ``image_format`` is "PNG" (transparent) or "JPEG" (dark background,
    for the MJPEG stream).
    """
    header = parse_map_header(map_bytes)
    grid = _decode_grid(map_bytes, header)
    image, bounds, scale = _render_rooms_cached(
        map_bytes, grid, header["width"], header["height"]
    )
    left, top = bounds[0], bounds[1]
    draw = ImageDraw.Draw(image)

    def px(col: float, row: float) -> tuple[float, float]:
        return (col - left) * scale, (row - top) * scale

    for raw, colour, width_px in (
        (nav_path, NAV_COLOUR, max(1, scale // 2)),
        (clean_path, PATH_COLOUR, max(1, scale // 2)),
    ):
        for segment in _path_segments(parse_path_file(raw), header):
            draw.line([px(c, r) for c, r in segment], fill=colour, width=width_px)

    charger_col, charger_row = header["charger"]
    if 0 <= charger_col < header["width"] and 0 <= charger_row < header["height"]:
        cx, cy = px(charger_col, charger_row)
        r = max(3, scale)
        draw.rectangle([cx - r, cy - r, cx + r, cy + r],
                       fill=CHARGER_COLOUR, outline=(255, 255, 255, 255), width=1)

    robot = robot_override if robot_override is not None else robot_cell(clean_path, header)
    if robot is not None and 0 <= robot[0] < header["width"] and 0 <= robot[1] < header["height"]:
        heading = heading_override
        if heading is None:
            heading = _robot_heading(clean_path, header)
        _draw_robot_vacuum(image, px(*robot), max(10, scale * 3.2), heading)

    return _encode(image, image_format)

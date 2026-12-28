import argparse
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import StreamingResponse

from services.robot_service import robot_service, RobotService
from services.map_renderer import render_saved_map
from services.saved_map_cache import SavedMapCache
from services.p2p_probe import router as p2p_probe_router
from services.p2p_signalling import router as p2p_signalling_router
from services.mqtt_probe import capture_q8_mqtt


app = FastAPI()
app.include_router(p2p_probe_router)
app.include_router(p2p_signalling_router)


# --------------------------------------------------
# Live-map auto-start watcher
# --------------------------------------------------

_auto_watcher = None


def _get_auto_watcher():
    """Create (once) the auto-start watcher from add-on configuration."""
    global _auto_watcher
    if _auto_watcher is None:
        from config import (
            DEVICE_ID,
            DEVICE_IP,
            LIVE_MAP_AUTO_START,
            LIVE_MAP_UDP_PORT,
            LOCAL_VERSION,
        )
        from services.auto_start import AutoStartWatcher
        from services.p2p_live import MANAGER

        _auto_watcher = AutoStartWatcher(
            enabled=LIVE_MAP_AUTO_START,
            status_provider=lambda: robot_status_snapshot().get("status", "unknown"),
            manager=MANAGER,
            start_kwargs={
                "device_id": DEVICE_ID,
                "device_ip": DEVICE_IP,
                "local_version": LOCAL_VERSION,
                "udp_port": LIVE_MAP_UDP_PORT,
            },
        )
    return _auto_watcher


@app.on_event("startup")
def _start_auto_watcher():
    try:
        _get_auto_watcher().start_watching()
    except Exception:
        # Auto-start must never prevent the API from serving.
        pass


# --------------------------------------------------
# API routes
# --------------------------------------------------

@app.get("/robot/clean/{room}")
def api_clean_room(room: str):
    response = robot_service.clean_room(room)
    if not response.get("success", False) and "error" in response:
        raise HTTPException(status_code=500, detail=response)
    return response


def robot_status_snapshot():
    """Compact, read-only snapshot of Q8 status and basic telemetry.

    Shared by GET /robot/status and the live-map auto-start watcher.
    Never sends robot commands.
    """
    from config import DEVICE_ID

    try:
        response = robot_service.openapi.get(
            f"/v1.0/iot-03/devices/{DEVICE_ID}/status"
        )
    except Exception as err:
        return {
            "available": False,
            "status": "offline",
            "state": "Offline",
            "error": f"{type(err).__name__}: {err}",
        }

    if not isinstance(response, dict) or not response.get("success"):
        return {
            "available": False,
            "status": "offline",
            "state": "Offline",
            "error": (response.get("msg") or response.get("code") or "Tuya status request failed")
            if isinstance(response, dict) else "Unexpected Tuya response",
        }

    result = response.get("result")
    if not isinstance(result, list):
        return {
            "available": False,
            "status": "unknown",
            "state": "Unknown",
            "error": "Tuya returned no status datapoint list",
        }

    datapoints = {
        item.get("code"): item.get("value")
        for item in result
        if isinstance(item, dict) and isinstance(item.get("code"), str)
    }

    raw_status = str(datapoints.get("status", "")).lower()
    raw_mode = str(datapoints.get("mode", "")).lower()
    power_go = datapoints.get("power_go")
    paused = datapoints.get("pause") is True
    switch_charge = datapoints.get("switch_charge") is True
    battery = datapoints.get("battery")
    fault = datapoints.get("fault")

    # Q8 live test: it physically cleans while status/mode remain
    # "select_room", with power_go=True and pause=False.
    if paused:
        state = "paused"
    elif raw_status in {"charging"}:
        state = "charging"
    elif raw_status in {"goto_charge", "returning", "back_charge"} or raw_mode in {
        "goto_charge", "returning", "back_charge"
    } or switch_charge:
        state = "returning"
    elif power_go is True:
        state = "cleaning"
    elif power_go is False:
        state = "stopped"
    else:
        state = "unknown"

    labels = {
        "cleaning": "Cleaning",
        "paused": "Paused",
        "returning": "Returning",
        "charging": "Charging",
        "stopped": "Stopped",
        "unknown": "Unknown",
    }
    return {
        "available": True,
        "status": state,
        "state": labels[state],
        "raw_status": datapoints.get("status"),
        "mode": datapoints.get("mode"),
        "power_go": power_go,
        "pause": datapoints.get("pause"),
        "switch_charge": datapoints.get("switch_charge"),
        "battery": battery,
        "fault": fault,
        "clean_time": datapoints.get("clean_time"),
        "clean_area": datapoints.get("clean_area"),
    }


@app.get("/robot/status")
def api_robot_status():
    return robot_status_snapshot()


@app.get("/robot/map/credentials/status")
def api_map_credentials_status():
    """Report whether live-map credentials are stored, without values."""
    from services.mobile_credentials import credentials_status

    return credentials_status()


@app.post("/robot/map/credentials/fetch")
async def api_map_credentials_fetch():
    """Fetch the Q8 local key and P2P password from Tuya's mobile API.

    Uses the Smart Life username/password already in the add-on config and
    stores the result privately in the add-on data directory. The response
    only reports presence, never the credential values. Exactly one login
    attempt is made.
    """
    from config import DEVICE_ID, MOBILE_COUNTRY_CODE, PASSWORD, USERNAME
    from services.mobile_credentials import fetch_credentials

    try:
        return await fetch_credentials(
            username=USERNAME,
            password=PASSWORD,
            country_code=MOBILE_COUNTRY_CODE,
            device_id=DEVICE_ID,
        )
    except Exception as err:
        raise HTTPException(
            status_code=502,
            detail={"error": f"{type(err).__name__}: {err}"},
        ) from err


@app.get("/robot/map/local-probe")
def api_map_local_probe():
    """Read-only LAN probe: TCP 6668, local-key auth, protocol version.

    Sends no robot commands; only a datapoint query. Requires
    tuya_device_ip in the add-on configuration and stored credentials.
    """
    from config import DEVICE_ID, DEVICE_IP, LOCAL_VERSION
    from services.local_probe import probe_local_session

    try:
        return probe_local_session(
            device_id=DEVICE_ID,
            device_ip=DEVICE_IP,
            configured_version=LOCAL_VERSION,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail={"error": str(err)}) from err


@app.post("/robot/map/live/start")
def api_map_live_start():
    """Start the P2P live-map session manually (sends no robot commands)."""
    from config import DEVICE_ID, DEVICE_IP, LIVE_MAP_UDP_PORT, LOCAL_VERSION
    from services.p2p_live import MANAGER

    try:
        result = MANAGER.start(
            device_id=DEVICE_ID,
            device_ip=DEVICE_IP,
            local_version=LOCAL_VERSION,
            udp_port=LIVE_MAP_UDP_PORT,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail={"error": str(err)}) from err
    _get_auto_watcher().manual_start()
    result["auto_start"] = _get_auto_watcher().status()
    return result


@app.post("/robot/map/live/stop")
def api_map_live_stop():
    """Stop the live-map session; suppresses auto-restart for this clean."""
    from services.p2p_live import MANAGER

    result = MANAGER.stop()
    _get_auto_watcher().manual_stop()
    result["auto_start"] = _get_auto_watcher().status()
    return result


@app.get("/robot/map/live-status")
def api_map_live_status():
    """Live-map stage diagnostics and file metadata; never any secrets."""
    from services.p2p_live import MANAGER

    result = MANAGER.status()
    result["auto_start"] = _get_auto_watcher().status()
    return result


def _fetch_saved_map_png() -> bytes:
    """Download and render the latest saved map; never sends robot commands."""
    binary_response = api_saved_map_image()
    try:
        return render_saved_map(binary_response.body)
    except Exception as err:
        raise HTTPException(
            status_code=422,
            detail=f"Could not decode saved map: {type(err).__name__}: {err}",
        ) from err


# Generic Camera polls the render endpoint every few seconds, so the
# saved-map fallback is cached instead of hitting Tuya's cloud per poll.
_saved_map_cache = SavedMapCache(_fetch_saved_map_png)


@app.get("/robot/map/live-render")
def api_map_live_render():
    """PNG of the latest live frame (rooms, path, charger, robot marker).

    Before the first live frame of a session (for example straight after
    an add-on restart, while the robot is docked) this serves the cached
    saved map instead, so the dashboard card shows the rooms rather than
    going unavailable. The ``X-Q8-Map-Source`` header says which was used.
    """
    from services.p2p_live import MANAGER

    try:
        png = MANAGER.render_png()
    except Exception as err:
        raise HTTPException(
            status_code=422,
            detail=f"Could not decode live map frame: {type(err).__name__}: {err}",
        ) from err
    if png is not None:
        return Response(
            content=png,
            media_type="image/png",
            headers={"Cache-Control": "no-store", "X-Q8-Map-Source": "live"},
        )
    try:
        saved_png = _saved_map_cache.get()
    except Exception as err:
        raise HTTPException(
            status_code=404,
            detail=(
                "No live map frame yet and the saved map is unavailable "
                f"({type(err).__name__}). POST /robot/map/live/start, then "
                "check GET /robot/map/live-status."
            ),
        ) from err
    return Response(
        content=saved_png,
        media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Q8-Map-Source": "saved"},
    )


_frame_source = None


def _get_frame_source():
    """MJPEG frame source over the live manager + saved-map fallback."""
    global _frame_source
    if _frame_source is None:
        from services.live_stream import MapFrameSource
        from services.p2p_live import MANAGER

        _frame_source = MapFrameSource(MANAGER, _saved_map_cache)
    return _frame_source


@app.get("/robot/map/live-stream")
def api_map_live_stream():
    """MJPEG stream of the live map for Home Assistant.

    Use as the Generic Camera Stream Source (keep live-render as the
    Still Image URL) or as an MJPEG IP Camera, with ``camera_view:
    live`` on the dashboard card. Up to ~5 fps: a new frame when the
    robot pushes data (~every 3 s), interpolation ticks while the
    robot icon glides between updates, and a heartbeat repeat when
    idle. Before the first live frame it streams the cached saved
    map, or a placeholder if that is unavailable too, so the camera
    does not go unavailable. Same unauthenticated LAN behaviour as
    the other endpoints; never sends robot commands.
    """
    from services.live_stream import MEDIA_TYPE, mjpeg_frames

    return StreamingResponse(
        mjpeg_frames(_get_frame_source()),
        media_type=MEDIA_TYPE,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/robot/mop")
def api_mop():
    response = robot_service.mop()
    if not response.get("success", False):
        raise HTTPException(status_code=500, detail=response)
    return response


@app.get("/robot/stop")
def api_return_to_base():
    response = robot_service.return_to_base()
    if not response.get("success", False):
        raise HTTPException(status_code=500, detail=response)
    return response


@app.get("/robot/map/mqtt-diagnostics")
def api_mqtt_diagnostics(duration: int = 20):
    """Capture a bounded, read-only window of Q8 Tuya MQTT telemetry."""
    duration = max(5, min(60, duration))
    return capture_q8_mqtt(robot_service.openapi, duration)


@app.get("/robot/map/diagnostics")
def api_map_diagnostics():
    """Read-only check of Tuya live and saved map endpoints."""
    from config import DEVICE_ID

    base = f"/v1.0/users/sweepers/file/{DEVICE_ID}"
    report = {
        "read_only": True,
        "robot_commands_sent": False,
        "realtime_map": {},
        "saved_maps": {},
    }

    # Read-only standard Tuya device status. This may expose live telemetry
    # such as state, battery, working mode, or position-related datapoints.
    try:
        from config import DEVICE_ID
        status = robot_service.openapi.get(
            f"/v1.0/iot-03/devices/{DEVICE_ID}/status"
        )
        if isinstance(status, dict):
            values = status.get("result")
            report["device_status"] = {
                "success": bool(status.get("success")),
                "code": status.get("code"),
                "msg": status.get("msg"),
                "result_type": type(values).__name__,
                "datapoints": [
                    {"code": item.get("code"), "value": item.get("value")}
                    for item in values if isinstance(item, dict)
                ] if isinstance(values, list) else [],
                "position_candidates": [
                    {"code": item.get("code"), "value": item.get("value")}
                    for item in values
                    if isinstance(item, dict)
                    and any(term in str(item.get("code", "")).lower()
                            for term in ("position", "coordinate", "robot_x", "robot_y", "path", "map", "location"))
                ] if isinstance(values, list) else [],
            }
            # Decode command_trans as opaque bytes for inspection only.
            # This endpoint never sends or replays the value.
            if isinstance(values, list):
                command_values = [
                    item.get("value") for item in values
                    if isinstance(item, dict) and item.get("code") == "command_trans"
                ]
                probes = []
                for encoded in command_values:
                    probe = {"value_type": type(encoded).__name__}
                    if isinstance(encoded, str):
                        import base64
                        try:
                            raw = base64.b64decode(encoded, validate=True)
                            probe.update({
                                "base64_valid": True,
                                "decoded_length": len(raw),
                                "decoded_hex": raw.hex(),
                            })
                        except Exception:
                            probe["base64_valid"] = False
                    probes.append(probe)
                report["device_status"]["command_trans_probe"] = probes
        else:
            report["device_status"] = {
                "success": False,
                "error": f"Unexpected response type: {type(status).__name__}",
            }
    except Exception as err:
        report["device_status"] = {
            "success": False,
            "error": f"{type(err).__name__}: {err}",
        }

    try:
        live = robot_service.openapi.get(f"{base}/realtime-map")
        if isinstance(live, dict):
            report["realtime_map"] = {
                "success": bool(live.get("success")),
                "code": live.get("code"),
                "msg": live.get("msg"),
                "result_type": type(live.get("result")).__name__,
            }
            result = live.get("result")
            if isinstance(result, list):
                report["realtime_map"]["parts"] = [
                    {"map_type": item.get("map_type"), "available_fields": sorted(item.keys())}
                    for item in result if isinstance(item, dict)
                ]
            elif isinstance(result, dict):
                report["realtime_map"]["available_fields"] = sorted(result.keys())
        else:
            report["realtime_map"] = {
                "success": False,
                "error": f"Unexpected response type: {type(live).__name__}",
            }
    except Exception as err:
        report["realtime_map"] = {
            "success": False, "error": f"{type(err).__name__}: {err}"
        }

    try:
        saved = robot_service.openapi.get(
            f"{base}/list",
            {"file_type": "pic", "page_no": 1, "page_size": 20},
        )
        if isinstance(saved, dict):
            result = saved.get("result")
            records = []
            if isinstance(result, dict):
                records = result.get("datas") or result.get("records") or result.get("list") or []
            elif isinstance(result, list):
                records = result
            report["saved_maps"] = {
                "success": bool(saved.get("success")),
                "code": saved.get("code"),
                "msg": saved.get("msg"),
                "result_fields": sorted(result.keys()) if isinstance(result, dict) else [],
                "map_count": len(records) if isinstance(records, list) else None,
                "maps": [
                    {key: item.get(key) for key in ("id", "name", "file_name", "create_time", "update_time") if key in item}
                    for item in records if isinstance(item, dict)
                ] if isinstance(records, list) else [],
            }
        else:
            report["saved_maps"] = {
                "success": False, "error": f"Unexpected response type: {type(saved).__name__}"
            }
    except Exception as err:
        report["saved_maps"] = {
            "success": False, "error": f"{type(err).__name__}: {err}"
        }

    try:
        saved_records = report.get("saved_maps", {}).get("maps", [])
        first_map = saved_records[0] if saved_records else {}
        map_id = first_map.get("id") if isinstance(first_map, dict) else None
        if map_id is not None:
            download = robot_service.openapi.get(f"{base}/download", {"id": map_id})
            result = download.get("result") if isinstance(download, dict) else None
            links = result if isinstance(result, dict) else {}
            report["map_download_probe"] = {
                "success": bool(download.get("success")) if isinstance(download, dict) else False,
                "code": download.get("code") if isinstance(download, dict) else None,
                "msg": download.get("msg") if isinstance(download, dict) else None,
                "map_id": map_id,
                "result_fields": sorted(links.keys()),
                "app_map_available": bool(links.get("app_map")),
                "robot_map_available": bool(links.get("robot_map")),
                "app_map_host": urlsplit(links["app_map"]).hostname if isinstance(links.get("app_map"), str) else None,
                "robot_map_host": urlsplit(links["robot_map"]).hostname if isinstance(links.get("robot_map"), str) else None,
                "urls_redacted": True,
            }
        else:
            report["map_download_probe"] = {
                "success": False, "reason": "No saved map ID was available to probe."
            }
    except Exception as err:
        report["map_download_probe"] = {
            "success": False, "error": f"{type(err).__name__}: {err}"
        }

    return report


@app.get("/robot/map/image")
def api_saved_map_image():
    """Return the first saved app_map binary through a guarded HTTPS proxy."""
    from config import DEVICE_ID

    base = f"/v1.0/users/sweepers/file/{DEVICE_ID}"
    saved = robot_service.openapi.get(
        f"{base}/list", {"file_type": "pic", "page_no": 1, "page_size": 20}
    )
    if not isinstance(saved, dict) or not saved.get("success"):
        raise HTTPException(status_code=502, detail="Tuya saved-map list request failed.")

    result = saved.get("result")
    records = []
    if isinstance(result, dict):
        records = result.get("datas") or result.get("records") or result.get("list") or []
    elif isinstance(result, list):
        records = result
    if not isinstance(records, list) or not records or not isinstance(records[0], dict):
        raise HTTPException(status_code=404, detail="No saved map record was returned.")

    map_id = records[0].get("id")
    if map_id is None:
        raise HTTPException(status_code=502, detail="Saved map record has no ID.")

    link_response = robot_service.openapi.get(f"{base}/download", {"id": map_id})
    links = link_response.get("result") if isinstance(link_response, dict) else None
    app_map_url = links.get("app_map") if isinstance(links, dict) else None
    if not isinstance(app_map_url, str):
        raise HTTPException(status_code=404, detail="Tuya did not provide an app_map URL.")

    parsed = urlsplit(app_map_url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith("amazonaws.com"):
        raise HTTPException(status_code=502, detail="Tuya returned an unexpected map URL host.")

    try:
        request = Request(app_map_url, headers={"User-Agent": "Proscenic-Q8-HA/1.0"})
        with urlopen(request, timeout=20) as upstream:
            image_bytes = upstream.read(12 * 1024 * 1024 + 1)
            if len(image_bytes) > 12 * 1024 * 1024:
                raise HTTPException(status_code=502, detail="Saved map response exceeded the 12 MB safety limit.")
            if not image_bytes:
                raise HTTPException(status_code=502, detail="Tuya returned an empty map file.")
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Could not retrieve saved map binary: {type(err).__name__}") from err

    return Response(
        content=image_bytes,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="q8_saved_map_{map_id}.bin"',
            "X-Map-Record-ID": str(map_id),
            "X-Map-Bytes": str(len(image_bytes)),
        },
    )


@app.get("/robot/map/render")
def api_render_saved_map():
    """Return a PNG of confirmed rooms from the saved map; never sends robot commands."""
    png = _fetch_saved_map_png()
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


# --------------------------------------------------
# CLI
# --------------------------------------------------

_ROOM_HINT = " | ".join(f"{k}={v}" for k, v in RobotService.ROOM_NAMES.items())
COMMANDS = {
    "clean": f"Clean a room by ID or name. Usage: clean <id/name> | {_ROOM_HINT}",
    "mop": "Start whole-map Mop mode.",
    "stop": "Return the robot to its base.",
    "help": "Show this help message.",
    "exit": "Exit the program.",
}


def _print_help():
    print("Available commands:")
    for name, description in COMMANDS.items():
        print(f" {name:<8} {description}")
    print()


def _handle(line: str) -> bool:
    parts = line.strip().split()
    if not parts:
        return True
    cmd, args = parts[0].lower(), parts[1:]
    if cmd in ("exit", "quit"):
        return False
    if cmd == "help":
        _print_help()
    elif cmd == "clean":
        if not args:
            print(f"Usage: clean <id/name> | {_ROOM_HINT}")
        else:
            print(robot_service.clean_room(args[0]))
    elif cmd == "mop":
        print(robot_service.mop())
    elif cmd == "stop":
        print(robot_service.return_to_base())
    else:
        print(f"Unknown command: '{cmd}'. Type 'help' for commands.")
    return True


def run_cli():
    print("Proscenic Q8 - CLI controller")
    print("Type 'help' for commands, 'exit' to quit.")
    print()
    while True:
        try:
            line = input("> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not _handle(line):
            break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Proscenic Q8 Tuya controller")
    parser.add_argument("--mode", choices=["cli", "api"], default="cli", help="Startup mode: 'cli' (default) or 'api'.")
    args = parser.parse_args()
    if args.mode == "api":
        import uvicorn
        uvicorn.run(app, host="0.0.0.0", port=8111)
    else:
        run_cli()

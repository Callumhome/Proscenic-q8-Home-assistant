"""Home Assistant add-on entry point.

Loads credentials from Supervisor's /data/options.json and starts the
existing FastAPI controller. Secrets are never written into the image.
"""
import json
import os
from pathlib import Path

OPTIONS_FILE = Path("/data/options.json")
if not OPTIONS_FILE.is_file():
    raise RuntimeError("Home Assistant add-on options file is missing: /data/options.json")

with OPTIONS_FILE.open(encoding="utf-8") as handle:
    options = json.load(handle)

ENV_MAP = {
    "tuya_access_id": "TUYA_ACCESS_ID",
    "tuya_access_secret": "TUYA_ACCESS_SECRET",
    "tuya_username": "TUYA_USERNAME",
    "tuya_password": "TUYA_PASSWORD",
    "tuya_device_id": "TUYA_DEVICE_ID",
    "tuya_endpoint": "TUYA_ENDPOINT",
    "tuya_country_code": "TUYA_COUNTRY_CODE",
    "tuya_schema": "TUYA_SCHEMA",
    "tuya_mobile_country_code": "TUYA_MOBILE_COUNTRY_CODE",
    "tuya_device_ip": "TUYA_DEVICE_IP",
    "tuya_local_version": "TUYA_LOCAL_VERSION",
    "live_map_udp_port": "LIVE_MAP_UDP_PORT",
    "live_map_auto_start": "LIVE_MAP_AUTO_START",
    "room_labels": "ROOM_LABELS",
    "room_ids": "ROOM_IDS",
}

for option, env_name in ENV_MAP.items():
    value = options.get(option)
    if value is not None and str(value).strip():
        os.environ[env_name] = str(value).strip()

required = ("TUYA_ACCESS_ID", "TUYA_ACCESS_SECRET", "TUYA_USERNAME", "TUYA_PASSWORD", "TUYA_DEVICE_ID")
missing = [key for key in required if not os.environ.get(key)]
if missing:
    raise RuntimeError("Missing required add-on settings: " + ", ".join(missing))

import uvicorn
from main import app

uvicorn.run(app, host="0.0.0.0", port=8111, log_level="info")
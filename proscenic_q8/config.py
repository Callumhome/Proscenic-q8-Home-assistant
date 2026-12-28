import os
import configparser
from pathlib import Path

# 1. Load .env if present (optional)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# 2. Load config.ini from the same directory as this script
_config_file = Path(__file__).parent / "config.ini"
_ini = configparser.ConfigParser()
_ini.read(_config_file)


def _get(env_key: str, ini_key: str, section: str = "tuya", default: str = None) -> str:
    """Returns the env var if set, otherwise the config.ini value, otherwise the default."""
    return os.getenv(env_key) or _ini.get(section, ini_key, fallback=default)


ENDPOINT     = _get("TUYA_ENDPOINT",      "endpoint",      default="https://openapi.tuyaeu.com")
DEVICE_ID    = _get("TUYA_DEVICE_ID",     "device_id")
ACCESS_ID    = _get("TUYA_ACCESS_ID",     "access_id")
ACCESS_SECRET = _get("TUYA_ACCESS_SECRET", "access_secret")
USERNAME     = _get("TUYA_USERNAME",      "username")
PASSWORD     = _get("TUYA_PASSWORD",      "password")
# NOTE: this is the Tuya cloud authorised-login country code, not the
# Smart Life registration country. EU linked accounts commonly need 39
# here even when the mobile country code is different (e.g. 44).
COUNTRY_CODE = _get("TUYA_COUNTRY_CODE",  "country_code",  default="39")
SCHEMA       = _get("TUYA_SCHEMA",        "schema",        default="smartlife")
# Country code the Smart Life account was registered with (e.g. 44 for the
# UK). Only needed to fetch the local key / P2P password from Tuya's mobile
# API; deliberately has no default so a wrong guess cannot burn login
# attempts against the account.
MOBILE_COUNTRY_CODE = _get("TUYA_MOBILE_COUNTRY_CODE", "mobile_country_code", default="")
# Q8 LAN address and its local protocol version, for
# the LAN P2P live map. The IP has no default; the probe reports the
# version that actually authenticates.
DEVICE_IP     = _get("TUYA_DEVICE_IP",     "device_ip",     default="")
LOCAL_VERSION = _get("TUYA_LOCAL_VERSION", "local_version", default="3.3")
# Optional fixed UDP port for the P2P data channel (0 = ephemeral).
# Pinning it lets a firewall rule name a single port.
LIVE_MAP_UDP_PORT = _get("LIVE_MAP_UDP_PORT", "live_map_udp_port", default="0")
# Auto-start the live map while the Q8 is cleaning (default on).
LIVE_MAP_AUTO_START = _get(
    "LIVE_MAP_AUTO_START", "live_map_auto_start", default="true"
).strip().lower() in {"1", "true", "yes", "on"}

_missing = [
    label for label, val in [
        ("TUYA_ACCESS_ID / [tuya] access_id",       ACCESS_ID),
        ("TUYA_ACCESS_SECRET / [tuya] access_secret", ACCESS_SECRET),
        ("TUYA_USERNAME / [tuya] username",          USERNAME),
        ("TUYA_PASSWORD / [tuya] password",          PASSWORD),
        ("TUYA_DEVICE_ID / [tuya] device_id",        DEVICE_ID),
    ]
    if not val
]

if _missing:
    raise ValueError(
        "Missing configuration. Set the following via environment variables or config.ini:\n  "
        + "\n  ".join(_missing)
    )

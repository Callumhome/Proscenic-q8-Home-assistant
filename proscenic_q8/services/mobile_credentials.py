"""Fetch Q8 local/P2P credentials from Tuya's mobile API.

The Smart Life app receives the robot's local key and P2P password from
Tuya's mobile API (``thing.m.rtc.config.get``); neither is exposed through
the public OpenAPI. This module logs in with the Smart Life username and
password already configured in the add-on, retrieves both values, and
stores them in a private file under the add-on data directory.

Credential values are never returned by the HTTP API, logged, or included
in error messages. Callers only learn whether each value is present and
its length.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

RTC_CONFIG_ACTIONS = (
    "thing.m.rtc.config.get",
    "smartlife.m.rtc.config.get",
)

_P2P_PASSWORD_RE = re.compile(r"^[0-9a-fA-F]{8}$")


def credentials_path() -> Path:
    """Return where fetched credentials are stored.

    ``/data`` is the persistent add-on data directory in Home Assistant.
    Outside the add-on (local development/tests) a file next to the working
    directory is used unless ``Q8_CREDENTIALS_FILE`` overrides it.
    """
    override = os.getenv("Q8_CREDENTIALS_FILE")
    if override:
        return Path(override)
    data_dir = Path("/data")
    if data_dir.is_dir():
        return data_dir / "q8_live_map_credentials.json"
    return Path(".q8_live_map_credentials.json")


def _walk(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def extract_p2p_password(response: Any) -> str | None:
    """Find the 8-hex-character P2P password in an rtc.config response."""
    for candidate in _walk(response):
        for field in ("password", "p2pPassword", "p2p_password"):
            value = candidate.get(field)
            if isinstance(value, str) and _P2P_PASSWORD_RE.match(value.strip()):
                return value.strip().lower()
    return None


def extract_local_key(response: Any) -> str | None:
    """Find a local key in a mobile-API response, if one is present."""
    for candidate in _walk(response):
        for field in ("localKey", "local_key"):
            value = candidate.get(field)
            if isinstance(value, str) and len(value) == 16:
                return value
    return None


def _store(payload: dict[str, Any]) -> Path:
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def load_credentials() -> dict[str, Any] | None:
    """Load stored credentials for internal use. Never expose the result."""
    path = credentials_path()
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def credentials_status() -> dict[str, Any]:
    """Report credential presence without revealing any values."""
    payload = load_credentials()
    if not payload:
        return {
            "configured": False,
            "local_key_present": False,
            "p2p_password_present": False,
        }
    local_key = payload.get("local_key")
    p2p_password = payload.get("p2p_password")
    return {
        "configured": bool(local_key and p2p_password),
        "local_key_present": isinstance(local_key, str) and len(local_key) == 16,
        "p2p_password_present": isinstance(p2p_password, str)
        and bool(_P2P_PASSWORD_RE.match(p2p_password)),
        "fetched_at": payload.get("fetched_at"),
        "source_action": payload.get("source_action"),
    }


DEVICE_ACTIONS = (
    ("thing.m.device.get", "4.1"),
    ("tuya.m.device.get", "1.0"),
)


def extract_local_key_for_device(response: Any, device_id: str) -> str | None:
    """Find the local key, preferring a record that names this device.

    Unlike ``tuya_mobile``'s ``get_device_credentials`` this does not
    require a ``secKey``: that field belongs to BLE activation material and
    a Wi-Fi sweeper's device record may not carry it, which made the
    library report the device as not found even though login succeeded.
    """
    fallback = None
    for candidate in _walk(response):
        for field in ("localKey", "local_key"):
            value = candidate.get(field)
            if isinstance(value, str) and len(value) == 16:
                named = str(
                    candidate.get("devId")
                    or candidate.get("deviceId")
                    or candidate.get("id")
                    or ""
                )
                if named == str(device_id):
                    return value
                if fallback is None and not named:
                    fallback = value
    return fallback


def _response_shape(response: Any) -> str:
    """Describe a response's structure for errors, without any values."""
    if not isinstance(response, dict):
        return type(response).__name__
    parts = []
    for key in sorted(response)[:12]:
        value = response[key]
        if isinstance(value, dict):
            parts.append(f"{key}{{{','.join(sorted(value)[:12])}}}")
        elif isinstance(value, list):
            parts.append(f"{key}[{len(value)}]")
        else:
            parts.append(key)
    return ",".join(parts)


async def fetch_credentials(
    *,
    username: str,
    password: str,
    country_code: str,
    device_id: str,
) -> dict[str, Any]:
    """Log in to the Tuya mobile API and store the Q8 credentials.

    Exactly one password submission is attempted, so a wrong country code
    or password cannot lock the account through repeated retries. The
    rtc.config response carries both the P2P password and the local key,
    so it is tried first; device.get actions are the local-key fallback.
    Whatever is found is stored, even if only one value arrives, and the
    returned status reports presence plus a value-free diagnostic.
    """
    if not country_code or not country_code.strip().lstrip("+").isdigit():
        raise ValueError(
            "Set the Smart Life account country code (for example 44 for the "
            "UK) in the add-on configuration before fetching credentials."
        )

    import aiohttp
    from tuya_mobile import TuyaMobileApp, TuyaPasswordClient
    from tuya_mobile.errors import TuyaMobileApiError, TuyaMobileEndpointUnsupported

    diagnostics: list[str] = []
    local_key = None
    p2p_password = None
    source_action = None

    async with aiohttp.ClientSession() as session:
        client = TuyaPasswordClient.for_application(
            TuyaMobileApp.SMART_LIFE,
            session,
            username=username,
            max_login_attempts=1,
        )
        await client.login_with_password(
            password, country_code=country_code.strip().lstrip("+")
        )

        # tuya-mobile has no public rtc.config wrapper yet; the
        # signed/encrypted mobile call is the same one its login method
        # uses.
        for action in RTC_CONFIG_ACTIONS:
            try:
                response = await client._mobile_call(
                    action, "1.0", {"devId": device_id}
                )
            except (TuyaMobileEndpointUnsupported, TuyaMobileApiError) as err:
                diagnostics.append(f"{action}: {type(err).__name__}")
                continue
            diagnostics.append(f"{action}: {_response_shape(response)}")
            p2p_password = p2p_password or extract_p2p_password(response)
            local_key = local_key or extract_local_key_for_device(
                response, device_id
            )
            if p2p_password and source_action is None:
                source_action = action
            if p2p_password and local_key:
                break

        if not local_key:
            for action, version in DEVICE_ACTIONS:
                try:
                    response = await client._mobile_call(
                        action, version, {"devId": device_id}
                    )
                except (TuyaMobileEndpointUnsupported, TuyaMobileApiError) as err:
                    diagnostics.append(f"{action}: {type(err).__name__}")
                    continue
                diagnostics.append(f"{action}: {_response_shape(response)}")
                local_key = extract_local_key_for_device(response, device_id)
                if local_key:
                    break

    if local_key or p2p_password:
        _store(
            {
                "device_id": device_id,
                "local_key": local_key,
                "p2p_password": p2p_password,
                "fetched_at": int(time.time()),
                "source_action": source_action,
            }
        )
    status = credentials_status()
    status["diagnostics"] = diagnostics
    if not status["configured"]:
        missing = [
            name
            for name, present in (
                ("local key", status["local_key_present"]),
                ("P2P password", status["p2p_password_present"]),
            )
            if not present
        ]
        raise RuntimeError(
            "Tuya mobile login succeeded but no "
            + " or ".join(missing)
            + " was returned for this device. Response shapes: "
            + "; ".join(diagnostics)
        )
    return status

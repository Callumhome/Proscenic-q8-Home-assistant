"""Read-only LAN probe for the Q8 local Tuya session (stage 2a).

Proves the three things the P2P live map depends on, without sending any
robot command:

1. TCP 6668 is reachable from the add-on host (VLAN/firewall check).
2. The stored local key authenticates a local session.
3. Which local protocol version the Q8 speaks, and its datapoints.

Only a datapoint *query* is issued. No cleaning, dock, or datapoint-set
commands are sent, and credential values never appear in the result.
"""

from __future__ import annotations

import socket
import time
from typing import Any

from services.mobile_credentials import load_credentials

LOCAL_PORT = 6668
_VERSION_CANDIDATES = (3.3, 3.4, 3.5, 3.1, 3.2)


def _tcp_reachable(ip: str, timeout: float = 4.0) -> dict[str, Any]:
    started = time.monotonic()
    try:
        with socket.create_connection((ip, LOCAL_PORT), timeout=timeout):
            return {
                "reachable": True,
                "connect_ms": round((time.monotonic() - started) * 1000),
            }
    except OSError as err:
        return {"reachable": False, "error": f"{type(err).__name__}: {err}"}


def _summarise_dps(dps: dict[str, Any]) -> dict[str, Any]:
    """Datapoint keys with small scalar values; long strings truncated."""
    summary: dict[str, Any] = {}
    for key in sorted(dps, key=str):
        value = dps[key]
        if isinstance(value, str) and len(value) > 64:
            summary[str(key)] = f"<{len(value)} chars>"
        elif isinstance(value, (str, int, float, bool)) or value is None:
            summary[str(key)] = value
        else:
            summary[str(key)] = type(value).__name__
    return summary


def probe_local_session(
    *, device_id: str, device_ip: str, configured_version: str = ""
) -> dict[str, Any]:
    """Probe the Q8 local session. Read-only; sends no robot commands."""
    if not device_ip or not device_ip.strip():
        raise ValueError(
            "Set tuya_device_ip to the Q8's LAN address in the add-on "
            "configuration before probing the local session."
        )
    credentials = load_credentials() or {}
    local_key = credentials.get("local_key")
    if not isinstance(local_key, str) or len(local_key) != 16:
        raise ValueError(
            "No stored local key. Run POST /robot/map/credentials/fetch first."
        )

    ip = device_ip.strip()
    result: dict[str, Any] = {"device_ip": ip, "tcp_6668": _tcp_reachable(ip)}
    if not result["tcp_6668"]["reachable"]:
        result["hint"] = (
            "TCP 6668 unreachable: check the Q8 IP/DHCP reservation and "
            "that the firewall allows the add-on host to reach the Q8 on "
            "TCP 6668 across the VLANs (no NAT)."
        )
        return result

    import tinytuya

    versions: list[float] = []
    try:
        configured = float(configured_version)
    except (TypeError, ValueError):
        configured = None
    if configured:
        versions.append(configured)
    versions.extend(v for v in _VERSION_CANDIDATES if v not in versions)

    attempts = []
    for version in versions:
        device = tinytuya.Device(
            device_id,
            ip,
            local_key,
            version=version,
            connection_timeout=4,
            connection_retry_limit=1,
            connection_retry_delay=0,
        )
        try:
            device.set_socketTimeout(4)
            status = device.status()
        except Exception as err:  # tinytuya raises broadly on bad sessions
            attempts.append(
                {"version": version, "error": f"{type(err).__name__}: {err}"}
            )
            continue
        finally:
            try:
                device.close()
            except Exception:
                pass
        dps = status.get("dps") if isinstance(status, dict) else None
        if isinstance(dps, dict) and dps:
            result["local_session"] = {
                "authenticated": True,
                "protocol_version": version,
                "datapoints": _summarise_dps(dps),
            }
            result["attempts"] = attempts
            return result
        attempts.append(
            {
                "version": version,
                "error": _summarise_dps(status) if isinstance(status, dict)
                else type(status).__name__,
            }
        )

    result["local_session"] = {"authenticated": False}
    result["attempts"] = attempts
    result["hint"] = (
        "TCP works but no protocol version authenticated. The stored local "
        "key may be stale (re-pairing rotates it) or another local client "
        "may be holding the Q8's limited local sessions."
    )
    return result

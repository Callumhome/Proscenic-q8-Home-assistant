"""Read-only Tuya WebRTC/P2P capability diagnostics for the Proscenic Q8.

The report deliberately exposes metadata only: no auth values, ICE URLs,
credentials, tokens, local keys, full user IDs, or raw endpoint responses.
No WebRTC session is negotiated and no robot command is sent.
"""
import json
from urllib.parse import urlsplit

from fastapi import APIRouter

from config import DEVICE_ID
from services.robot_service import robot_service

router = APIRouter()


def _safe_skill_summary(value):
    """Summarise the advertised media/data capabilities without raw config."""
    if not isinstance(value, str):
        return {"available": False, "reason": "skill_not_string"}
    try:
        skill = json.loads(value)
    except (TypeError, ValueError):
        return {"available": False, "reason": "skill_not_json"}
    if not isinstance(skill, dict):
        return {"available": False, "reason": "skill_not_object"}

    summary = {
        "available": True,
        "keys": sorted(str(key) for key in skill),
        "webrtc_version": skill.get("webrtc")
        if isinstance(skill.get("webrtc"), (str, int, float, bool)) else None,
    }
    for field, safe_fields in (
        ("videos", ("streamType", "width", "height", "codecType", "sampleRate")),
        ("audios", ("channels", "dataBit", "codecType", "sampleRate")),
    ):
        streams = skill.get(field)
        if isinstance(streams, list):
            summary[field[:-1] + "_stream_count"] = len(streams)
            summary[field[:-1] + "_streams"] = [
                {
                    key: item[key]
                    for key in safe_fields
                    if isinstance(item, dict)
                    and isinstance(item.get(key), (str, int, float, bool))
                }
                for item in streams[:8] if isinstance(item, dict)
            ]

    summary["data_channel_advertised"] = any(
        "data" in str(key).lower() or "channel" in str(key).lower()
        for key in skill
    )
    summary["possible_data_or_position_keys"] = _find_capability_keys(skill)
    return summary


def _find_user_id(value, depth=0):
    """Find a UID in SDK token metadata without exposing it."""
    if depth > 4:
        return None
    if isinstance(value, dict):
        for key in ("uid", "user_id", "userId"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip(), key
        for child in value.values():
            found = _find_user_id(child, depth + 1)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for child in value:
            found = _find_user_id(child, depth + 1)
            if found:
                return found
    elif hasattr(value, "__dict__"):
        return _find_user_id(vars(value), depth + 1)
    return None


def _find_capability_keys(value, prefix="", depth=0):
    """Return only key paths that may describe data/position telemetry."""
    if depth > 5:
        return []
    matches = []
    terms = ("data", "channel", "position", "coordinate", "location", "telemetry", "path")
    if isinstance(value, dict):
        for key, child in value.items():
            name = str(key)
            path = f"{prefix}.{name}" if prefix else name
            if any(term in name.lower() for term in terms):
                matches.append(path)
            matches.extend(_find_capability_keys(child, path, depth + 1))
    elif isinstance(value, list):
        for index, child in enumerate(value[:8]):
            matches.extend(_find_capability_keys(child, f"{prefix}[{index}]", depth + 1))
    return sorted(set(matches))[:50]


def _safe_ice_summary(p2p_config):
    """Report ICE server structure and URL schemes only; never expose URLs."""
    if not isinstance(p2p_config, dict):
        return {"available": False, "type": type(p2p_config).__name__}

    candidates = []
    for key in ("ices", "ice_servers", "iceServers", "ice"):
        value = p2p_config.get(key)
        if isinstance(value, list):
            candidates = value
            break
        if isinstance(value, dict):
            nested = value.get("servers") or value.get("urls")
            if isinstance(nested, list):
                candidates = nested
                break

    entries = []
    for item in candidates[:10]:
        if isinstance(item, str):
            urls = [item]
            fields = []
            types = {"value": "str"}
        elif isinstance(item, dict):
            fields = sorted(str(key) for key in item)
            types = {str(key): type(child).__name__ for key, child in item.items()}
            raw_urls = item.get("urls", item.get("url"))
            urls = raw_urls if isinstance(raw_urls, list) else ([raw_urls] if isinstance(raw_urls, str) else [])
        else:
            urls, fields, types = [], [], {"value": type(item).__name__}

        schemes = sorted({
            urlsplit(url).scheme.lower()
            for url in urls if isinstance(url, str) and urlsplit(url).scheme
        })
        entries.append({
            "fields": fields,
            "value_types": types,
            "url_count": len(urls),
            "url_schemes": schemes,
            "username_present": isinstance(item, dict) and bool(item.get("username")),
            "credential_present": isinstance(item, dict) and bool(item.get("credential")),
        })

    return {
        "available": True,
        "config_keys": sorted(str(key) for key in p2p_config),
        "ice_server_count": len(candidates),
        "ice_servers": entries,
    }


@router.get("/robot/map/p2p-diagnostics")
def api_p2p_diagnostics():
    """Read-only P2P capability probe. Does not negotiate a session or send commands."""
    sdk = robot_service.openapi
    token_info = getattr(sdk, "token_info", None)
    found = _find_user_id(token_info)
    report = {
        "diagnostics_version": 2,
        "read_only": True,
        "robot_commands_sent": False,
        "webrtc_session_attempted": False,
        "token_info_available": token_info is not None,
        "user_id_found_in_token_info": found is not None,
        "webrtc_endpoint_checked": False,
    }
    if not found:
        report["token_info_type"] = type(token_info).__name__
        report["token_info_fields"] = sorted(vars(token_info).keys()) if hasattr(token_info, "__dict__") else (
            sorted(token_info.keys()) if isinstance(token_info, dict) else []
        )
        report["note"] = "No user ID found in the SDK token metadata."
        return report

    user_id, source_key = found
    report["user_id_source_field"] = source_key
    report["user_id_masked"] = ("*" * max(4, len(user_id) - 4)) + user_id[-4:]
    endpoints = {
        "user_scoped": f"/v1.0/users/{user_id}/devices/{DEVICE_ID}/webrtc-configs",
        "device_scoped": f"/v1.0/devices/{DEVICE_ID}/webrtc-configs",
    }
    report["webrtc_endpoint_checked"] = True
    report["endpoint_results"] = {}

    for label, path in endpoints.items():
        entry = {}
        try:
            result = sdk.get(path)
            entry["success"] = bool(result.get("success")) if isinstance(result, dict) else False
            if isinstance(result, dict):
                entry["response_code"] = result.get("code")
                entry["response_message"] = result.get("msg")
                payload = result.get("result")
                entry["result_type"] = type(payload).__name__
                entry["result_fields"] = sorted(payload.keys()) if isinstance(payload, dict) else []
                if isinstance(payload, dict):
                    skill = payload.get("skill")
                    p2p_config = payload.get("p2p_config") or payload.get("p2pConfig")
                    entry["supports_webrtc"] = payload.get("supports_webrtc")
                    entry["p2p_type"] = payload.get("p2p_type")
                    entry["protocol_version"] = payload.get("protocol_version")
                    entry["auth_present"] = bool(payload.get("auth"))
                    entry["p2p_config_present"] = bool(p2p_config)
                    entry["moto_id_present"] = bool(payload.get("moto_id"))
                    entry["skill_present"] = bool(skill)
                    entry["skill_media_summary"] = _safe_skill_summary(skill)
                    entry["ice_summary"] = _safe_ice_summary(p2p_config)
                    entry["possible_data_or_position_keys"] = sorted(set(
                        _find_capability_keys(p2p_config) + _find_capability_keys(skill)
                    ))[:50]
            else:
                entry["response_type"] = type(result).__name__
        except Exception as err:
            entry["success"] = False
            entry["error_type"] = type(err).__name__
        report["endpoint_results"][label] = entry

    report["interpretation"] = {
        "ice_configuration_inspected": True,
        "credentials_and_urls_returned": False,
        "session_negotiation_attempted": False,
        "next_requirement": "A separate, protocol-compatible WebRTC signalling and data-channel client is required to test live telemetry.",
    }
    return report

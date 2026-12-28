"""Read-only Tuya WebRTC MQTT signalling transport probe.

Stage 1 of the Q8 P2P investigation:
- request a dedicated Tuya IPC/WebRTC MQTT connection configuration
- connect and subscribe to the documented source topic
- observe/decrypt inbound protocol 302 envelopes when available
- report message structure only; never expose credentials, SDP or ICE candidates

This endpoint does not publish MQTT messages, create a WebRTC offer, or send
commands to the vacuum.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from urllib.parse import urlsplit

from fastapi import APIRouter
from paho.mqtt import client as mqtt
from tuya_iot import TUYA_LOGGER, TuyaOpenMQ

from config import DEVICE_ID
from services.robot_service import robot_service

router = APIRouter()


def _find_uid(value, depth: int = 0):
    if depth > 5:
        return None
    if isinstance(value, dict):
        for key in ("uid", "user_id", "userId"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        for child in value.values():
            found = _find_uid(child, depth + 1)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for child in value:
            found = _find_uid(child, depth + 1)
            if found:
                return found
    elif hasattr(value, "__dict__"):
        return _find_uid(vars(value), depth + 1)
    return None


def _topic_value(value):
    if isinstance(value, dict):
        candidate = value.get("ipc")
        return candidate if isinstance(candidate, str) else None
    return value if isinstance(value, str) else None


def _safe_signal_summary(decoded):
    """Return signalling metadata only. SDP/candidate contents are sensitive."""
    if not isinstance(decoded, dict):
        return {"decoded_type": type(decoded).__name__}

    summary = {
        "protocol": decoded.get("protocol"),
        "protocol_version": decoded.get("pv"),
        "top_level_fields": sorted(str(key) for key in decoded.keys()),
    }
    data = decoded.get("data")
    if isinstance(data, dict):
        header = data.get("header")
        message = data.get("msg")
        if isinstance(header, dict):
            summary["header_type"] = header.get("type")
            summary["header_fields"] = sorted(str(key) for key in header.keys())
            summary["from_present"] = bool(header.get("from"))
            summary["to_matches_q8"] = header.get("to") == DEVICE_ID
            summary["moto_id_present"] = bool(header.get("moto_id"))
            summary["session_id_present"] = bool(header.get("sessionid"))
        if isinstance(message, dict):
            summary["message_fields"] = sorted(str(key) for key in message.keys())
            sdp = message.get("sdp")
            candidate = message.get("candidate")
            summary["sdp_present"] = isinstance(sdp, str) and bool(sdp)
            summary["sdp_length"] = len(sdp) if isinstance(sdp, str) else 0
            summary["candidate_present"] = isinstance(candidate, str) and bool(candidate)
            summary["candidate_length"] = len(candidate) if isinstance(candidate, str) else 0
    return summary


def capture_p2p_signalling(duration_seconds: int = 20) -> dict:
    duration_seconds = max(5, min(45, int(duration_seconds)))
    api = robot_service.openapi
    report = {
        "diagnostics_version": 1,
        "stage": "mqtt_signalling_transport",
        "read_only": True,
        "robot_commands_sent": False,
        "mqtt_publish_performed": False,
        "webrtc_offer_created": False,
        "webrtc_session_attempted": False,
        "duration_seconds": duration_seconds,
        "mqtt_config_requested": False,
        "mqtt_config_available": False,
        "mqtt_connected": False,
        "subscription_requested": False,
        "subscription_acknowledged": False,
        "messages_received": 0,
        "protocol_counts": {},
        "signalling_messages": [],
        "unparsed_messages": 0,
        "errors": [],
    }

    uid = _find_uid(getattr(api, "token_info", None))
    if not uid:
        report["errors"].append("tuya_uid_unavailable")
        return report

    # Tuya requires a client-unique link_id no longer than eight characters.
    link_id = f"{secrets.randbelow(100_000_000):08d}"
    report["mqtt_config_requested"] = True
    # The legacy controller enables verbose SDK logging. Suppress it while
    # obtaining this short-lived MQTT password, then restore the prior level.
    previous_log_level = TUYA_LOGGER.level
    try:
        TUYA_LOGGER.setLevel("WARNING")
        config_response = api.post(
            "/v1.0/open-hub/access/config",
            {
                "uid": uid,
                "link_id": link_id,
                "link_type": "mqtt",
                "topics": "ipc",
            },
        )
    except Exception as err:
        report["errors"].append("mqtt_config_" + type(err).__name__)
        return report
    finally:
        TUYA_LOGGER.setLevel(previous_log_level)

    if not isinstance(config_response, dict) or not config_response.get("success"):
        report["mqtt_config_response_success"] = False
        if isinstance(config_response, dict):
            report["mqtt_config_response_code"] = config_response.get("code")
        report["errors"].append("mqtt_config_rejected")
        return report

    mqtt_config = config_response.get("result")
    if not isinstance(mqtt_config, dict):
        report["errors"].append("mqtt_config_result_invalid")
        return report

    report["mqtt_config_available"] = True
    report["mqtt_config_fields"] = sorted(str(key) for key in mqtt_config.keys())
    source_topic = _topic_value(mqtt_config.get("source_topic"))
    if not source_topic:
        report["errors"].append("ipc_source_topic_missing")
        return report

    broker_url = mqtt_config.get("url")
    parsed = urlsplit(broker_url) if isinstance(broker_url, str) else None
    if (
        parsed is None
        or parsed.scheme not in ("ssl", "mqtt", "tcp")
        or not parsed.hostname
        or not parsed.port
    ):
        report["errors"].append("mqtt_broker_url_invalid")
        return report

    username = mqtt_config.get("username")
    password = mqtt_config.get("password")
    client_id = mqtt_config.get("client_id")
    if not all(isinstance(value, str) and value for value in (username, password, client_id)):
        report["errors"].append("mqtt_credentials_incomplete")
        return report

    report["broker_host"] = parsed.hostname
    report["broker_port"] = parsed.port
    report["source_topic_present"] = True
    report["credential_values_returned"] = False
    report["link_id_returned"] = False

    connected = threading.Event()
    subscribed = threading.Event()
    finished = threading.Event()
    lock = threading.Lock()
    protocol_counts = {}
    signal_messages = []
    unparsed = 0
    callback_errors = []
    decode_mq = TuyaOpenMQ(api)

    def on_connect(client, userdata, flags, rc):
        if rc == 0:
            report["mqtt_connected"] = True
            connected.set()
            report["subscription_requested"] = True
            client.subscribe(source_topic, qos=1)
        else:
            callback_errors.append("mqtt_connect_rc_" + str(rc))
            finished.set()

    def on_subscribe(client, userdata, mid, granted_qos):
        subscribed.set()
        report["subscription_acknowledged"] = True

    def on_message(client, userdata, message):
        nonlocal unparsed
        try:
            envelope = json.loads(message.payload.decode("utf-8"))
            if not isinstance(envelope, dict) or "data" not in envelope:
                with lock:
                    unparsed += 1
                return
            decoded = decode_mq._decode_mq_message(
                envelope["data"], password, envelope.get("t", "")
            )
            summary = _safe_signal_summary(decoded)
            protocol = str(summary.get("protocol", "unknown"))
            with lock:
                protocol_counts[protocol] = protocol_counts.get(protocol, 0) + 1
                if protocol == "302":
                    signal_messages.append(summary)
                else:
                    # Count other traffic, but do not retain device payloads.
                    pass
        except Exception as err:
            with lock:
                unparsed += 1
            callback_errors.append("message_" + type(err).__name__)

    client = None
    try:
        client = mqtt.Client(client_id=client_id)
        client.username_pw_set(username, password)
        client.on_connect = on_connect
        client.on_subscribe = on_subscribe
        client.on_message = on_message
        if parsed.scheme == "ssl":
            client.tls_set()
        client.connect(parsed.hostname, parsed.port, keepalive=30)
        client.loop_start()

        if connected.wait(timeout=12):
            if subscribed.wait(timeout=8):
                finished.wait(timeout=duration_seconds)
            else:
                report["errors"].append("mqtt_subscribe_timeout")
        else:
            report["errors"].append("mqtt_connect_timeout")
    except Exception as err:
        report["errors"].append("mqtt_" + type(err).__name__)
    finally:
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass

    with lock:
        report["messages_received"] = sum(protocol_counts.values()) + unparsed
        report["protocol_counts"] = protocol_counts
        report["signalling_messages"] = signal_messages[:20]
        report["unparsed_messages"] = unparsed
    report["errors"].extend(callback_errors[:10])
    report["capture_complete"] = True
    report["interpretation"] = {
        "mqtt_signalling_transport_tested": True,
        "offer_or_candidate_published": False,
        "session_negotiation_attempted": False,
        "position_data_proven": False,
        "next_stage": (
            "Only proceed to WebRTC offer/answer negotiation if the Q8 responds "
            "to the documented IPC signalling flow and exposes a usable media profile."
        ),
    }
    return report


@router.get("/robot/map/p2p-signalling-diagnostics")
def api_p2p_signalling_diagnostics(duration: int = 20):
    """Connect and listen to Tuya's IPC signalling topic without publishing."""
    return capture_p2p_signalling(duration)

"""Bounded, read-only Tuya MQTT capture for Q8 telemetry discovery.

The probe creates a temporary MQTT subscription, filters to the configured
vacuum, reports only datapoint metadata and selected safe telemetry values,
then disconnects. It never publishes MQTT messages or sends robot commands.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from urllib.parse import urlsplit

from paho.mqtt import client as mqtt
from tuya_iot import TuyaOpenMQ

from config import DEVICE_ID


POSITION_TERMS = (
    "position", "coordinate", "robot_x", "robot_y", "robotx", "roboty",
    "heading", "orientation", "location", "path", "trajectory", "map",
)
SAFE_VALUE_CODES = {
    "power_go", "switch_charge", "mode", "battery", "electricity_left",
    "clean_time", "clean_area", "clean_count", "status", "work_state",
}


def _safe_datapoint(item: dict) -> dict:
    code = str(item.get("code", ""))
    value = item.get("value")
    result = {"code": code, "value_type": type(value).__name__}

    if code == "command_trans":
        result["base64_valid"] = False
        if isinstance(value, str):
            try:
                raw = base64.b64decode(value, validate=True)
                result.update({
                    "base64_valid": True,
                    "decoded_length": len(raw),
                    "decoded_hex": raw[:256].hex(),
                    "truncated": len(raw) > 256,
                })
            except (ValueError, TypeError):
                pass
        return result

    # path_data was previously reduced to its Python type, which discarded
    # the very payload we need to inspect for route/map movement. Keep this
    # read-only summary bounded: length, digest, JSON shape and a short
    # decoded binary prefix. Never publish or replay the value.
    if code == "path_data":
        if isinstance(value, str):
            encoded = value.encode("utf-8", errors="replace")
            result["payload_length"] = len(value)
            result["sha256"] = hashlib.sha256(encoded).hexdigest()
            result["text_preview"] = value[:160]
            try:
                raw = base64.b64decode(value, validate=True)
                result.update({
                    "base64_valid": True,
                    "decoded_length": len(raw),
                    "decoded_hex": raw[:256].hex(),
                    "decoded_truncated": len(raw) > 256,
                })
            except (ValueError, TypeError):
                result["base64_valid"] = False
                try:
                    parsed = json.loads(value)
                    result["json_valid"] = True
                    result["json_type"] = type(parsed).__name__
                    if isinstance(parsed, dict):
                        result["json_fields"] = sorted(str(key) for key in parsed.keys())[:80]
                    elif isinstance(parsed, list):
                        result["json_length"] = len(parsed)
                except (ValueError, TypeError):
                    result["json_valid"] = False
        elif isinstance(value, dict):
            result["value_fields"] = sorted(str(key) for key in value.keys())[:80]
            result["sha256"] = hashlib.sha256(
                json.dumps(value, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
        elif isinstance(value, list):
            result["value_length"] = len(value)
            result["sha256"] = hashlib.sha256(
                json.dumps(value, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
        return result

    if any(term in code.lower() for term in POSITION_TERMS):
        if isinstance(value, (str, int, float, bool)) or value is None:
            result["value"] = value
        elif isinstance(value, dict):
            result["value_fields"] = sorted(str(key) for key in value.keys())
        elif isinstance(value, list):
            result["value_length"] = len(value)
        return result

    if code in SAFE_VALUE_CODES and (
        isinstance(value, (str, int, float, bool)) or value is None
    ):
        result["value"] = value
    elif isinstance(value, (dict, list)):
        result["value_fields" if isinstance(value, dict) else "value_length"] = (
            sorted(str(key) for key in value.keys())
            if isinstance(value, dict) else len(value)
        )
    return result


def capture_q8_mqtt(api, duration_seconds: int = 20) -> dict:
    """Capture a short window of Q8-only Tuya MQTT reports without publishing."""
    duration_seconds = max(5, min(60, int(duration_seconds)))
    report = {
        "read_only": True,
        "robot_commands_sent": False,
        "mqtt_publish_performed": False,
        "duration_seconds": duration_seconds,
        "mqtt_config_available": False,
        "mqtt_connected": False,
        "subscriptions": 0,
        "messages_received": 0,
        "mqtt_callbacks_received": 0,
        "non_q8_messages": 0,
        "subscription_acks": 0,
        "topics_received": [],
        "protocol_counts": {},
        "decoded_data_key_sets": [],
        "dev_id_field_present": 0,
        "dev_id_matches_q8": 0,
        "status_code_sets": [],
        "envelope_key_sets": [],
        "decoded_top_level_key_sets": [],
        "decoded_field_types": [],
        "decoded_data_types": [],
        "nested_data_json_parsed": 0,
        "nested_data_json_failed": 0,
        "nested_data_key_sets": [],
        "device_messages": 0,
        "datapoints": [],
        "command_trans_packets": [],
        "command_trans_packet_summary": [],
        "command_trans_byte_variation": [],
        "path_data_packets": [],
        "path_data_packet_summary": [],
        "position_candidates": [],
        "errors": [],
    }

    mq = TuyaOpenMQ(api)
    try:
        mq_config = mq._get_mqtt_config()
    except Exception as err:
        report["errors"].append("mqtt_config_" + type(err).__name__)
        return report

    if mq_config is None or not mq_config.url or not mq_config.source_topic:
        report["errors"].append("mqtt_config_unavailable")
        return report

    report["mqtt_config_available"] = True
    topics = list(mq_config.source_topic.values())
    report["subscriptions"] = len(topics)

    url = urlsplit(mq_config.url)
    if url.scheme not in ("ssl", "mqtt", "tcp") or not url.hostname or not url.port:
        report["errors"].append("mqtt_endpoint_invalid")
        return report

    received = []
    lock = threading.Lock()
    finished = threading.Event()
    connected = threading.Event()
    callback_errors = []
    topic_names = set()
    callback_count = 0
    non_q8_count = 0
    subscription_ack_count = 0
    protocol_counts = {}
    data_key_sets = set()
    dev_id_present_count = 0
    dev_id_match_count = 0
    status_code_sets = set()
    envelope_key_sets = set()
    decoded_top_level_key_sets = set()
    decoded_field_types = set()
    decoded_data_types = set()
    nested_data_json_parsed = 0
    nested_data_json_failed = 0
    nested_data_key_sets = set()

    def on_connect(client, userdata, flags, rc):
        if rc != 0:
            callback_errors.append("connect_rc_" + str(rc))
            finished.set()
            return
        report["mqtt_connected"] = True
        connected.set()
        for topic in topics:
            client.subscribe(topic)

    def on_subscribe(client, userdata, mid, granted_qos):
        nonlocal subscription_ack_count
        subscription_ack_count += 1

    def on_message(client, userdata, message):
        nonlocal callback_count, non_q8_count, dev_id_present_count, dev_id_match_count, nested_data_json_parsed, nested_data_json_failed
        callback_count += 1
        topic_names.add(str(message.topic).split("/")[-1][:80])
        try:
            envelope = json.loads(message.payload.decode("utf-8"))
            if isinstance(envelope, dict):
                envelope_key_sets.add(tuple(sorted(str(key) for key in envelope.keys())))
            timestamp = envelope.get("t", "")
            decoded = mq._decode_mq_message(
                envelope["data"], mq_config.password, timestamp
            )
            if not isinstance(decoded, dict):
                decoded_field_types.add(("decoded_root", type(decoded).__name__))
                return
            decoded_top_level_key_sets.add(tuple(sorted(str(key) for key in decoded.keys())))
            decoded_field_types.update(
                (str(key), type(value).__name__)
                for key, value in decoded.items()
            )
            protocol = str(decoded.get("protocol", "unknown"))
            protocol_counts[protocol] = protocol_counts.get(protocol, 0) + 1
            # Smart Home MQTT can decrypt directly to a device report
            # (devId/productKey/status), without a nested "data" wrapper.
            # Support both direct and wrapped envelope shapes.
            if "devId" in decoded and "status" in decoded:
                data = decoded
            else:
                data = decoded.get("data", {})
            decoded_data_types.add(type(data).__name__)
            # Tuya Smart Home MQTT can wrap the device report as a JSON string
            # inside the already-decrypted envelope. Parse only valid JSON and
            # expose field names/types, never raw nested payload values.
            if isinstance(data, str):
                try:
                    nested_data = json.loads(data)
                    if isinstance(nested_data, dict):
                        data = nested_data
                        nested_data_json_parsed += 1
                        nested_data_key_sets.add(tuple(sorted(str(key) for key in data.keys())))
                    else:
                        nested_data_json_failed += 1
                except (json.JSONDecodeError, TypeError):
                    nested_data_json_failed += 1
            if isinstance(data, dict):
                data_key_sets.add(tuple(sorted(str(key) for key in data.keys())))
                if "devId" in data:
                    dev_id_present_count += 1
                if data.get("devId") == DEVICE_ID:
                    dev_id_match_count += 1
            if not isinstance(data, dict) or data.get("devId") != DEVICE_ID:
                status = data.get("status", []) if isinstance(data, dict) else []
                if isinstance(status, list):
                    codes = tuple(sorted(
                        str(item.get("code")) for item in status
                        if isinstance(item, dict) and "code" in item
                    ))
                    if codes:
                        status_code_sets.add(codes)
                non_q8_count += 1
                return

            status = data.get("status", [])
            safe_items = [
                _safe_datapoint(item)
                for item in status
                if isinstance(item, dict) and "code" in item
            ] if isinstance(status, list) else []

            sample = {
                "protocol": decoded.get("protocol"),
                "timestamp": timestamp,
                "datapoints": safe_items,
            }
            with lock:
                received.append(sample)
        except Exception as err:
            callback_errors.append("message_" + type(err).__name__)

    client = None
    try:
        # Tuya's pinned SDK uses the Paho callback API v1 constructor.
        client = mqtt.Client(client_id=mq_config.client_id)
        client.username_pw_set(mq_config.username, mq_config.password)
        client.on_connect = on_connect
        client.on_message = on_message
        client.on_subscribe = on_subscribe
        if url.scheme == "ssl":
            client.tls_set()
        client.connect(url.hostname, url.port, keepalive=30)
        client.loop_start()

        if connected.wait(timeout=10):
            finished.wait(timeout=duration_seconds)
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
        report["mqtt_callbacks_received"] = callback_count
        report["non_q8_messages"] = non_q8_count
        report["subscription_acks"] = subscription_ack_count
        report["topics_received"] = sorted(topic_names)
        report["protocol_counts"] = protocol_counts
        report["decoded_data_key_sets"] = [list(keys) for keys in sorted(data_key_sets)][:10]
        report["dev_id_field_present"] = dev_id_present_count
        report["dev_id_matches_q8"] = dev_id_match_count
        report["status_code_sets"] = [list(codes) for codes in sorted(status_code_sets)][:10]
        report["envelope_key_sets"] = [list(keys) for keys in sorted(envelope_key_sets)][:10]
        report["decoded_top_level_key_sets"] = [list(keys) for keys in sorted(decoded_top_level_key_sets)][:10]
        report["decoded_field_types"] = [list(item) for item in sorted(decoded_field_types)][:30]
        report["decoded_data_types"] = sorted(decoded_data_types)
        report["nested_data_json_parsed"] = nested_data_json_parsed
        report["nested_data_json_failed"] = nested_data_json_failed
        report["nested_data_key_sets"] = [list(keys) for keys in sorted(nested_data_key_sets)][:10]
        report["messages_received"] = len(received)
        report["device_messages"] = len(received)
        all_items = [
            item for sample in received for item in sample["datapoints"]
        ]
        report["datapoints"] = all_items[:60]
        path_data_packets = [
            (sample["timestamp"], item)
            for sample in received
            for item in sample["datapoints"]
            if item.get("code") == "path_data"
        ]
        report["path_data_packets"] = [
            {"timestamp": timestamp, **item}
            for timestamp, item in path_data_packets[:30]
        ]
        path_groups = {}
        for timestamp, item in path_data_packets:
            digest = item.get("sha256") or ("no-digest-" + str(item.get("value_type")))
            group = path_groups.setdefault(digest, {
                "sha256": digest,
                "value_type": item.get("value_type"),
                "payload_length": item.get("payload_length", item.get("value_length")),
                "decoded_length": item.get("decoded_length"),
                "count": 0,
                "first_timestamp": timestamp,
                "last_timestamp": timestamp,
            })
            group["count"] += 1
            group["last_timestamp"] = timestamp
        report["path_data_packet_summary"] = sorted(
            path_groups.values(),
            key=lambda item: (-item["count"], str(item["sha256"]))
        )[:30]

        command_packets = [
            (sample["timestamp"], item.get("decoded_hex"))
            for sample in received
            for item in sample["datapoints"]
            if item.get("code") == "command_trans"
            and item.get("base64_valid")
            and isinstance(item.get("decoded_hex"), str)
        ]
        report["command_trans_packets"] = [
            {"timestamp": timestamp, "decoded_hex": packet_hex}
            for timestamp, packet_hex in command_packets[:20]
        ]

        # Summarise packet diversity and byte positions that change over the
        # capture. This is descriptive only; no coordinate interpretation yet.
        packet_groups = {}
        for timestamp, packet_hex in command_packets:
            try:
                raw = bytes.fromhex(packet_hex)
            except ValueError:
                continue
            key = raw.hex()
            group = packet_groups.setdefault(key, {
                "decoded_length": len(raw),
                "decoded_hex": key,
                "count": 0,
                "first_timestamp": timestamp,
                "last_timestamp": timestamp,
            })
            group["count"] += 1
            group["last_timestamp"] = timestamp

        report["command_trans_packet_summary"] = sorted(
            packet_groups.values(),
            key=lambda item: (-item["count"], item["decoded_length"], item["decoded_hex"])
        )[:30]

        by_length = {}
        for _, packet_hex in command_packets:
            try:
                raw = bytes.fromhex(packet_hex)
            except ValueError:
                continue
            by_length.setdefault(len(raw), []).append(raw)

        variation = []
        for packet_length, packets in sorted(by_length.items()):
            changing = []
            for offset in range(packet_length):
                values = sorted({packet[offset] for packet in packets})
                if len(values) > 1:
                    changing.append({
                        "byte_offset": offset,
                        "unique_value_count": len(values),
                        "min": min(values),
                        "max": max(values),
                        "sample_values": values[:16],
                    })
            variation.append({
                "decoded_length": packet_length,
                "packet_count": len(packets),
                "changing_byte_offsets": changing,
            })
        report["command_trans_byte_variation"] = variation
        report["position_candidates"] = [
            {
                "timestamp": sample["timestamp"],
                **item,
            }
            for sample in received
            for item in sample["datapoints"]
            if any(term in item.get("code", "").lower() for term in POSITION_TERMS)
        ][:30]

    if callback_errors:
        report["errors"].extend(callback_errors[:10])
    report["capture_complete"] = True
    return report

import base64

from tuya_iot import TuyaOpenAPI, TUYA_LOGGER

import config


def make_room_payload(room_id: int) -> str:
    """
    Generate the base64 command_trans payload for a given numeric room ID.

    Proscenic Q8 packet format (reverse-engineered):
    AA 00 04 14 01 01 [room_id] [checksum]
    """
    checksum = (0x14 + 0x01 + 0x01 + room_id) & 0xFF
    prefix = bytes((0xAA, 0x00, 0x04, 0x14, 0x01, 0x01))
    return base64.b64encode(
        prefix + bytes((room_id, checksum))
    ).decode()


def _room_names() -> dict[int, str]:
    """Enabled room IDs with names from the room_labels option.

    Defaults are the IDs observed on one tested Q8 map (room 4 was an
    outside-map artefact there); set ROOM_IDS / ROOM_LABELS in the
    add-on configuration for your own map.
    """
    import os

    labels = {}
    for pair in os.getenv("ROOM_LABELS", "").split(","):
        key, sep, name = pair.partition("=")
        if sep and key.strip().isdigit() and name.strip():
            labels[int(key.strip())] = name.strip().lower()
    ids = []
    for part in os.getenv("ROOM_IDS", "1,2,3,5").split(","):
        if part.strip().isdigit():
            ids.append(int(part.strip()))
    return {i: labels.get(i, f"room {i}") for i in ids}


class RobotService:
    ROOM_NAMES = _room_names()

    def __init__(self):
        TUYA_LOGGER.setLevel("DEBUG")

        self.openapi = TuyaOpenAPI(
            config.ENDPOINT,
            config.ACCESS_ID,
            config.ACCESS_SECRET,
        )

        self.openapi.connect(
            config.USERNAME,
            config.PASSWORD,
            config.COUNTRY_CODE,
            config.SCHEMA,
        )

    def clean_room(self, room: int | str):
        """
        Clean a room by numeric ID or configured name.
        Reject IDs that are not enabled in ROOM_IDS.
        """

        try:
            room_id = int(room)
        except (ValueError, TypeError):
            name_to_id = {
                v: k for k, v in self.ROOM_NAMES.items()
            }

            if room not in name_to_id:
                return {
                    "success": False,
                    "error": f"Unknown room '{room}'. Use one of: {', '.join(name_to_id)}",
                }

            room_id = name_to_id[room]

        if room_id not in self.ROOM_NAMES:
            return {
                "success": False,
                "error": (
                    f"Room ID {room_id} is not an enabled room. "
                    f"Available room IDs: {', '.join(map(str, self.ROOM_NAMES))}"
                ),
            }

        payload = make_room_payload(room_id)

        cmd = {
            "commands": [
                {
                    "code": "command_trans",
                    "value": payload,
                }
            ]
        }

        return self.openapi.post(
            f"/v1.0/iot-03/devices/{config.DEVICE_ID}/commands",
            cmd,
        )

    def mop(self):
        """
        Experimental mop sequence captured from the Smart Life app on
        one tested Q8 (rooms 5 + 3, dock after 23 minutes). The room
        selection is inside an opaque captured packet, so verify it
        matches your map before relying on it.
        """
        import time

        commands_url = f"/v1.0/iot-03/devices/{config.DEVICE_ID}/commands"
        water = self.openapi.post(commands_url, {"commands": [{"code": "cistern", "value": "low"}]})
        mop_mode = self.openapi.post(commands_url, {"commands": [{"code": "command_trans", "value": "qgABFxc="}]})
        partition = self.openapi.post(commands_url, {"commands": [{"code": "command_trans", "value": "qgAUGwEABPtzArL+OQKy/jn8z/tz/M9o"}]})
        mode = self.openapi.post(commands_url, {"commands": [{"code": "mode", "value": "select_room"}]})
        start = self.openapi.post(commands_url, {"commands": [{"code": "power_go", "value": True}]})
        time.sleep(23 * 60)
        return_home = self.openapi.post(commands_url, {"commands": [{"code": "switch_charge", "value": True}]})
        return {"water": water, "mop_mode": mop_mode, "partition": partition, "mode": mode, "start": start, "return_home": return_home}


    def return_to_base(self):
        cmd = {
            "commands": [
                {
                    "code": "switch_charge",
                    "value": True,
                }
            ]
        }

        return self.openapi.post(
            f"/v1.0/iot-03/devices/{config.DEVICE_ID}/commands",
            cmd,
        )


robot_service = RobotService()

# Proscenic Q8 for Home Assistant

A Home Assistant add-on for the **Proscenic Q8** robot vacuum (Smart
Life / Tuya), built because Tuya's cloud real-time map endpoint returns
nothing for this model. It provides:

- **Live map** — rooms, cleaning path, charger, and a robot marker that
  faces its direction of travel, streamed over the Tuya P2P LAN
  protocol. Served as a PNG still and as an MJPEG stream (up to
  ~5 fps, with the robot icon interpolated between the robot's ~3 s
  updates) you can pair as a Generic Camera.
- **Auto-start** — the live stream starts when the robot cleans and
  stops a couple of minutes after it docks.
- **Room cleaning, mop sequence, dock, and status** over a small HTTP
  API on port 8111, for use from Home Assistant REST commands.

> **Experimental.** Developed and tested against a single Q8 and
> firmware. Room IDs, map cell values, and the captured mop sequence
> may differ on your robot/map. Supervise the first runs, and use at
> your own risk. Not affiliated with Proscenic, Tuya, or Smart Life.

## Privacy and safety

- This repository contains **no credentials and no personal setup
  details**. Your Tuya keys, Smart Life login, device ID, room names,
  and the fetched local key / P2P password live only in your Home
  Assistant add-on configuration and its private data folder.
- The add-on API on TCP **8111 is unauthenticated**. Keep it reachable
  only from Home Assistant / trusted LAN hosts. Never expose it to the
  internet or untrusted networks.
- The rendered map shows your floor plan and robot position. Treat the
  image URL like a camera feed.

## Requirements

- Home Assistant OS / Supervised with add-on support (amd64).
- A Proscenic Q8 already set up in the **Smart Life** app.
- A Tuya IoT Platform project linked to that Smart Life account
  (for the cloud API access ID/secret and device ID).
- Network reachability from the Home Assistant host to the robot:
  TCP 6668, plus UDP both ways for the P2P data channel. Give the
  robot a DHCP reservation / static IP. If they are on different
  VLANs, use plain routing with no NAT and scope firewall rules to
  the two host IPs.

## Install

1. In Home Assistant: **Settings → Add-ons → Add-on store → ⋮ →
   Repositories**, add:
   `https://github.com/Callumhome/Proscenic-q8-Home-assistant`
2. Install **Proscenic Q8 Controller**.
3. Configure (see below), start the add-on, and check its log.

## Configuration

| Option | What it is |
| --- | --- |
| `tuya_access_id` / `tuya_access_secret` | Tuya IoT Platform project credentials |
| `tuya_username` / `tuya_password` | Smart Life app login |
| `tuya_device_id` | The Q8's device ID (Tuya IoT Platform → Devices, or Smart Life → device info) |
| `tuya_endpoint` | Regional endpoint, e.g. EU `https://openapi.tuyaeu.com`, US `https://openapi.tuyaus.com` |
| `tuya_country_code` | Cloud authorised-login country code. Leave at `39` for EU Smart Life linked accounts unless login fails — this is **not** your registration country (that is `tuya_mobile_country_code`) |
| `tuya_schema` | Usually `smartlife` |
| `tuya_mobile_country_code` | Country code your Smart Life account was registered with, e.g. `44` |
| `tuya_device_ip` | The robot's LAN IP |
| `tuya_local_version` | Local protocol version, usually `3.3` |
| `live_map_udp_port` | `0` = ephemeral; pin a port to scope firewall rules |
| `live_map_auto_start` | Start the live map automatically while cleaning |
| `room_labels` | Optional, e.g. `1=Name,2=Name,3=Name,5=Name` |
| `room_ids` | Enabled room IDs, default `1,2,3,5` |

## First-run checklist

Replace `<ha-ip>` with your Home Assistant host's address.

1. **Fetch the local codes** (once): the live map needs the robot's
   local key and P2P password. The add-on retrieves them from Tuya's
   mobile API using your configured Smart Life login — no rooted
   phone or emulator needed:

   ```bash
   curl -X POST http://<ha-ip>:8111/robot/map/credentials/fetch
   curl http://<ha-ip>:8111/robot/map/credentials/status
   ```

   You want `"configured": true`. The values themselves are never
   returned by the API.
2. **Check the local session:**
   `curl http://<ha-ip>:8111/robot/map/local-probe`
   — reachable, authenticated, protocol version.
3. **Start the live map:**
   `curl -X POST http://<ha-ip>:8111/robot/map/live/start`, then
   `curl http://<ha-ip>:8111/robot/map/live-status` until
   `"stage": "streaming"`. The image is at
   `http://<ha-ip>:8111/robot/map/live-render`.
   With auto-start on, this happens by itself on the next clean.
4. **Dashboard:** add a **Generic Camera** integration with Still
   Image URL `http://<ha-ip>:8111/robot/map/live-render` and Stream
   Source `http://<ha-ip>:8111/robot/map/live-stream`, set the frame
   rate to 5, then put the camera entity on a Picture Entity card
   with `camera_view: live`. (With `camera_view: auto` Home Assistant
   only refreshes the still about every 10 seconds.) The robot still
   only sends new map data roughly every 3 seconds; the stream sends
   a frame as soon as data arrives and interpolates the robot icon
   in between, so movement looks smooth rather than steppy. Before
   the first live frame the stream shows the cached saved map (or a
   placeholder), so the card does not go unavailable after a restart.

## API summary

| Endpoint | Purpose |
| --- | --- |
| `GET /robot/status` | Cleaning/charging/etc. plus telemetry |
| `GET /robot/clean/{room}` | Clean a room by ID or configured name |
| `GET /robot/mop` | Experimental captured mop sequence |
| `GET /robot/return` | Return to dock |
| `POST /robot/map/live/start` / `stop` | Manual live-map control |
| `GET /robot/map/live-status` | Stream stage and diagnostics |
| `GET /robot/map/live-render` | Live map PNG (saved-map fallback before first frame) |
| `GET /robot/map/live-stream` | Live map MJPEG stream (~5 fps, interpolated icon) |
| `GET /robot/map/local-probe` | Read-only LAN session check |
| `POST /robot/map/credentials/fetch` | Fetch local key + P2P password |
| `GET /robot/map/credentials/status` | Presence only, never values |

## Credits and licence

The Tuya P2P live-map protocol implementation is adapted from the
MIT-licensed
[Tkd-Alex/tuya-vacuum-local](https://github.com/Tkd-Alex/tuya-vacuum-local)
project; see the attribution in `proscenic_q8/services/p2p_live.py`.

Licensed under the MIT licence — see [LICENSE](LICENSE).

# Proscenic Q8 Controller — Home Assistant add-on

This add-on packages the existing Proscenic Q8 Tuya controller for Home Assistant OS.

## Privacy note

This repository contains no credentials or personal network details.
Your Tuya credentials, device ID, room names (`room_labels`), and the
fetched local key / P2P password live only in your Home Assistant
add-on configuration and its private data folder — never commit them.

## Install

Add this repository to the Home Assistant add-on store, or install as
a local add-on:

1. Download the repository ZIP from GitHub.
2. Extract it on a computer.
3. Copy the folder `proscenic_q8` into Home Assistant's `/addons/local/proscenic_q8` folder (create `local` if it does not exist). The folder must directly contain `config.yaml`, `Dockerfile`, and the Python files.
4. In Home Assistant, open **Settings → Apps → Install app**, then use the menu to check for updates / reload local apps. Install **Proscenic Q8 Controller**.
5. Open its Configuration tab and enter the five required Tuya values. Keep the optional region values at their existing defaults unless your existing working configuration uses different values.
6. Start the add-on and inspect its logs.

## API

The add-on exposes port 8111:

- `GET /robot/clean/{room}`
- `GET /robot/mop`
- `GET /robot/stop`
- `GET /robot/status` — read-only current state, battery, fault, and basic cleaning telemetry.
- `GET /robot/map/live-render` — live map PNG still (saved-map fallback).
- `GET /robot/map/live-stream` — live map MJPEG stream (~5 fps) for a
  Generic Camera Stream Source; see DOCS.md.

The existing room IDs and mop command sequence are retained. The mop endpoint deliberately keeps the existing approximately 23-minute wait before sending the return-to-dock command.

## Network security

The API currently preserves the existing controller's unauthenticated HTTP endpoints for compatibility with existing Home Assistant REST commands. Restrict TCP port 8111 in your firewall so only Home Assistant can reach it. Do not expose this port to the Internet or general client VLANs.

## Migration safety

Keep any existing controller running until the add-on has started successfully and each required command has been tested. Do not run two controllers against the vacuum at the same time.


## Q8 live-map investigation

Version 1.0.25 adds a read-only Tuya WebRTC signalling transport probe:

- `GET /robot/map/p2p-diagnostics` inspects the device's advertised WebRTC/P2P capability metadata.
- `GET /robot/map/p2p-signalling-diagnostics?duration=20` requests a dedicated Tuya `ipc` MQTT configuration, connects to its source topic, and listens for protocol 302 signalling messages.

The signalling probe does **not** publish MQTT messages, create a WebRTC offer, negotiate a session, or send robot commands. It reports message structure only; credentials, SDP and ICE candidate contents are not returned. A successful MQTT subscription does not prove that the Q8 exposes robot coordinates. The documented Tuya WebRTC flow is intended for audio/video devices, so a usable Q8 media profile and device response must be established before attempting negotiation.

The existing saved-map image and renderer endpoints remain unchanged:
- `GET /robot/map/image`
- `GET /robot/map/render`

Confirmed room IDs remain 1, 2, 3 and 5 (labels configurable, see `room_labels`). Room 4 remains excluded as an invalid outside-map artefact.

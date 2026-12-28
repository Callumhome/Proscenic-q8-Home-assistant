# Configuration and testing

Configure the five required Tuya values in the add-on Configuration tab. These are stored by Home Assistant in the add-on's private data directory and are not baked into the Docker image.

The optional endpoint, country code, and schema should match your working values. Set the country code for your own account.

After starting, open the add-on's Web UI is not enabled; test the API from Home Assistant or a trusted machine on the trusted network.

Suggested safe first checks:
1. Confirm the add-on log reports a successful startup.
2. Confirm TCP port 8111 is reachable from Home Assistant.
3. Only after any other controller is stopped, test a single room-clean command.
4. Test return-to-base.
5. Test the mop sequence separately, knowing it waits approximately 23 minutes before issuing the dock command.

Do not test the new controller while another controller is simultaneously controlling the same robot.

## Live-map credentials (1.0.27)

To fetch the Q8 local key and P2P password for the upcoming LAN live map:

1. Set `tuya_mobile_country_code` to the country code your Smart Life
   account was registered with (44 for the UK) and restart the add-on.
2. Send `POST http://<add-on-host>:8111/robot/map/credentials/fetch`
   (for example with a Home Assistant `rest_command`, or `curl -X POST`
   from a trusted machine). The response only confirms whether each
   credential is now stored; values are never returned.
3. Check `GET /robot/map/credentials/status` at any time.

Exactly one Smart Life login attempt is made per fetch, so check the
country code and password first. If the account requires captcha or MFA,
the fetch fails with that error and nothing is stored.

## Local session probe (1.0.29)

After the credential fetch reports `configured: true`:

1. Give the Q8 a DHCP reservation and set `tuya_device_ip` to its address
   on the IoT VLAN, then restart the add-on.
2. Allow the add-on host to reach the Q8 on **TCP 6668** (and later UDP
   both ways for the P2P data channel), scoped to those two addresses,
   with no NAT between the VLANs.
3. Open `GET http://<add-on-host>:8111/robot/map/local-probe`. A good
   result shows `tcp_6668.reachable: true` and
   `local_session.authenticated: true` with the protocol version and
   datapoints. The probe sends no robot commands.

## P2P live map (1.0.30)

Manual start/stop only — nothing runs until you start it, and the local
link never sends cleaning/dock/datapoint commands. Test in stages while
watching the robot: docked first, then a short supervised clean, comparing
the marker/path with the Smart Life app before trusting it on a dashboard.

Firewall (scoped to the HA/add-on host and the Q8 addresses, no NAT):

- HA host -> Q8 **TCP 6668** (local session + P2P signalling)
- HA host -> Q8 **UDP** (STUN checks + KCP data; the Q8 picks its port
  per session)
- Q8 -> HA host **UDP** (the Q8 is the ICE controlling agent and sends
  checks to the advertised candidate). Set `live_map_udp_port` to a fixed
  port to scope this rule to that single port instead of ephemeral ports.

Endpoints:

1. `POST http://<add-on-host>:8111/robot/map/live/start`
2. `GET http://<add-on-host>:8111/robot/map/live-status` — watch `stage`
   move `local_connecting -> signalling -> ice -> connected -> streaming`,
   with per-file size/age/count and `last_error` naming the failing stage.
   An ICE timeout almost always means the UDP rules above are missing.
3. `GET http://<add-on-host>:8111/robot/map/live-render` — PNG of the
   latest frame. Before the first frame of a session it serves the
   cached saved map instead, so the card is not unavailable after a
   restart; the `X-Q8-Map-Source` header says `live` or `saved`.
4. `POST http://<add-on-host>:8111/robot/map/live/stop` when done.

Home Assistant pairing: add a **Generic Camera** with Still Image URL
`http://<add-on-host>:8111/robot/map/live-render` and Stream Source
`http://<add-on-host>:8111/robot/map/live-stream` (MJPEG), frame rate
5, then put the camera entity on a dashboard picture-entity card with
`camera_view: live`. See "MJPEG live stream" below.

## Live-map auto-start (1.0.31)

With `live_map_auto_start` on (the default), the add-on polls the Q8's
cloud status every ~20 seconds and manages the live map for you:

- **Cleaning or returning** → the P2P stream starts automatically.
- **Paused** → the stream keeps running.
- **Charging/stopped for ~2 minutes** → the stream stops, after the
  final path and docking have been captured.
- **Manual stop** (`POST /robot/map/live/stop`) → auto-start is
  suppressed until the current clean ends; the next clean starts the
  stream again. Manual start clears the suppression immediately.

`GET /robot/map/live-status` shows an `auto_start` block with the last
observed state and action. The watcher never sends robot commands.

Pair the map in Home Assistant as a **Generic Camera** (Settings →
Devices & services → Add integration): Still Image URL
`http://<add-on-host>:8111/robot/map/live-render`, Stream Source
`http://<add-on-host>:8111/robot/map/live-stream`, frame rate 5, then
add a Picture Entity card for that camera with `camera_view: live`.
Before the first live frame of a session both endpoints serve the
cached saved map, so the card shows your rooms straight away and
switches to the live map once a clean (or a manual live start)
streams.

## MJPEG live stream (1.0.35)

`GET /robot/map/live-stream` serves the live map as a multipart MJPEG
stream at up to ~5 fps, for use as a Generic Camera **Stream Source**
(keep `live-render` as the Still Image URL) or an MJPEG IP Camera.
Set the Generic Camera frame rate to 5 and the dashboard
picture-entity card to `camera_view: live`; with `camera_view: auto`
Home Assistant only refreshes the still image about every 10 seconds.

The robot itself still only pushes new map/path data roughly every
3 seconds — that cannot be sped up. The stream sends a frame as soon
as new data arrives and interpolates the robot icon between updates
(clamped to one update interval, snapping on sharp turns or jumps),
so the icon glides instead of jumping every few seconds. When idle
it repeats the last frame as a heartbeat. Before the first live
frame it streams the cached saved map, or a simple placeholder if
that is unavailable too, so the camera does not go unavailable.
Existing setups keep working unchanged; adding the Stream Source is
optional but recommended.

## Robot icon (1.0.32)

The live render draws the Q8 as a small top-down robot vacuum at its
current position, facing its direction of travel, instead of a plain dot.

## Room labels (1.0.33)

Map room labels default to "Room 1", "Room 2", etc. Set `room_labels`
to a comma list such as `1=Name,2=Name,3=Name,5=Name` to show your
own room names on the rendered map.


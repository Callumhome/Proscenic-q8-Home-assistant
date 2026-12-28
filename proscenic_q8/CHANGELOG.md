# Proscenic Q8 Controller changelog

## 1.0.35

- New `GET /robot/map/live-stream` MJPEG endpoint (up to ~5 fps) for
  use as a Generic Camera Stream Source with `camera_view: live`, so
  the dashboard updates as soon as the robot pushes new map data
  (~every 3 s) instead of Home Assistant's ~10 s still-image refresh.
  The robot icon is interpolated between updates (clamped, snapping
  on sharp turns/jumps), idle frames heartbeat, and before the first
  live frame the stream serves the cached saved map or a placeholder.
- The live-render endpoint now serves the cached saved map before the
  first live frame of a session (for example after an add-on restart
  while docked), so the dashboard card shows the rooms instead of going
  unavailable. The saved copy is refreshed at most every 15 minutes and
  the `X-Q8-Map-Source` header reports `live` or `saved`.

## 1.0.34

- Restore `tuya_country_code` default `39`: the Tuya cloud
  authorised-login country code is not the Smart Life registration
  country, and EU linked accounts commonly require 39 (using the
  registration country returns "permission deny").

## 1.0.33

- Live map over the Tuya P2P LAN protocol with auto-start while
  cleaning, robot-vacuum marker facing direction of travel, and
  Generic Camera pairing for Home Assistant dashboards.
- Room labels/IDs configurable (`room_labels`, `room_ids`); generic
  defaults, no personal setup details in the repository.
- Local key / P2P password fetched from Tuya's mobile API using the
  Smart Life credentials already in the add-on configuration.

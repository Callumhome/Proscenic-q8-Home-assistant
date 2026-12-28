# Proscenic Q8 Controller changelog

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

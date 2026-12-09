#!/usr/bin/env bash
# The whole world at low detail (zoom 0 to 6: land, sea, borders, big places; about 45 MB) into /data/world.pmtiles.
# The app draws it under everything, so a zoomed-out map is never blank. Usage: /app/build_world.sh
set -euo pipefail
AREA=world MAXZOOM=6 OUT=/data/world.pmtiles exec "$(dirname "$0")/build_roads.sh"

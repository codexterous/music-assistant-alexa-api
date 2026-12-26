#!/bin/sh
# ==============================================================================
# Add-on service entrypoint.
# The skill image has no Home Assistant base s6-overlay/bashio, so the service
# environment and the gunicorn invocation live here (they previously lived in
# rootfs/etc/services.d/music-assistant-alexa-api/run).
# ==============================================================================
set -e

# Application settings are migrated and persisted by the web app.
export PORT=5000
export APP_SETTINGS_PATH="/data/app-settings.json"
export ASK_CREDENTIALS_DIR="/data/.ask"
export DEVICE_MAPPING_PATH="/data/device_players.json"
export SKILL_DEPLOYMENT_PATH="/data/skill-deployment.json"
export PYTHONFAULTHANDLER=1
export HA_INGRESS_ENABLED=true

# A replacement pilot imports its verified snapshot before opening its listeners.
/app/venv/bin/python /app/src/pilot_migration.py

# Set this option in Home Assistant after installation so the public build
# does not contain a household's fixture URL. Private builds may still supply
# their own default through the Docker build argument.
fixture_base=$(/app/venv/bin/python - <<'PYTHON'
import json
from pathlib import Path

try:
    options = json.loads(Path("/data/options.json").read_text(encoding="utf-8"))
except (OSError, ValueError):
    options = {}

if isinstance(options, dict) and isinstance(options.get("dashboard_music_fixture_base"), str):
    print(options["dashboard_music_fixture_base"].strip())
PYTHON
)
if [ -n "$fixture_base" ]; then
  export DASHBOARD_MUSIC_FIXTURE_BASE="$fixture_base"
fi

# The upstream application stores the current stream in memory, so it must run
# as a single worker to keep push and playback requests consistent.
# Dual-stack listeners: IPv4 plus IPv6 (issue #120). The IPv6 sockets are
# forced IPv6-only in gunicorn.conf.py so they do not collide with the IPv4
# binds on Linux. IPv6 binds are added only when the kernel exposes IPv6
# (issue #120 review): on IPv6-disabled hosts, binding [::] would make gunicorn
# exit before serving IPv4.
if [ -r /proc/net/if_inet6 ] && [ -s /proc/net/if_inet6 ]; then
  exec /app/venv/bin/gunicorn --config /app/gunicorn.conf.py --workers 1 --worker-class gthread --threads 8 --access-logfile - --error-logfile - --capture-output app:app --chdir /app/src --bind "0.0.0.0:${PORT}" --bind "0.0.0.0:8099" --bind "[::]:${PORT}" --bind "[::]:8099"
fi
exec /app/venv/bin/gunicorn --config /app/gunicorn.conf.py --workers 1 --worker-class gthread --threads 8 --access-logfile - --error-logfile - --capture-output app:app --chdir /app/src --bind "0.0.0.0:${PORT}" --bind "0.0.0.0:8099"

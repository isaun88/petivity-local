#!/usr/bin/env bash
# One-time setup for the local Petivity server stack.
#  - creates .env from .env.example (asks for the server IP reachable from the feeder)
#  - generates the local CA + server certificate for purina-catfeeder.niotp.com
#  - creates the Mosquitto password file for petivity-local / Home Assistant
# It does NOT start the stack; run: docker compose up -d --build
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# Host directory bind-mounted into petivity-local as /data (see docker-compose.yml).
HOST_DATA_DIR="${PETIVITY_DATA_DIR:-/srv/docker/data/petivity}"

if ! command -v openssl >/dev/null 2>&1; then
  echo "ERROR: openssl is required (sudo apt-get install -y openssl)" >&2
  exit 1
fi

if [ ! -f .env ]; then
  cp .env.example .env
  DEF_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  [ -n "${DEF_IP:-}" ] || DEF_IP="127.0.0.1"
  IP="${SERVER_IP:-}"
  if [ -z "$IP" ] && [ -t 0 ]; then
    read -r -p "Ubuntu server IP reachable from the feeder on the IoT VLAN [$DEF_IP]: " IP
  fi
  IP="${IP:-$DEF_IP}"
  PASS="$(openssl rand -hex 12)"
  sed -i "s|^PUBLIC_BASE_URL=.*|PUBLIC_BASE_URL=http://${IP}:8099|" .env
  sed -i "s|^MQTT_PASS=.*|MQTT_PASS=${PASS}|" .env
  echo "Created .env: PUBLIC_BASE_URL=http://${IP}:8099, MQTT_USER=petivity, generated MQTT password."
  echo "(Change PUBLIC_BASE_URL later if the server IP changes, then: docker compose up -d)"
else
  echo "Using existing .env"
fi

set -a
# shellcheck disable=SC1091
. ./.env
set +a

# Sanity: make sure the placeholders were replaced.
if [ -z "${MQTT_PASS:-}" ] || [ "$MQTT_PASS" = "change-me-run-setup" ]; then
  echo "ERROR: MQTT_PASS in .env is still a placeholder." >&2
  exit 1
fi
if [ -z "${PUBLIC_BASE_URL:-}" ]; then
  echo "ERROR: PUBLIC_BASE_URL is empty in .env" >&2
  exit 1
fi

# 1) certificates
bash "$ROOT/scripts/gen-certs.sh"

# 2) host data dirs (bind-mounted into the backend as /data)
mkdir -p "$HOST_DATA_DIR/logs" "$HOST_DATA_DIR/uploads"

# 3) Mosquitto password file (uses the official image; pulls if not local)
if command -v docker >/dev/null 2>&1; then
  echo "Creating mosquitto/config/passwd for user '$MQTT_USER' via eclipse-mosquitto:2..."
  # Run as the invoking user so the generated file stays owned/writable by us;
  # override the image entrypoint to call mosquitto_passwd directly.
  docker run --rm --user "$(id -u):$(id -g)" --entrypoint /bin/sh \
    -v "$ROOT/mosquitto/config:/work" eclipse-mosquitto:2 \
    -c 'mosquitto_passwd -b -c "$1" "$2" "$3"' sh /work/passwd "$MQTT_USER" "$MQTT_PASS"
  chmod 644 "$ROOT/mosquitto/config/passwd"
else
  echo "WARNING: docker not found; skipping mosquitto password file creation." >&2
fi

cat <<EOF

Setup complete.

Next steps:
  1) Start the stack:        docker compose up -d --build
  2) Check health:           curl http://${PUBLIC_BASE_URL#http://}/healthz
     (or: curl http://<server-ip>:8099/healthz)
  3) Watch logs:             docker compose logs -f
  4) MQTT user/password:     see .env  (user: ${MQTT_USER})
  5) Feeder certificate:     $ROOT/feeder-push/AmazonRootCA1.pem
     The feeder-side redirect (/etc/hosts + CA replacement) will be applied
     separately over ADB; do not edit the feeder yet.
EOF

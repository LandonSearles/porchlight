#!/usr/bin/env bash
# Porchlight installer for Ubuntu and Debian servers with Docker.
#   Install or update:  sudo bash install.sh
#   Remove:             sudo bash install.sh remove
# Optional: set DATA_PATH to choose where settings are kept.
# Safe to run again: cameras, shortcuts and your password are kept.
set -euo pipefail

APP=$(cd "$(dirname "$0")" && pwd)
DATA=${DATA_PATH:-$(sed -n 's/^DATA_PATH=//p' "$APP/.env" 2>/dev/null || true)}
DATA=${DATA:-/var/lib/porchlight}
PORT=8200

say() { printf '\n%s\n' "$*"; }
die() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run it with sudo:  sudo bash $0"
docker compose version >/dev/null 2>&1 || die "Docker Compose isn't available."

if [ "${1:-}" = remove ]; then
  if [ -f "$APP/compose.yaml" ]; then docker compose --project-directory "$APP" down; fi
  if command -v ufw >/dev/null; then
    ufw status | awk -v p="$PORT/tcp" '$1==p && $2=="ALLOW" {print $3}' | while read -r from; do
      ufw delete allow from "$from" to any port "$PORT" proto tcp >/dev/null
    done
  fi
  say "Porchlight stopped and removed. Your settings are still in $DATA."
  exit 0
fi

if ss -ltnH "sport = :$PORT" | grep -q . && ! docker ps --format '{{.Names}}' | grep -qx porchlight; then
  die "something else is already using port $PORT."
fi

# Work out the home network, so only it can reach the dashboard.
DEV=$(ip -4 route show default | awk '{for (i=1;i<NF;i++) if ($i=="dev") {print $(i+1); exit}}')
LAN=$(ip -4 route show dev "$DEV" scope link | awk '$1 ~ /\// {print $1; exit}')
[ -n "$LAN" ] || die "couldn't work out your home network."

mkdir -p "$DATA"
chown 10001:10001 "$DATA"
chmod 700 "$DATA"
ZONE=$(cat /etc/timezone 2>/dev/null || echo UTC)
printf 'LAN=%s\nPORT=%s\nDATA_PATH=%s\nTZ=%s\n' "$LAN" "$PORT" "$DATA" "$ZONE" > "$APP/.env"

say "Building Porchlight. The first time takes a few minutes."
cd "$APP"
docker compose build

if ! docker compose run --rm -T porchlight python app.py has-password </dev/null >/dev/null 2>&1; then
  while :; do
    say "Choose a password for Porchlight (8 or more characters; nothing shows as you type)."
    read -rsp "Password: " pw </dev/tty; echo
    read -rsp "Again:    " again </dev/tty; echo
    if [ "$pw" != "$again" ]; then say "Those didn't match."; continue; fi
    if printf '%s\n' "$pw" | docker compose run --rm -T porchlight python app.py set-password; then break; fi
  done
  unset pw again
fi

docker compose up -d --force-recreate

if command -v ufw >/dev/null && ufw status | grep -q '^Status: active'; then
  ufw allow from "$LAN" to any port "$PORT" proto tcp >/dev/null
  ufw allow from 100.64.0.0/10 to any port "$PORT" proto tcp >/dev/null
fi

for _ in $(seq 20); do
  if (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; then
    say "Done. Open one of these:"
    echo "  At home:        http://$(ip -4 -o addr show dev "$DEV" | awk '{print $4; exit}' | cut -d/ -f1):$PORT"
    if command -v tailscale >/dev/null; then echo "  Over Tailscale: http://$(tailscale ip -4 | head -1):$PORT"; fi
    exit 0
  fi
  sleep 1
done
docker compose logs --tail 40
die "Porchlight didn't start. The lines above say why."

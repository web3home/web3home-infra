#!/bin/sh
# coturn-ip-check.sh - keep coturn's external address in step with the public one.
# favonia keeps the TURN hostname's DNS record current. This compares that record
# with COTURN_EXTERNAL_IP in the coturn stack's .env and recreates coturn when it
# changed. Exits 1 when the lookup fails, so OnFailure alerts.
# COTURN_DIR comes from a local systemd drop-in (kept out of the repo).
set -eu
: "${COTURN_DIR:?COTURN_DIR is not set}"
env_file="$COTURN_DIR/.env"

host=$(sed -n 's/^TURN_HOST=//p' "$env_file")
old=$(sed -n 's/^COTURN_EXTERNAL_IP=//p' "$env_file")
new=$(dig +short +time=5 +tries=2 "$host" @1.1.1.1 | grep -E '^[0-9]+(\.[0-9]+){3}$' | head -n 1) || true

if [ -z "$new" ]; then
  echo "DNS lookup for the TURN host failed"
  exit 1
fi

if [ "$new" = "$old" ]; then
  echo "external address unchanged"
  exit 0
fi

sed -i "s/^COTURN_EXTERNAL_IP=.*/COTURN_EXTERNAL_IP=$new/" "$env_file"
docker compose -f "$COTURN_DIR/compose.yaml" up -d
echo "external address changed; coturn recreated"

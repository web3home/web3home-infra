#!/bin/bash
# restic backup for bee001 → RPi4
# Native restic (not containerized). Runs as root via systemd timer.
# Repo password: /root/.restic-password-bee001 (0400, root)
# SSH identity:  /root/.ssh/id_ed25519_restic (via /root/.ssh/config)
#
# Pre-backup: logical dumps of every Postgres DB and online-API snapshots of
# every SQLite DB land under /srv/dm/services (root LV, independent of Ceph);
# the live DB files are EXCLUDED from the file-level backup.
# A skipped dump does not abort the run: the file backup completes, then the
# script exits 1 so OnFailure= raises an alert.

set -euo pipefail
umask 077

export RESTIC_REPOSITORY="sftp:dm@192.168.1.21:/mnt/backup/bee001-backups"
export RESTIC_PASSWORD_FILE="/root/.restic-password-bee001"

LOGFILE="/var/log/restic-backup.log"
HOST_TAG="bee001"

# SQLite-backed services: name|live DB|consistent snapshot destination.
# Snapshots land under /srv/dm/services (already a backup path, on the root LV).
# Postgres-backed services: name|container|user|db|dump destination.
POSTGRES_DBS=(
  "mattermost|mattermost-db|mattermost_user|mattermost|/srv/dm/services/mattermost-db/mattermost.sql"
  "serytemura|serytemura-postgres|medusa|medusa|/srv/dm/services/serytemura-db/medusa.sql"
  "nextcloud|nextcloud-pg|nextcloud|nextcloud|/srv/dm/services/nextcloud-db/nextcloud-pg.sql"
  "kb|kb-db|kb|kb|/srv/dm/services/kb-db/kb.sql"
)

SQLITE_DBS=(
  "vaultwarden|/srv/dm/ceph/vaultwarden/data/db.sqlite3|/srv/dm/services/vaultwarden/vaultwarden.sqlite3"
  "nostr-relay|/srv/dm/ceph/nostr-relay/db/nostr.db|/srv/dm/services/nostr-relay/nostr.db"
  "ghost|/srv/dm/services/ghost/content/data/ghost.db|/srv/dm/services/ghost-db/ghost.db"
  "homeassistant|/srv/dm/ceph/homeassistant/config/home-assistant_v2.db|/srv/dm/services/homeassistant-db/home-assistant_v2.db"
  "open-webui|/srv/dm/ceph/llm/webui-data/webui.db|/srv/dm/services/open-webui/webui.db"
)

BACKUP_PATHS=(
  /srv/dm/services
  /srv/dm/ceph/nextcloud
  /srv/dm/ceph/vaultwarden
  /srv/dm/ceph/nostr-relay
  /srv/dm/ceph/mattermost
  /srv/dm/ceph/serytemura
  /srv/dm/ceph/altige
  /srv/dm/ceph/traefik
  /srv/dm/ceph/homeassistant/config
  /srv/dm/ceph/llm/webui-data
  /etc
  /opt/web3home
  /home/dm/code/private-stacks
)

log() {
  echo "$(date '+%Y-%m-%d %H:%M:%S') - $1" | tee -a "$LOGFILE"
}

WARNINGS=0
WARN_LIST=""
warn() {
  log "WARNING: $1"
  WARNINGS=$((WARNINGS + 1))
  WARN_LIST="${WARN_LIST} $1;"
}

touch "$LOGFILE"
chmod 640 "$LOGFILE"

log "=== Starting backup ==="

# Postgres services: a file-level copy of a live PGDATA is not reliably
# restorable — same reasoning as the MariaDB dump. Dump logically; PGDATA excluded.
# NOTE: pg_dump >= 16.10 wraps output in \restrict/\unrestrict (CVE-2025-8714), so
# the completion marker is NO LONGER the last line — grep the file, don't tail it.
dump_postgres() {
  local name="$1" container="$2" user="$3" db="$4" dst="$5"
  if ! docker ps --format '{{.Names}}' | grep -qx "$container"; then
    warn "'$container' not running — NO fresh $name dump this run."
    return 0
  fi
  log "Dumping $name Postgres from '$container'..."
  mkdir -p "$(dirname "$dst")"; chmod 700 "$(dirname "$dst")"
  if docker exec "$container" pg_dump --clean --if-exists --no-owner --no-acl \
       -U "$user" "$db" > "${dst}.tmp" 2>>"$LOGFILE"; then
    if grep -q -- '-- PostgreSQL database dump complete' "${dst}.tmp"; then
      mv -f "${dst}.tmp" "$dst"; chmod 600 "$dst"
      log "$name dump OK ($(du -h "$dst" | cut -f1))."
    else
      log "ERROR: $name dump missing completion marker — refusing truncated dump."
      rm -f "${dst}.tmp"; return 1
    fi
  else
    log "ERROR: pg_dump for $name failed."
    rm -f "${dst}.tmp"; return 1
  fi
}

for entry in "${POSTGRES_DBS[@]}"; do
  IFS='|' read -r _n _c _u _d _f <<< "$entry"
  dump_postgres "$_n" "$_c" "$_u" "$_d" "$_f" || exit 1
done

# SQLite services: same hazard as the live InnoDB dir — a file-level copy of a
# WAL-mode DB can capture the db/-wal/-shm trio mid-checkpoint and be unrestorable.
# Use SQLite's online backup API for a consistent snapshot; live DBs are EXCLUDED.
snapshot_sqlite() {
  local name="$1" src="$2" dst="$3"
  if [ ! -f "$src" ]; then
    warn "no $name DB at $src — skipping snapshot."
    return 0
  fi
  log "Snapshotting $name SQLite (online backup API)..."
  mkdir -p "$(dirname "$dst")"; chmod 700 "$(dirname "$dst")"
  if python3 -c '
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close(); src.close()
' "$src" "${dst}.tmp" 2>>"$LOGFILE"; then
    mv -f "${dst}.tmp" "$dst"; chmod 600 "$dst"
    log "$name snapshot OK ($(du -h "$dst" | cut -f1))."
  else
    log "ERROR: $name SQLite snapshot failed."
    rm -f "${dst}.tmp"; return 1
  fi
}

for entry in "${SQLITE_DBS[@]}"; do
  IFS='|' read -r _n _s _d <<< "$entry"
  snapshot_sqlite "$_n" "$_s" "$_d" || exit 1
done

restic unlock 2>&1 | tee -a "$LOGFILE" || log "Note: unlock returned non-zero (ok if no locks)"

if restic backup "${BACKUP_PATHS[@]}" \
    --host "$HOST_TAG" \
    --exclude='*.log' \
    --exclude='**/logs/**' \
    --exclude='**/tmp/**' \
    --exclude='**/cache/**' \
    --exclude='/srv/dm/ceph/nextcloud/db' \
    --exclude='/srv/dm/ceph/nextcloud/redis' \
    --exclude='/srv/dm/ceph/nextcloud/data/appdata_*/preview' \
    --exclude='/srv/dm/ceph/vaultwarden/data/db.sqlite3*' \
    --exclude='/srv/dm/services/ghost/content/data/ghost.db*' \
    --exclude='/srv/dm/ceph/homeassistant/config/home-assistant_v2.db*' \
    --exclude='/srv/dm/ceph/llm/webui-data/webui.db*' \
    --exclude='/srv/dm/ceph/llm/webui-data/vector_db' \
    --exclude='/srv/dm/ceph/nostr-relay/db/nostr.db*' \
    --exclude='/srv/dm/ceph/mattermost/db' \
    --exclude='/srv/dm/ceph/vaultwarden/data/icon_cache' \
    --exclude='/srv/dm/ceph/llm/models' \
    --verbose 2>&1 | tee -a "$LOGFILE"; then

  log "Backup OK. Pruning per retention policy..."
  restic forget --prune \
      --keep-daily 7 \
      --keep-weekly 4 \
      --keep-monthly 12 \
      --keep-yearly 2 \
      2>&1 | tee -a "$LOGFILE"

  if [ "$(date +%u)" -eq 7 ]; then
    log "Sunday: running integrity check (5% data subset)..."
    restic check --read-data-subset=5% 2>&1 | tee -a "$LOGFILE"
  fi

  if [ "$WARNINGS" -gt 0 ]; then
    log "=== Backup completed with ${WARNINGS} warning(s):${WARN_LIST} ==="
    exit 1
  fi
  log "=== Backup completed successfully ==="
else
  log "ERROR: Backup failed!"
  restic unlock 2>&1 | tee -a "$LOGFILE" || true
  exit 1
fi

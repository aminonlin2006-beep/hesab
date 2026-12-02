#!/usr/bin/env bash
set -euo pipefail

BACKUP_DIR="/var/backups/hesabb"
KEY_FILE="/etc/hesabb/backup.key"
ENV_FILE="/srv/hesabb/.env"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUTPUT="${BACKUP_DIR}/hesabb-${STAMP}.sql.gz.enc"

[[ -r "$KEY_FILE" ]] || { echo "missing readable backup key: $KEY_FILE" >&2; exit 1; }
[[ -r "$ENV_FILE" ]] || { echo "missing database environment file: $ENV_FILE" >&2; exit 1; }
install -d -m 700 "$BACKUP_DIR"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
export PGPASSWORD="${DB_PASSWORD:?DB_PASSWORD is required}"

umask 077
pg_dump --host="${DB_HOST:-127.0.0.1}" --port="${DB_PORT:-5432}" \
  --username="${DB_USER:?DB_USER is required}" --dbname="${DB_NAME:-hesabb_dev}" \
  --no-owner --no-acl --format=plain \
  | gzip -9 \
  | openssl enc -aes-256-cbc -salt -pbkdf2 -iter 200000 -pass "file:${KEY_FILE}" -out "$OUTPUT"
chmod 600 "$OUTPUT"
find "$BACKUP_DIR" -type f -name 'hesabb-*.sql.gz.enc' -mtime +7 -delete

if command -v rclone >/dev/null 2>&1 && [[ -n "${HESABB_RCLONE_REMOTE:-}" ]]; then
  rclone copy "$OUTPUT" "$HESABB_RCLONE_REMOTE"
fi
printf 'Encrypted backup created: %s\n' "$OUTPUT"

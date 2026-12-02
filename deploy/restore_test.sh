#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="/srv/hesabb/.env"
KEY_FILE="/etc/hesabb/backup.key"
BACKUP_SCRIPT="/srv/hesabb/deploy/backup.sh"
STARTED="$(date +%s)"
TEMP_DB="hesabb_restore_drill"
TMP_DIR="$(mktemp -d /tmp/hesabb-restore.XXXXXX)"
BACKUP_FILE=""

cleanup() {
  set +e
  sudo -u "$SUPER_USER" dropdb --if-exists "$TEMP_DB" 2>/dev/null || true
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

[[ -r "$ENV_FILE" && -r "$KEY_FILE" ]] || { echo "restore drill requires env and backup key" >&2; exit 1; }
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
export PGPASSWORD="${DB_PASSWORD:?DB_PASSWORD is required}"
SOURCE_DB="${DB_NAME:-hesabb_dev}"
SUPER_USER="${HESABB_DB_SUPERUSER:-postgres}"
DB_ARGS=(--host="${DB_HOST:-127.0.0.1}" --port="${DB_PORT:-5432}" --username="$DB_USER")

count_tables_and_rows() {
  local db="$1" tables table rows=0 count
  tables="$(psql "${DB_ARGS[@]}" --dbname="$db" -Atc "SELECT quote_ident(schemaname)||'.'||quote_ident(tablename) FROM pg_tables WHERE schemaname='public' ORDER BY schemaname, tablename")"
  while IFS= read -r table; do
    [[ -n "$table" ]] || continue
    count="$(psql "${DB_ARGS[@]}" --dbname="$db" -Atc "SELECT count(*) FROM $table")"
    rows=$((rows + count))
  done <<< "$tables"
  printf '%s %s\n' "$(printf '%s\n' "$tables" | sed '/^$/d' | wc -l | tr -d ' ')" "$rows"
}

BEFORE="$(count_tables_and_rows "$SOURCE_DB")"
BACKUP_OUTPUT="$("$BACKUP_SCRIPT")"
BACKUP_FILE="$(printf '%s\n' "$BACKUP_OUTPUT" | sed -n 's/^Encrypted backup created: //p' | tail -n 1)"
[[ -n "$BACKUP_FILE" && -r "$BACKUP_FILE" ]] || { echo "backup script did not return readable artifact" >&2; exit 1; }
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass "file:${KEY_FILE}" -in "$BACKUP_FILE" | gzip -dc > "${TMP_DIR}/restore.sql"
sudo -u "$SUPER_USER" createdb "$TEMP_DB"
sudo -u "$SUPER_USER" psql --dbname="$TEMP_DB" -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION IF NOT EXISTS btree_gist' >/dev/null
psql "${DB_ARGS[@]}" --dbname="$TEMP_DB" -v ON_ERROR_STOP=1 -f "${TMP_DIR}/restore.sql" >/dev/null
AFTER="$(count_tables_and_rows "$TEMP_DB")"
[[ "$BEFORE" = "$AFTER" ]] || { echo "RESTORE MISMATCH source_tables_rows=[$BEFORE] restored=[$AFTER]"; exit 1; }
ELAPSED="$(($(date +%s) - STARTED))"
printf 'RESTORE DRILL PASS\nsource_db=%s restore_db=%s\nschema_tables=%s/%s exact_rows=%s/%s\nelapsed_seconds=%s\n' "$SOURCE_DB" "$TEMP_DB" "${BEFORE%% *}" "${AFTER%% *}" "${BEFORE#* }" "${AFTER#* }" "$ELAPSED"

#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/srv/hesabb"
VENV_DIR="${PROJECT_DIR}/.venv"
ENV_FILE="${PROJECT_DIR}/.env"
PG_CONF_DIR="/etc/postgresql/16/main/conf.d"
PG_MAIN_CONF="/etc/postgresql/16/main/postgresql.conf"

# 1 & 2. Project directories, git, and .gitignore
mkdir -p "${PROJECT_DIR}/deploy" "${PROJECT_DIR}/docs"

if [ ! -d "${PROJECT_DIR}/.git" ]; then
    git -C "${PROJECT_DIR}" init -b main
fi

cat > "${PROJECT_DIR}/.gitignore" <<'GITIGNORE'
.env
.venv/
__pycache__/
*.pyc
*.sqlite3
staticfiles/
media/
GITIGNORE

# 3. 2GB swapfile + vm.swappiness=10
if ! swapon --show=NAME --noheadings | grep -qx '/swapfile'; then
    if [ ! -f /swapfile ]; then
        fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
        chmod 600 /swapfile
        mkswap /swapfile
    else
        chmod 600 /swapfile
        if ! blkid /swapfile | grep -q 'TYPE="swap"'; then
            mkswap /swapfile
        fi
    fi
    swapon /swapfile
fi

if ! grep -qE '^/swapfile[[:space:]]' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

cat > /etc/sysctl.d/99-hesabb.conf <<'SYSCTL'
vm.swappiness=10
SYSCTL
sysctl -p /etc/sysctl.d/99-hesabb.conf >/dev/null

# 4. Limit systemd-journald to 200M
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/99-hesabb.conf <<'JOURNALD'
[Journal]
SystemMaxUse=200M
JOURNALD
systemctl restart systemd-journald
journalctl --vacuum-size=200M >/dev/null 2>&1 || true

# 5. Install native packages (no Docker, no Node.js)
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
    python3.12 \
    python3.12-venv \
    postgresql-16 \
    postgresql-contrib \
    nginx \
    git \
    curl

# 6. Configure PostgreSQL 16 for 1GB RAM
mkdir -p "${PG_CONF_DIR}"
if ! grep -qE "^[[:space:]]*include_dir[[:space:]]*=[[:space:]]*'conf\.d'" "${PG_MAIN_CONF}"; then
    echo "include_dir = 'conf.d'" >> "${PG_MAIN_CONF}"
fi

cat > "${PG_CONF_DIR}/99-hesabb.conf" <<'PGCONF'
shared_buffers = 128MB
work_mem = 4MB
maintenance_work_mem = 32MB
max_connections = 20
PGCONF

systemctl enable --now postgresql
systemctl restart postgresql
systemctl is-active --quiet postgresql

# 7. Enable btree_gist on template1
(
    cd /tmp
    sudo -u postgres psql -d template1 -v ON_ERROR_STOP=1 -c "CREATE EXTENSION IF NOT EXISTS btree_gist;"
)

# 8. Create role hesabb (CREATEDB) and database hesabb_dev, store credentials in .env
if [ -f "${ENV_FILE}" ] && grep -qE '^DB_PASSWORD=' "${ENV_FILE}"; then
    DB_PASSWORD="$(grep -E '^DB_PASSWORD=' "${ENV_FILE}" | head -n1 | cut -d= -f2-)"
else
    DB_PASSWORD="$(python3.12 -c 'import secrets, string; a = string.ascii_letters + string.digits; print("".join(secrets.choice(a) for _ in range(32)))')"
fi

umask 077
cat > "${ENV_FILE}" <<ENVEOF
DB_NAME=hesabb_dev
DB_USER=hesabb
DB_PASSWORD=${DB_PASSWORD}
DB_HOST=127.0.0.1
DB_PORT=5432
DATABASE_URL=postgresql://hesabb:${DB_PASSWORD}@127.0.0.1:5432/hesabb_dev
ENVEOF
chmod 600 "${ENV_FILE}"

(
    cd /tmp
    sudo -u postgres psql -d postgres -v ON_ERROR_STOP=1 >/dev/null <<SQLEOF
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hesabb') THEN
        EXECUTE format('CREATE ROLE hesabb WITH LOGIN PASSWORD %L CREATEDB', '${DB_PASSWORD}');
    ELSE
        EXECUTE format('ALTER ROLE hesabb WITH LOGIN PASSWORD %L CREATEDB', '${DB_PASSWORD}');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hesabb_migrator') THEN
        EXECUTE format('CREATE ROLE hesabb_migrator WITH LOGIN PASSWORD %L SUPERUSER', '${DB_PASSWORD}');
    END IF;
END
\$\$;
SQLEOF

    if ! sudo -u postgres psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = 'hesabb_dev'" | grep -qx '1'; then
        sudo -u postgres psql -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE hesabb_dev OWNER hesabb TEMPLATE template1;"
    fi
    sudo -u postgres psql -d hesabb_dev -v ON_ERROR_STOP=1 -c "CREATE EXTENSION IF NOT EXISTS btree_gist;"
)

# 9. Create Python 3.12 virtual environment
if [ ! -x "${VENV_DIR}/bin/python" ]; then
    python3.12 -m venv "${VENV_DIR}"
fi

echo "Stage 0 VPS setup completed successfully."

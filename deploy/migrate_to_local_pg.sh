#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Autoride Booking System - Supabase -> Local Hostinger VPS Migration Script
# - PostgreSQL 16 (bound strictly to 127.0.0.1:5432, blocked on UFW)
# - Local Disk Storage (/opt/autoride/storage, Nginx autoindex off)
# - pgweb Database Web Viewer (bound strictly to 127.0.0.1:8081, SSH tunnel only)
# ==============================================================================

APP_DIR="/opt/autoride"
STORAGE_DIR="${APP_DIR}/storage"
SQL_DUMP="${1:-/root/autoride_public_clean.sql.gz}"
STORAGE_ZIP="${2:-/root/fydfsgjrlowrrtlmefwq.storage.zip}"
DB_NAME="autoride_db"
DB_USER="autoride"

echo "=== [1/8] Checking backup files ==="
if [ ! -f "${SQL_DUMP}" ]; then
    echo "ERROR: SQL dump not found at ${SQL_DUMP}"
    exit 1
fi
if [ ! -f "${STORAGE_ZIP}" ]; then
    echo "ERROR: Storage zip not found at ${STORAGE_ZIP}"
    exit 1
fi
echo "Found SQL dump:    ${SQL_DUMP}"
echo "Found Storage zip: ${STORAGE_ZIP}"

echo "=== [2/8] Installing PostgreSQL & utilities ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y postgresql postgresql-contrib unzip openssl curl

# Lock PostgreSQL strictly to localhost (127.0.0.1) and block external firewall ports
for pgconf in /etc/postgresql/*/main/postgresql.conf; do
    if [ -f "$pgconf" ]; then
        sed -i "s/^#*listen_addresses\s*=.*/listen_addresses = 'localhost'/" "$pgconf"
    fi
done
ufw deny 5432 >/dev/null 2>&1 || true
ufw deny 8081 >/dev/null 2>&1 || true
systemctl enable postgresql
systemctl restart postgresql

echo "=== [3/8] Creating PostgreSQL role & importing clean database ==="
DB_PASS="$(openssl rand -hex 18)"

sudo -u postgres psql -v ON_ERROR_STOP=1 <<EOSQL
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '${DB_USER}') THEN
        CREATE ROLE ${DB_USER} WITH LOGIN PASSWORD '${DB_PASS}';
    ELSE
        ALTER ROLE ${DB_USER} WITH LOGIN PASSWORD '${DB_PASS}';
    END IF;
END
\$\$;
EOSQL

# Terminate any existing connections to autoride_db if re-running
sudo -u postgres psql -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${DB_NAME}' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
sudo -u postgres psql -c "DROP DATABASE IF EXISTS ${DB_NAME};"
sudo -u postgres psql -c "CREATE DATABASE ${DB_NAME} OWNER ${DB_USER} ENCODING 'UTF8';"

# Import clean public schema & data
zcat "${SQL_DUMP}" | sudo -u postgres psql -v ON_ERROR_STOP=1 -d "${DB_NAME}" >/dev/null

# Ensure autoride owns and has full privileges on all tables, sequences, and functions
sudo -u postgres psql -v ON_ERROR_STOP=1 -d "${DB_NAME}" <<EOSQL
GRANT ALL PRIVILEGES ON SCHEMA public TO ${DB_USER};
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO ${DB_USER};
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO ${DB_USER};
GRANT ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public TO ${DB_USER};
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO ${DB_USER};
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO ${DB_USER};
EOSQL

echo "=== Verifying imported row counts ==="
sudo -u postgres psql -d "${DB_NAME}" -c "
SELECT 'vehicles' AS table_name, COUNT(*) AS rows FROM vehicles
UNION ALL SELECT 'bookings', COUNT(*) FROM bookings
UNION ALL SELECT 'users', COUNT(*) FROM users
UNION ALL SELECT 'payments', COUNT(*) FROM payments
UNION ALL SELECT 'vehicle_images', COUNT(*) FROM vehicle_images;
"

echo "=== [4/8] Extracting Storage objects to ${STORAGE_DIR} ==="
TMP_UNZIP="/tmp/autoride_storage_extract_$$"
rm -rf "${TMP_UNZIP}"
mkdir -p "${TMP_UNZIP}" "${STORAGE_DIR}"
unzip -q -o "${STORAGE_ZIP}" -d "${TMP_UNZIP}"

# Move bucket folders (uploads/, refund-proofs/, etc.) out of project-ref subfolder
if [ -d "${TMP_UNZIP}/fydfsgjrlowrrtlmefwq" ]; then
    cp -a "${TMP_UNZIP}/fydfsgjrlowrrtlmefwq/." "${STORAGE_DIR}/"
else
    cp -a "${TMP_UNZIP}/." "${STORAGE_DIR}/"
fi
rm -rf "${TMP_UNZIP}"

chown -R www-data:www-data "${STORAGE_DIR}"
chmod -R u=rwX,g=rX,o= "${STORAGE_DIR}"
echo "Extracted storage files count: $(find "${STORAGE_DIR}" -type f | wc -l)"

echo "=== [5/8] Updating Nginx to serve /storage/v1/object/public/ safely (preserving SSL) ==="
NGINX_API_CONF="/etc/nginx/sites-available/autoride-api"
if [ -f "${NGINX_API_CONF}" ] && ! grep -q "/storage/v1/object/public/" "${NGINX_API_CONF}"; then
    cp "${NGINX_API_CONF}" "${NGINX_API_CONF}.bak.$(date +%s)"
    python3 - "${NGINX_API_CONF}" "${STORAGE_DIR}" <<'EOPY'
import sys
conf_path, storage_dir = sys.argv[1], sys.argv[2]
with open(conf_path, 'r') as f:
    txt = f.read()
snippet = f"""    location /storage/v1/object/public/ {{
        alias {storage_dir}/;
        autoindex off;
        expires 7d;
        add_header Cache-Control "public, no-transform";
        add_header Access-Control-Allow-Origin "*";
    }}

    location / {{"""
txt_new = txt.replace("    location / {", snippet, 1)
with open(conf_path, 'w') as f:
    f.write(txt_new)
EOPY
fi
nginx -t
systemctl reload nginx

echo "=== [6/8] Updating ${APP_DIR}/.env & pulling latest code ==="
if [ -d "${APP_DIR}/.git" ]; then
    git -C "${APP_DIR}" fetch origin
    git -C "${APP_DIR}" reset --hard origin/main
fi

ENV_FILE="${APP_DIR}/.env"
touch "${ENV_FILE}"
cp "${ENV_FILE}" "${ENV_FILE}.bak.$(date +%s)"

NEW_DB_URL="postgresql://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}"
python3 - "${ENV_FILE}" "${NEW_DB_URL}" "${STORAGE_DIR}" <<'EOPY'
import sys
env_path, db_url, storage_dir = sys.argv[1], sys.argv[2], sys.argv[3]
with open(env_path, 'r') as f:
    lines = f.readlines()

updates = {
    'SUPABASE_DB_URL': db_url,
    'USE_LOCAL_STORAGE': 'true',
    'LOCAL_STORAGE_DIR': storage_dir,
    'PUBLIC_API_URL': 'https://api.arcph.net',
}
seen = set()
out = []
for line in lines:
    k = line.split('=', 1)[0].strip() if '=' in line and not line.lstrip().startswith('#') else ''
    if k in updates:
        out.append(f"{k}={updates[k]}\n")
        seen.add(k)
    else:
        out.append(line)
for k, v in updates.items():
    if k not in seen:
        out.append(f"{k}={v}\n")

with open(env_path, 'w') as f:
    f.writelines(out)
EOPY

chmod 640 "${ENV_FILE}"
chown root:www-data "${ENV_FILE}"
chown -R www-data:www-data "${APP_DIR}"

echo "=== [7/8] Installing localhost-only pgweb Database Web Viewer (127.0.0.1:8081) ==="
if [ ! -f /usr/local/bin/pgweb ]; then
    PGWEB_VER="0.16.2"
    curl -fsSL "https://github.com/sosedoff/pgweb/releases/download/v${PGWEB_VER}/pgweb_linux_amd64.zip" -o /tmp/pgweb.zip
    unzip -q -o /tmp/pgweb.zip -d /tmp/pgweb_bin
    mv /tmp/pgweb_bin/pgweb_linux_amd64 /usr/local/bin/pgweb
    chmod 755 /usr/local/bin/pgweb
    rm -rf /tmp/pgweb.zip /tmp/pgweb_bin
fi

cat > /etc/systemd/system/autoride-pgweb.service <<EOF
[Unit]
Description=Autoride Localhost-Only PostgreSQL Web Viewer (SSH Tunnel Only)
After=network.target postgresql.service

[Service]
User=www-data
Group=www-data
Environment="DATABASE_URL=${NEW_DB_URL}?sslmode=disable"
ExecStart=/usr/local/bin/pgweb --bind=127.0.0.1 --listen=8081 --sessions=false
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Background cron tick every 10 minutes for booking reminders & expiry
cat > /etc/cron.d/autoride-cron <<EOF
*/10 * * * * root curl -fsS http://127.0.0.1:8000/api/cron/tick >/dev/null 2>&1
EOF
chmod 644 /etc/cron.d/autoride-cron

echo "=== [8/8] Restarting services & running health check ==="
systemctl daemon-reload
systemctl enable autoride-pgweb
systemctl restart autoride-pgweb
systemctl stop autoride-api || true
pkill -9 -f "gunicorn" || true
systemctl start autoride-api
sleep 3

systemctl status autoride-api --no-pager | head -n 12
systemctl status autoride-pgweb --no-pager | head -n 10

echo ""
echo "Checking API /api/vehicles response..."
HTTP_CODE=$(curl -s -o /tmp/veh_check.json -w "%{http_code}" http://127.0.0.1:8000/api/vehicles)
echo "Local API HTTP status: ${HTTP_CODE} (bytes: $(wc -c < /tmp/veh_check.json))"
rm -f /tmp/veh_check.json

echo ""
echo "=================================================================="
echo " MIGRATION COMPLETE!"
echo " - PostgreSQL: 127.0.0.1:5432 (${DB_NAME}) [Firewall Blocked Externally]"
echo " - Storage:    ${STORAGE_DIR} [Served at https://api.arcph.net/storage/v1/object/public/]"
echo " - Web Viewer: 127.0.0.1:8081 [SSH Tunnel Only: ssh -L 8081:127.0.0.1:8081 root@YOUR_VPS_IP]"
echo "=================================================================="

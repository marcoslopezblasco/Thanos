#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/arbitroly}"
APP_USER="${APP_USER:-arbitroly}"
APP_GROUP="${APP_GROUP:-arbitroly}"
SAFE_MODE_ON_PROVISION="${SAFE_MODE_ON_PROVISION:-1}"
CURL_AUTH_ARGS=()
FRONTEND_HEALTH_URL="http://127.0.0.1/"
FRONTEND_HEALTH_ARGS=()

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

if [ ! -f "$APP_DIR/backend/main.py" ]; then
  echo "Expected Arbitroly source at $APP_DIR" >&2
  exit 1
fi

if systemctl is-active --quiet arbitroly-backend || systemctl is-enabled --quiet arbitroly-backend; then
  systemctl stop arbitroly-backend || true
fi

dotenv_value() {
  local key="$1"
  python3 - "$APP_DIR/.env" "$key" <<'PY'
import sys

path, wanted = sys.argv[1], sys.argv[2]
try:
    with open(path, encoding="utf-8") as env_file:
        for raw_line in env_file:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            if name.strip() != wanted:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            print(value)
            break
except FileNotFoundError:
    pass
PY
}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates \
  curl \
  nginx \
  nodejs \
  npm \
  openssl \
  python3 \
  python3-pip \
  python3-venv

# Fail closed before credentials are exercised or the backend is started. This
# checks Polymarket's official geographic decision for the VM's public egress IP.
python3 "$APP_DIR/deploy/google-cloud/check_polymarket_region.py"

if ! getent group "$APP_GROUP" >/dev/null 2>&1; then
  groupadd --system "$APP_GROUP"
fi

if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --gid "$APP_GROUP" --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi

mkdir -p "$APP_DIR/data" "$APP_DIR/backups" /etc/arbitroly

if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/deploy/google-cloud/arbitroly.env.example" "$APP_DIR/.env"
  echo "Created $APP_DIR/.env from the cloud example. Edit it before enabling live mode."
fi

chown -R "$APP_USER:$APP_GROUP" "$APP_DIR"
chown root:"$APP_GROUP" "$APP_DIR/.env"
chmod 0640 "$APP_DIR/.env"
if [ -d "$APP_DIR/secrets" ]; then
  chown -R root:"$APP_GROUP" "$APP_DIR/secrets"
  find "$APP_DIR/secrets" -type d -exec chmod 0750 {} \;
  find "$APP_DIR/secrets" -type f -exec chmod 0640 {} \;
fi

configure_basic_auth() {
  local auth_user
  local auth_password
  local auth_file="/etc/nginx/arbitroly.htpasswd"
  local auth_snippet="/etc/nginx/snippets/arbitroly-auth.conf"

  mkdir -p /etc/nginx/snippets
  auth_user="$(dotenv_value ARBITROLY_BASIC_AUTH_USER)"
  auth_password="$(dotenv_value ARBITROLY_BASIC_AUTH_PASSWORD)"

  if [ -n "$auth_password" ]; then
    if [ -z "$auth_user" ]; then
      auth_user="arbitroly"
    fi
    printf '%s:%s\n' "$auth_user" "$(printf '%s' "$auth_password" | openssl passwd -apr1 -stdin)" > "$auth_file"
    chown root:www-data "$auth_file"
    chmod 0640 "$auth_file"
    cat > "$auth_snippet" <<EOF
auth_basic "Arbitroly";
auth_basic_user_file $auth_file;
EOF
    CURL_AUTH_ARGS=(-u "$auth_user:$auth_password")
    echo "Dashboard basic auth enabled for user '$auth_user'."
  else
    printf 'auth_basic off;\n' > "$auth_snippet"
    rm -f "$auth_file"
    CURL_AUTH_ARGS=()
    echo "Dashboard basic auth is not configured; do not expose HTTP publicly."
  fi

  chown root:root "$auth_snippet"
  chmod 0644 "$auth_snippet"
}

configure_basic_auth

if [ ! -f /swapfile ]; then
  if command -v fallocate >/dev/null 2>&1; then
    fallocate -l 1G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1024
  else
    dd if=/dev/zero of=/swapfile bs=1M count=1024
  fi
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo "/swapfile none swap sw 0 0" >> /etc/fstab
elif ! swapon --show=NAME | grep -qx /swapfile; then
  swapon /swapfile
fi

runuser -u "$APP_USER" -- python3 -m venv "$APP_DIR/backend/.venv"
runuser -u "$APP_USER" -- "$APP_DIR/backend/.venv/bin/python" -m pip install --upgrade pip wheel
runuser -u "$APP_USER" -- "$APP_DIR/backend/.venv/bin/pip" install -r "$APP_DIR/backend/requirements.txt"

runuser -u "$APP_USER" -- bash -lc "cd '$APP_DIR/frontend' && npm ci --no-audit --no-fund"
runuser -u "$APP_USER" -- bash -lc "cd '$APP_DIR/frontend' && NODE_OPTIONS=--max-old-space-size=384 npm run build"

if [ "$SAFE_MODE_ON_PROVISION" = "1" ]; then
  runuser -u "$APP_USER" -- "$APP_DIR/backend/.venv/bin/python" "$APP_DIR/deploy/google-cloud/set_bot_off.py"
fi

install -m 0644 "$APP_DIR/deploy/google-cloud/arbitroly-backend.service" /etc/systemd/system/arbitroly-backend.service
install -m 0644 "$APP_DIR/deploy/google-cloud/nginx-arbitroly.conf" /etc/nginx/sites-available/arbitroly
ln -sf /etc/nginx/sites-available/arbitroly /etc/nginx/sites-enabled/arbitroly
rm -f /etc/nginx/sites-enabled/default

nginx -t
systemctl daemon-reload
systemctl enable arbitroly-backend
systemctl restart arbitroly-backend
systemctl enable nginx
systemctl restart nginx

public_host="$(dotenv_value ARBITROLY_PUBLIC_HOST)"
if [ -n "$public_host" ]; then
  bash "$APP_DIR/deploy/google-cloud/setup_https.sh" "$public_host"
  FRONTEND_HEALTH_URL="https://$public_host/"
  FRONTEND_HEALTH_ARGS=(--resolve "$public_host:443:127.0.0.1")
fi

wait_for_url() {
  local url="$1"
  local attempts="${2:-30}"
  local delay_seconds="${3:-2}"
  shift 3 || true
  local extra_args=("$@")
  local attempt
  for attempt in $(seq 1 "$attempts"); do
    if curl "${CURL_AUTH_ARGS[@]}" "${extra_args[@]}" -fsS "$url" >/dev/null; then
      return 0
    fi
    sleep "$delay_seconds"
  done
  curl "${CURL_AUTH_ARGS[@]}" "${extra_args[@]}" -fsS "$url" >/dev/null
}

wait_for_url http://127.0.0.1:8001/api/trades/status 45 2
wait_for_url "$FRONTEND_HEALTH_URL" 15 2 "${FRONTEND_HEALTH_ARGS[@]}"

echo "Arbitroly provisioned at $APP_DIR."
echo "Backend: systemctl status arbitroly-backend"
echo "Local dashboard on VM: http://127.0.0.1/"

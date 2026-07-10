#!/usr/bin/env bash
set -euo pipefail

PUBLIC_HOST="${1:-}"

if [ -z "$PUBLIC_HOST" ]; then
  echo "Usage: setup_https.sh PUBLIC_HOST" >&2
  exit 2
fi

if [ "$(id -u)" -ne 0 ]; then
  exec sudo bash "$0" "$PUBLIC_HOST"
fi

NGINX_SITE="/etc/nginx/sites-available/arbitroly"

if [ ! -f "$NGINX_SITE" ]; then
  echo "Expected nginx site at $NGINX_SITE" >&2
  exit 1
fi

python3 - "$PUBLIC_HOST" "$NGINX_SITE" <<'PY'
import sys
from pathlib import Path

host = sys.argv[1]
path = Path(sys.argv[2])
text = path.read_text()
if f"server_name {host} _;" not in text:
    text = text.replace("server_name _;", f"server_name {host} _;")
path.write_text(text)
PY

nginx -t
systemctl reload nginx

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends certbot python3-certbot-nginx

certbot --nginx \
  -d "$PUBLIC_HOST" \
  --non-interactive \
  --agree-tos \
  --register-unsafely-without-email \
  --redirect \
  --keep-until-expiring

nginx -t
systemctl reload nginx

echo "HTTPS enabled for https://$PUBLIC_HOST"

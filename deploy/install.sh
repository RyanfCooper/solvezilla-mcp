#!/usr/bin/env bash
# One-command installer for mcp.solvezilla.com on Ubuntu 22.04/24.04.
# Automatically uses Docker Compose if available, otherwise falls back to
# a hardened systemd service + isolated Python venv. Zero access to host
# license keys or other apps on the droplet.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/solvezilla-mcp}"
SOLVEZILLA_VERSION="${SOLVEZILLA_VERSION:-1.0.23}"
DOMAIN="${DOMAIN:-mcp.solvezilla.com}"

echo "==> Installing SolveZilla Free MCP Server (${SOLVEZILLA_VERSION}) for ${DOMAIN}"

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  echo "==> Docker Compose detected — building & starting hard-capped container"
  cd "${APP_DIR}"
  docker compose up -d --build
else
  echo "==> Docker not detected — installing hardened systemd + Python venv"
  id -u solvezilla-mcp >/dev/null 2>&1 || sudo useradd --system --home /nonexistent --shell /usr/sbin/nologin solvezilla-mcp
  PY="$(command -v python3.12 || command -v python3.13 || command -v python3.11 || command -v python3)"
  sudo "${PY}" -m venv "${APP_DIR}/.venv"
  sudo "${APP_DIR}/.venv/bin/pip" install --upgrade pip
  sudo "${APP_DIR}/.venv/bin/pip" install --only-binary=:all: \
    "solvezilla==${SOLVEZILLA_VERSION}" \
    "solvezilla-checker==${SOLVEZILLA_VERSION}"
  sudo chown -R root:solvezilla-mcp "${APP_DIR}"
  sudo chmod -R a+rX "${APP_DIR}"
  sudo install -m 0644 "${APP_DIR}/deploy/solvezilla-mcp.service" /etc/systemd/system/solvezilla-mcp.service
  sudo systemctl daemon-reload
  sudo systemctl enable --now solvezilla-mcp
fi

echo "==> Verifying local healthz on 127.0.0.1:8724"
for _ in $(seq 1 15); do
  if curl -fsS http://127.0.0.1:8724/healthz >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS http://127.0.0.1:8724/healthz && echo ""

if command -v apache2ctl >/dev/null 2>&1; then
  echo "==> Configuring Apache reverse proxy for ${DOMAIN}"
  sudo a2enmod proxy proxy_http headers ssl >/dev/null
  sudo install -m 0644 "${APP_DIR}/deploy/mcp.solvezilla.com.conf" "/etc/apache2/sites-available/${DOMAIN}.conf"
  sudo a2ensite "${DOMAIN}.conf" >/dev/null
  sudo apache2ctl configtest
  sudo systemctl reload apache2
  echo "==> Apache configured. Run the following once DNS A-record points to this server:"
  echo "    sudo certbot --apache -d ${DOMAIN}"
else
  echo "==> Apache2 not found — reverse-proxy https://${DOMAIN} -> http://127.0.0.1:8724 in your web server."
fi

echo "==> Done! Endpoints:"
echo "    MCP Streamable HTTP: https://${DOMAIN}/mcp"
echo "    OpenAPI 3.1 Schema:  https://${DOMAIN}/openapi.json"
echo "    Health Check:        https://${DOMAIN}/healthz"

#!/usr/bin/env bash
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "[ERRO] Execute este script como root:"
  echo "  sudo bash $0"
  exit 1
fi

REPO_URL="${REPO_URL:-https://github.com/leufrasiojunior/sensor-energia.git}"
REPO_BRANCH="${REPO_BRANCH:-main}"
INSTALL_REPO_DIR="${INSTALL_REPO_DIR:-/opt/sensor-energia}"
APP_USER="${APP_USER:-monitor-energia}"

echo "[1/3] Atualizando repositório em ${INSTALL_REPO_DIR}..."
if [ -d "${INSTALL_REPO_DIR}/.git" ]; then
  git -c safe.directory="${INSTALL_REPO_DIR}" -C "${INSTALL_REPO_DIR}" pull --ff-only origin "${REPO_BRANCH}"
else
  rm -rf "${INSTALL_REPO_DIR}"
  git clone --depth 1 --branch "${REPO_BRANCH}" "${REPO_URL}" "${INSTALL_REPO_DIR}"
fi
if id "${APP_USER}" &> /dev/null; then
  chown -R "${APP_USER}:${APP_USER}" "${INSTALL_REPO_DIR}"
fi

echo "[2/3] Atualizando arquivos da interface em /opt/monitor-energia-ui..."
mkdir -p /opt/monitor-energia-ui/templates
install -m 755 "${INSTALL_REPO_DIR}/ui/app.py" /opt/monitor-energia-ui/app.py
install -m 644 "${INSTALL_REPO_DIR}/ui/templates/index.html" /opt/monitor-energia-ui/templates/index.html
install -m 755 "${INSTALL_REPO_DIR}/scripts/update-ui.sh" /usr/local/bin/update-ui.sh
if id "${APP_USER}" &> /dev/null; then
  chown -R "${APP_USER}:${APP_USER}" /opt/monitor-energia-ui
fi

if [ -f "${INSTALL_REPO_DIR}/versions.json" ]; then
  mkdir -p /etc/monitor-energia
  python3 -c '
import json, sys
src_p, dst_p = sys.argv[1], sys.argv[2]
with open(src_p, "r", encoding="utf-8") as f:
    src = json.load(f)
try:
    with open(dst_p, "r", encoding="utf-8") as f:
        dst = json.load(f)
except Exception:
    dst = dict(src)
if "ui" in src:
    dst["ui"] = str(src["ui"])
with open(dst_p, "w", encoding="utf-8") as f:
    json.dump(dst, f, indent=2)
' "${INSTALL_REPO_DIR}/versions.json" "/etc/monitor-energia/installed_versions.json"
  if id "${APP_USER}" &> /dev/null; then
    chown "${APP_USER}:${APP_USER}" /etc/monitor-energia/installed_versions.json
  fi
fi

echo "[3/3] Reiniciando monitor-energia-ui.service..."
systemctl restart monitor-energia-ui.service
systemctl is-active monitor-energia-ui.service

echo "Interface atualizada com sucesso!"

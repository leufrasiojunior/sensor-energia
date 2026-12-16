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

echo "[1/3] Atualizando repositório em ${INSTALL_REPO_DIR}..."
if [ -d "${INSTALL_REPO_DIR}/.git" ]; then
  git -C "${INSTALL_REPO_DIR}" pull --ff-only origin "${REPO_BRANCH}"
else
  rm -rf "${INSTALL_REPO_DIR}"
  git clone --depth 1 --branch "${REPO_BRANCH}" "${REPO_URL}" "${INSTALL_REPO_DIR}"
fi

echo "[2/3] Atualizando arquivos da interface em /opt/monitor-energia-ui..."
mkdir -p /opt/monitor-energia-ui/templates
install -m 755 "${INSTALL_REPO_DIR}/ui/app.py" /opt/monitor-energia-ui/app.py
install -m 644 "${INSTALL_REPO_DIR}/ui/templates/index.html" /opt/monitor-energia-ui/templates/index.html
install -m 755 "${INSTALL_REPO_DIR}/scripts/update-ui.sh" /usr/local/bin/update-ui.sh
if id monitor-energia &> /dev/null; then
  chown -R monitor-energia:monitor-energia /opt/monitor-energia-ui
fi

if [ -f "${INSTALL_REPO_DIR}/versions.json" ]; then
  mkdir -p /etc/monitor-energia
  python3 -c '
import json, os
src = json.load(open(os.environ["SRC"]))
dst_path = "/etc/monitor-energia/installed_versions.json"
dst = json.load(open(dst_path)) if os.path.isfile(dst_path) else dict(src)
dst["ui"] = src.get("ui", "1.0.0")
with open(dst_path, "w", encoding="utf-8") as f:
    json.dump(dst, f, indent=2)
' SRC="${INSTALL_REPO_DIR}/versions.json"
  if id monitor-energia &> /dev/null; then
    chown monitor-energia:monitor-energia /etc/monitor-energia/installed_versions.json
  fi
fi

echo "[3/3] Reiniciando monitor-energia-ui.service..."
systemctl restart monitor-energia-ui.service
systemctl is-active monitor-energia-ui.service

echo "Interface atualizada com sucesso!"

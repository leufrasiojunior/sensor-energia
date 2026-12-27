#!/usr/bin/env bash
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "[ERRO] Execute como root: sudo bash $0 <ui|daemon|scripts|all>"
  exit 1
fi

COMPONENTE="${1:-}"
REPO_URL="${REPO_URL:-https://github.com/leufrasiojunior/sensor-energia.git}"
REPO_BRANCH="${REPO_BRANCH:-main}"
INSTALL_REPO_DIR="${INSTALL_REPO_DIR:-/opt/sensor-energia}"
APP_USER="${APP_USER:-monitor-energia}"

case "${COMPONENTE}" in
  ui|daemon|scripts|all) ;;
  *)
    echo "[ERRO] Componente inválido: '${COMPONENTE}'. Use: ui, daemon, scripts ou all"
    exit 1
    ;;
esac

if [ -d "${INSTALL_REPO_DIR}/.git" ]; then
  git -c safe.directory="${INSTALL_REPO_DIR}" -C "${INSTALL_REPO_DIR}" pull --ff-only origin "${REPO_BRANCH}"
else
  rm -rf "${INSTALL_REPO_DIR}"
  git clone --depth 1 --branch "${REPO_BRANCH}" "${REPO_URL}" "${INSTALL_REPO_DIR}"
fi
if id "${APP_USER}" &> /dev/null; then
  chown -R "${APP_USER}:${APP_USER}" "${INSTALL_REPO_DIR}"
fi

atualizar_daemon() {
  echo "[DAEMON] Atualizando monitor_energia.py..."
  install -m 755 "${INSTALL_REPO_DIR}/src/monitor_energia.py" /usr/local/bin/monitor_energia.py
  systemctl restart monitor-energia.service
}

atualizar_scripts() {
  echo "[SCRIPTS] Atualizando scripts e unidades systemd..."
  install -m 755 "${INSTALL_REPO_DIR}/scripts/atualiza_arduino.sh" /usr/local/bin/atualiza_arduino.sh
  install -m 755 "${INSTALL_REPO_DIR}/scripts/update-ui.sh" /usr/local/bin/update-ui.sh
  install -m 755 "${INSTALL_REPO_DIR}/scripts/update-componente.sh" /usr/local/bin/update-componente.sh
  install -m 644 "${INSTALL_REPO_DIR}/systemd/monitor-energia.service" /etc/systemd/system/monitor-energia.service
  install -m 644 "${INSTALL_REPO_DIR}/systemd/monitor-energia-ui.service" /etc/systemd/system/monitor-energia-ui.service
  install -m 644 "${INSTALL_REPO_DIR}/systemd/monitor-energia-terminal.service" /etc/systemd/system/monitor-energia-terminal.service
  systemctl daemon-reload
  systemctl restart monitor-energia.service
  systemctl restart monitor-energia-terminal.service || true
}

atualizar_ui() {
  echo "[UI] Atualizando painel web..."
  mkdir -p /opt/monitor-energia-ui/templates
  install -m 755 "${INSTALL_REPO_DIR}/ui/app.py" /opt/monitor-energia-ui/app.py
  install -m 644 "${INSTALL_REPO_DIR}/ui/templates/index.html" /opt/monitor-energia-ui/templates/index.html
  if id "${APP_USER}" &> /dev/null; then
    chown -R "${APP_USER}:${APP_USER}" /opt/monitor-energia-ui
  fi
}

reiniciar_ui() {
  echo "[UI] Reiniciando monitor-energia-ui.service..."
  systemctl restart monitor-energia-ui.service
}

registrar_versao() {
  local comp="$1"
  local src="${INSTALL_REPO_DIR}/versions.json"
  local dst="/etc/monitor-energia/installed_versions.json"
  if [ -f "${src}" ]; then
    mkdir -p /etc/monitor-energia
    python3 -c '
import json, sys
comp, src_p, dst_p = sys.argv[1], sys.argv[2], sys.argv[3]
with open(src_p, "r", encoding="utf-8") as f:
    src = json.load(f)
try:
    with open(dst_p, "r", encoding="utf-8") as f:
        dst = json.load(f)
except Exception:
    dst = dict(src)
if comp == "all":
    for k in ("ui", "daemon", "scripts"):
        if k in src:
            dst[k] = str(src[k])
elif comp in src:
    dst[comp] = str(src[comp])
with open(dst_p, "w", encoding="utf-8") as f:
    json.dump(dst, f, indent=2)
' "${comp}" "${src}" "${dst}"
    if id "${APP_USER}" &> /dev/null; then
      chown "${APP_USER}:${APP_USER}" "${dst}"
    fi
  fi
}

case "${COMPONENTE}" in
  daemon)
    atualizar_daemon
    registrar_versao daemon
    ;;
  scripts)
    atualizar_scripts
    registrar_versao scripts
    ;;
  ui)
    atualizar_ui
    registrar_versao ui
    reiniciar_ui
    ;;
  all)
    atualizar_daemon
    atualizar_scripts
    atualizar_ui
    registrar_versao all
    reiniciar_ui
    ;;
esac

echo "Componente '${COMPONENTE}' atualizado com sucesso!"

#!/usr/bin/env bash
set -euo pipefail

echo "=================================================================="
echo " PROVISIONAMENTO: MONITOR DE ENERGIA (RPi + Arduino + UI)"
echo "=================================================================="

if [ "${EUID}" -ne 0 ]; then
  echo "[ERRO] Execute este script como root:"
  echo "  curl -sSL https://raw.githubusercontent.com/leufrasiojunior/sensor-energia/main/install.sh | sudo bash"
  exit 1
fi

REPO_URL="${REPO_URL:-https://github.com/leufrasiojunior/sensor-energia.git}"
REPO_BRANCH="${REPO_BRANCH:-main}"
INSTALL_REPO_DIR="${INSTALL_REPO_DIR:-/opt/sensor-energia}"
APP_USER="${APP_USER:-monitor-energia}"
APP_HOME="/var/lib/monitor-energia"
SKETCH_DIR="${APP_HOME}/sensor_energia"
SSH_DIR="${APP_HOME}/.ssh"

echo "[0/7] Criando usuário dedicado (${APP_USER}) e ajustando grupos..."
if ! id "${APP_USER}" &> /dev/null; then
  useradd --system --create-home --home-dir "${APP_HOME}" --shell /bin/bash "${APP_USER}"
fi
usermod -aG dialout "${APP_USER}" 2>/dev/null || true
usermod -aG systemd-journal "${APP_USER}" 2>/dev/null || true

echo "[1/7] Atualizando sistema e instalando dependências base..."
apt-get update -y
apt-get install -y python3-pip python3-dev curl unzip git openssh-client

if ! command -v ttyd &> /dev/null; then
  echo "[1/7] Instalando terminal web (ttyd)..."
  if ! apt-get install -y ttyd 2>/dev/null; then
    ARCH="$(uname -m)"
    case "${ARCH}" in
      x86_64) TTYD_ARCH="x86_64" ;;
      aarch64|arm64) TTYD_ARCH="aarch64" ;;
      armv7l|armhf) TTYD_ARCH="armhf" ;;
      *) TTYD_ARCH="" ;;
    esac
    if [ -n "${TTYD_ARCH}" ]; then
      curl -fsSL "https://github.com/tsl0922/ttyd/releases/latest/download/ttyd.${TTYD_ARCH}" -o /usr/local/bin/ttyd && chmod +x /usr/local/bin/ttyd || \
        echo "[AVISO] Não foi possível instalar o ttyd automaticamente."
    else
      echo "[AVISO] Arquitetura ${ARCH} não suportada para download automático do ttyd."
    fi
  fi
fi

echo "[2/7] Instalando bibliotecas Python globais..."
pip3 install pyserial tinytuya flask requests --break-system-packages

echo "[3/7] Instalando arduino-cli e plataforma arduino:avr..."
if ! command -v arduino-cli &> /dev/null; then
  curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | BINDIR=/usr/local/bin sh
fi
arduino-cli core update-index
env HOME="${APP_HOME}" su -s /bin/bash "${APP_USER}" -c "arduino-cli core update-index && arduino-cli core install arduino:avr"

echo "[4/7] Baixando/atualizando repositório (${REPO_URL})..."
if [ -d "${INSTALL_REPO_DIR}/.git" ]; then
  git -C "${INSTALL_REPO_DIR}" pull --ff-only origin "${REPO_BRANCH}"
else
  rm -rf "${INSTALL_REPO_DIR}"
  git clone --depth 1 --branch "${REPO_BRANCH}" "${REPO_URL}" "${INSTALL_REPO_DIR}"
fi

echo "[5/7] Instalando arquivos do projeto e preservando config.json existente..."
mkdir -p /etc/monitor-energia /opt/monitor-energia-ui/templates "${SKETCH_DIR}"

install -m 755 "${INSTALL_REPO_DIR}/src/monitor_energia.py" /usr/local/bin/monitor_energia.py
install -m 755 "${INSTALL_REPO_DIR}/scripts/atualiza_arduino.sh" /usr/local/bin/atualiza_arduino.sh
install -m 755 "${INSTALL_REPO_DIR}/scripts/update-ui.sh" /usr/local/bin/update-ui.sh
install -m 755 "${INSTALL_REPO_DIR}/scripts/update-componente.sh" /usr/local/bin/update-componente.sh
install -m 755 "${INSTALL_REPO_DIR}/ui/app.py" /opt/monitor-energia-ui/app.py
install -m 644 "${INSTALL_REPO_DIR}/ui/templates/index.html" /opt/monitor-energia-ui/templates/index.html
install -m 644 "${INSTALL_REPO_DIR}/arduino/sensor_energia/sensor_energia.ino" "${SKETCH_DIR}/sensor_energia.ino"
if [ -f "${INSTALL_REPO_DIR}/versions.json" ]; then
  install -m 644 "${INSTALL_REPO_DIR}/versions.json" /etc/monitor-energia/installed_versions.json
fi

if [ ! -f /etc/monitor-energia/config.json ]; then
  install -m 600 "${INSTALL_REPO_DIR}/config/config.example.json" /etc/monitor-energia/config.json
  echo "[CONFIG] Criado /etc/monitor-energia/config.json a partir do modelo."
else
  echo "[CONFIG] /etc/monitor-energia/config.json já existe e foi mantido."
  CFG_SKETCH="$(python3 -c 'import json; print(json.load(open("/etc/monitor-energia/config.json")).get("arduino", {}).get("sketch_dir", ""))' 2>/dev/null || true)"
  if [ -n "${CFG_SKETCH}" ] && [ -d "${CFG_SKETCH}" ]; then
    chown -R "${APP_USER}:${APP_USER}" "${CFG_SKETCH}"
  fi
fi

chown -R "${APP_USER}:${APP_USER}" /etc/monitor-energia /opt/monitor-energia-ui "${APP_HOME}" "${INSTALL_REPO_DIR}"

echo "[6/7] Configurando serviços systemd e sudoers restrito..."
SYSTEMCTL_BIN="$(command -v systemctl)"
cat << EOF > /etc/sudoers.d/monitor-energia
${APP_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} start monitor-energia.service
${APP_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} stop monitor-energia.service
${APP_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} restart monitor-energia.service
${APP_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} restart monitor-energia-ui.service
${APP_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} daemon-reload
${APP_USER} ALL=(root) NOPASSWD: /usr/local/bin/update-ui.sh
${APP_USER} ALL=(root) NOPASSWD: /usr/local/bin/update-componente.sh ui
${APP_USER} ALL=(root) NOPASSWD: /usr/local/bin/update-componente.sh daemon
${APP_USER} ALL=(root) NOPASSWD: /usr/local/bin/update-componente.sh scripts
${APP_USER} ALL=(root) NOPASSWD: /usr/local/bin/update-componente.sh all
${APP_USER} ALL=(root) NOPASSWD: /usr/local/bin/atualiza_arduino.sh
EOF
chmod 440 /etc/sudoers.d/monitor-energia
visudo -cf /etc/sudoers.d/monitor-energia

install -m 644 "${INSTALL_REPO_DIR}/systemd/monitor-energia.service" /etc/systemd/system/monitor-energia.service
install -m 644 "${INSTALL_REPO_DIR}/systemd/monitor-energia-ui.service" /etc/systemd/system/monitor-energia-ui.service
install -m 644 "${INSTALL_REPO_DIR}/systemd/monitor-energia-terminal.service" /etc/systemd/system/monitor-energia-terminal.service

mkdir -p /etc/systemd/system.conf.d /etc/systemd/journald.conf.d
cat << 'EOF' > /etc/systemd/system.conf.d/99-watchdog.conf
[Manager]
RuntimeWatchdogSec=15s
RebootWatchdogSec=2min
EOF

cat << 'EOF' > /etc/systemd/journald.conf.d/99-sd-protect.conf
[Journal]
SystemMaxUse=50M
RuntimeMaxUse=20M
EOF

systemctl restart systemd-journald || true
systemctl daemon-reexec || true
systemctl daemon-reload
systemctl enable monitor-energia.service monitor-energia-ui.service monitor-energia-terminal.service

echo "[7/7] Configurando SSH (${APP_USER}), gravando Arduino (se conectado) e iniciando serviços..."
mkdir -p "${SSH_DIR}" && chmod 700 "${SSH_DIR}" && chown "${APP_USER}:${APP_USER}" "${SSH_DIR}"
if [ ! -f "${SSH_DIR}/id_ed25519" ]; then
  if [ -f /root/.ssh/id_ed25519 ] && [ -f /root/.ssh/id_ed25519.pub ]; then
    cp /root/.ssh/id_ed25519 "${SSH_DIR}/id_ed25519"
    cp /root/.ssh/id_ed25519.pub "${SSH_DIR}/id_ed25519.pub"
    echo "[SSH] Chave Ed25519 existente importada de /root/.ssh/."
  else
    su -s /bin/bash "${APP_USER}" -c "ssh-keygen -t ed25519 -f '${SSH_DIR}/id_ed25519' -N '' -q"
  fi
fi
chmod 600 "${SSH_DIR}/id_ed25519" && chmod 644 "${SSH_DIR}/id_ed25519.pub"
chown -R "${APP_USER}:${APP_USER}" "${SSH_DIR}"

SSH_CONFIGURADO=false
DEFAULT_IP="192.168.31.46"
DEFAULT_USER="root"

if [ -f /etc/monitor-energia/config.json ]; then
  read -r DEFAULT_IP DEFAULT_USER < <(python3 -c '
import json
try:
    with open("/etc/monitor-energia/config.json", "r", encoding="utf-8") as f:
        py = json.load(f).get("python", {})
    print(py.get("proxmox_ip") or "192.168.31.46", py.get("proxmox_user") or "root")
except Exception:
    print("192.168.31.46 root")
') || true
fi

PROXMOX_IP="${DEFAULT_IP}"
PROXMOX_USER="${DEFAULT_USER}"

echo "[SSH] Verificando conexão sem senha para ${PROXMOX_USER}@${PROXMOX_IP}..."
SSH_TEST_OUT=""
if SSH_TEST_OUT="$(env HOME="${APP_HOME}" su -s /bin/bash "${APP_USER}" -c "ssh -i '${SSH_DIR}/id_ed25519' -o UserKnownHostsFile='${SSH_DIR}/known_hosts' -o BatchMode=yes -o StrictHostKeyChecking=no -o ConnectTimeout=4 '${PROXMOX_USER}@${PROXMOX_IP}' 'true'" 2>&1)"; then
  echo "[SSH] Autenticação sem senha já está funcionando para ${PROXMOX_USER}@${PROXMOX_IP}. Pulando etapa SSH."
  SSH_CONFIGURADO=true
else
  echo "[SSH] Conexão sem senha falhou (${PROXMOX_USER}@${PROXMOX_IP}): ${SSH_TEST_OUT}"
  RESP_SSH="n"
  if [ -r /dev/tty ]; then
    read -r -p "Deseja configurar e enviar a chave pública SSH para o servidor agora? [S/n]: " RESP_SSH </dev/tty || RESP_SSH="n"
  fi
  RESP_SSH="${RESP_SSH:-S}"

  if [[ "${RESP_SSH}" =~ ^[SsYy]$ ]]; then
    read -r -p "IP do servidor alvo [${DEFAULT_IP}]: " INPUT_IP </dev/tty || INPUT_IP=""
    PROXMOX_IP="${INPUT_IP:-$DEFAULT_IP}"

    read -r -p "Usuário SSH [${DEFAULT_USER}]: " INPUT_USER </dev/tty || INPUT_USER=""
    PROXMOX_USER="${INPUT_USER:-$DEFAULT_USER}"

    if [ "${PROXMOX_IP}" != "${DEFAULT_IP}" ] || [ "${PROXMOX_USER}" != "${DEFAULT_USER}" ]; then
      python3 -c '
import json, sys
path, ip, user = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "r", encoding="utf-8") as f:
    data = json.load(f)
data.setdefault("python", {})
data["python"]["proxmox_ip"] = ip
data["python"]["proxmox_user"] = user
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
' /etc/monitor-energia/config.json "${PROXMOX_IP}" "${PROXMOX_USER}" && \
        echo "[CONFIG] Atualizado proxmox_ip=${PROXMOX_IP} e proxmox_user=${PROXMOX_USER} em /etc/monitor-energia/config.json." || \
        echo "[AVISO] Não foi possível atualizar /etc/monitor-energia/config.json."
    fi

    echo "[SSH] Enviando chave pública para ${PROXMOX_USER}@${PROXMOX_IP} (digite a senha se solicitado)..."
    if sudo -H -u "${APP_USER}" ssh-copy-id -o StrictHostKeyChecking=no -o UserKnownHostsFile="${SSH_DIR}/known_hosts" -i "${SSH_DIR}/id_ed25519.pub" "${PROXMOX_USER}@${PROXMOX_IP}" </dev/tty; then
      echo "[SSH] Validando conexão SSH sem senha..."
      if sudo -H -u "${APP_USER}" ssh -i "${SSH_DIR}/id_ed25519" -o UserKnownHostsFile="${SSH_DIR}/known_hosts" -o BatchMode=yes -o ConnectTimeout=5 "${PROXMOX_USER}@${PROXMOX_IP}" "hostname && uptime"; then
        echo "[SSH] Autenticação sem senha configurada e validada com sucesso!"
        SSH_CONFIGURADO=true
      else
        echo "[AVISO] A chave foi enviada, mas a validação sem senha falhou."
      fi
    else
      echo "[AVISO] Não foi possível enviar a chave SSH agora (servidor offline ou senha incorreta)."
    fi
  else
    echo "[SSH] Configuração automática pulada pelo usuário."
  fi
fi

if [ "${SSH_CONFIGURADO}" != "true" ]; then
  echo ""
  echo "[AVISO] Configure a chave SSH manualmente depois:"
  echo "  Chave pública (${SSH_DIR}/id_ed25519.pub):"
  cat "${SSH_DIR}/id_ed25519.pub"
  echo "  Comando manual:"
  echo "  su -s /bin/bash ${APP_USER} -c \"ssh-copy-id -i ${SSH_DIR}/id_ed25519.pub ${PROXMOX_USER}@${PROXMOX_IP}\""
  echo ""
fi

if [ -e /dev/ttyUSB0 ]; then
  echo "[ARDUINO] Placa detectada em /dev/ttyUSB0. Compilando e gravando firmware..."
  (cd "${APP_HOME}" && sudo -H -u "${APP_USER}" arduino-cli compile --fqbn arduino:avr:nano "${SKETCH_DIR}") || true
  (cd "${APP_HOME}" && sudo -H -u "${APP_USER}" arduino-cli upload -p /dev/ttyUSB0 --fqbn arduino:avr:nano "${SKETCH_DIR}") || true
fi

systemctl restart monitor-energia.service monitor-energia-ui.service
systemctl restart monitor-energia-terminal.service || true

echo ""
echo "=================================================================="
echo " INSTALAÇÃO CONCLUÍDA COM SUCESSO!"
echo "=================================================================="
echo "1. Painel Web disponível em: http://$(hostname -I | awk '{print $1}'):8080"
echo "   Terminal Web (fallback):  http://$(hostname -I | awk '{print $1}'):7681"
if [ "${SSH_CONFIGURADO}" = "true" ]; then
  echo "2. SSH sem senha validado para ${PROXMOX_USER}@${PROXMOX_IP} (usuário local: ${APP_USER})."
else
  echo "2. Autorize esta chave pública SSH no servidor alvo (authorized_keys):"
  echo ""
  cat "${SSH_DIR}/id_ed25519.pub"
  echo ""
fi
echo "3. Restaure seu backup (.zip) copiando o config.json para /etc/monitor-energia/config.json"
echo "   ou preencha a Local Key do Tuya e o Token do HA direto pelo painel web."
echo "=================================================================="

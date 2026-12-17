#!/usr/bin/env bash
set -euo pipefail

# ==================================================================
#  INSTALADOR: MONITOR DE ENERGIA (RPi + Arduino + UI)
# ==================================================================

REPO_URL="${REPO_URL:-https://github.com/leufrasiojunior/sensor-energia.git}"
REPO_BRANCH="${REPO_BRANCH:-main}"
INSTALL_REPO_DIR="${INSTALL_REPO_DIR:-/opt/sensor-energia}"
APP_USER="${APP_USER:-monitor-energia}"
APP_HOME="/var/lib/monitor-energia"
SKETCH_DIR="${APP_HOME}/sensor_energia"
SSH_DIR="${APP_HOME}/.ssh"
LOG_FILE="/tmp/sensor-energia-install.log"

# Cores e indicadores estilo Pi-hole
if [ -t 1 ] || [ -w /dev/tty ]; then
  COL_NC='\e[0m'
  COL_GREEN='\e[1;32m'
  COL_RED='\e[1;31m'
  COL_YELLOW='\e[1;33m'
  COL_CYAN='\e[1;36m'
  COL_DIM='\e[2m'
  OVER='\r\033[K'
else
  COL_NC=''
  COL_GREEN=''
  COL_RED=''
  COL_YELLOW=''
  COL_CYAN=''
  COL_DIM=''
  OVER='\n'
fi

TICK="[${COL_GREEN}✓${COL_NC}]"
CROSS="[${COL_RED}✗${COL_NC}]"
INFO="[${COL_CYAN}i${COL_NC}]"
WARN="[${COL_YELLOW}!${COL_NC}]"

abort() {
  echo -e "\n\n  ${CROSS} ${COL_RED}Instalação interrompida pelo usuário.${COL_NC}"
  echo -e "  ${INFO} Log parcial salvo em: ${LOG_FILE}\n"
  exit 130
}
trap abort INT TERM

show_banner() {
  echo -e "${COL_CYAN}"
  cat << 'EOF'
   ____                              _____                      _
  / ___|  ___ _ __  ___  ___  _ __  | ____|_ __   ___ _ __ __ _(_) __ _
  \___ \ / _ \ '_ \/ __|/ _ \| '__| |  _| | '_ \ / _ \ '__/ _` | |/ _` |
   ___) |  __/ | | \__ \ (_) | |    | |___| | | |  __/ | | (_| | | (_| |
  |____/ \___|_| |_|___/\___/|_|    |_____|_| |_|\___|_|  \__, |_|\__,_|
                                                          |___/
EOF
  echo -e "${COL_NC}  ${COL_DIM}Monitor de Energia (Raspberry Pi + Arduino + Painel Web)${COL_NC}\n"
}

run_step() {
  local msg="$1"
  shift
  printf "  %b %s..." "${INFO}" "${msg}"
  if "$@" >> "${LOG_FILE}" 2>&1; then
    printf "%b  %b %s\n" "${OVER}" "${TICK}" "${msg}"
    return 0
  else
    local rc=$?
    printf "%b  %b %s\n" "${OVER}" "${CROSS}" "${msg}"
    echo -e "  ${COL_RED}Erro ao executar etapa. Últimas linhas do log (${LOG_FILE}):${COL_NC}"
    tail -n 15 "${LOG_FILE}" | sed 's/^/    /'
    return "${rc}"
  fi
}

as_app_user() {
  local uid gid
  uid="$(id -u "${APP_USER}")"
  gid="$(id -g "${APP_USER}")"
  if command -v setpriv &> /dev/null; then
    (cd "${APP_HOME}" && env HOME="${APP_HOME}" setpriv --reuid="${uid}" --regid="${gid}" --init-groups -- "$@")
  else
    (cd "${APP_HOME}" && sudo -H -u "${APP_USER}" "$@")
  fi
}

mark_repos_safe() {
  local repo="$1"
  if command -v git &> /dev/null && [ -d "${repo}" ]; then
    if ! git config --system --get-all safe.directory 2>/dev/null | grep -qxF "${repo}"; then
      git config --system --add safe.directory "${repo}" || true
    fi
  fi
}

has_whiptail() {
  command -v whiptail &> /dev/null && [ -r /dev/tty ] && [ -w /dev/tty ]
}

tui_input() {
  local title="$1" prompt="$2" default="$3"
  whiptail --title "${title}" --inputbox "${prompt}" 10 64 "${default}" 3>&1 1>&2 2>&3 </dev/tty >/dev/tty
}

tui_yesno() {
  local title="$1" prompt="$2"
  whiptail --title "${title}" --yesno "${prompt}" 10 64 </dev/tty >/dev/tty
}

wizard_config_inicial() {
  local cfg_path="/etc/monitor-energia/config.json"
  local fqbn="arduino:avr:nano"
  local proxmox_ip="192.168.31.46"
  local proxmox_user="root"
  local tuya_ip="192.168.31.11"
  local tuya_id="COLE_SEU_DEVICE_ID_AQUI"
  local tuya_key="COLE_SUA_LOCAL_KEY_AQUI"
  local ha_url="http://192.168.31.47:8123"
  local ha_token="COLE_SEU_TOKEN_HA_AQUI"

  if has_whiptail; then
    whiptail --title "Monitor de Energia - Configuração Inicial" --msgbox \
      "Nenhum config.json encontrado.\n\nVamos preencher os parâmetros principais.\nVocê poderá alterar tudo depois pelo Painel Web (:8080)." \
      11 64 </dev/tty >/dev/tty || true

    fqbn=$(whiptail --title "Placa Arduino" --radiolist \
      "Selecione o modelo da placa Arduino:" 13 66 3 \
      "arduino:avr:nano" "Arduino Nano (Bootloader Novo)" ON \
      "arduino:avr:nano:cpu=atmega328old" "Arduino Nano (Clone CH340 Antigo)" OFF \
      "arduino:avr:uno" "Arduino Uno" OFF \
      3>&1 1>&2 2>&3 </dev/tty >/dev/tty) || fqbn="arduino:avr:nano"

    proxmox_ip=$(tui_input "Servidor Alvo (SSH)" "IP do servidor para shutdown (Proxmox/VM):" "${proxmox_ip}") || proxmox_ip="192.168.31.46"
    proxmox_user=$(tui_input "Servidor Alvo (SSH)" "Usuário SSH no servidor alvo:" "${proxmox_user}") || proxmox_user="root"
    tuya_ip=$(tui_input "Relé Tuya Local" "IP do relé inteligente na rede local:" "${tuya_ip}") || tuya_ip="192.168.31.11"
    tuya_id=$(tui_input "Relé Tuya Local" "Device ID do relé Tuya:" "${tuya_id}") || tuya_id="COLE_SEU_DEVICE_ID_AQUI"
    tuya_key=$(tui_input "Relé Tuya Local" "Local Key (16 caracteres):" "${tuya_key}") || tuya_key="COLE_SUA_LOCAL_KEY_AQUI"
    ha_url=$(tui_input "Home Assistant" "URL do Home Assistant:" "${ha_url}") || ha_url="http://192.168.31.47:8123"
    ha_token=$(tui_input "Home Assistant" "Token de Acesso de Longa Duração:" "${ha_token}") || ha_token="COLE_SEU_TOKEN_HA_AQUI"
  fi

  python3 -c '
import json, sys
tpl_p, out_p, fqbn, pip, puser, tip, tid, tkey, hurl, htok = sys.argv[1:11]
with open(tpl_p, "r", encoding="utf-8") as f:
    data = json.load(f)
data["arduino"]["fqbn"] = fqbn
data["python"]["proxmox_ip"] = pip
data["python"]["proxmox_user"] = puser
data["python"]["tuya_ip"] = tip
data["python"]["tuya_device_id"] = tid
data["python"]["tuya_local_key"] = tkey
data["python"]["ha_url"] = hurl
data["python"]["ha_token"] = htok
with open(out_p, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
' "${INSTALL_REPO_DIR}/config/config.example.json" "${cfg_path}" \
    "${fqbn}" "${proxmox_ip}" "${proxmox_user}" "${tuya_ip}" "${tuya_id}" "${tuya_key}" "${ha_url}" "${ha_token}"
  chmod 600 "${cfg_path}"
}

# ==================================================================
#  INÍCIO DA INSTALAÇÃO
# ==================================================================

if [ "${EUID}" -ne 0 ]; then
  echo -e "  ${CROSS} Execute este script como root:"
  echo -e "    curl -sSL https://raw.githubusercontent.com/leufrasiojunior/sensor-energia/main/install.sh | sudo bash"
  exit 1
fi

: > "${LOG_FILE}"
show_banner
echo -e "  ${INFO} Log detalhado em: ${COL_DIM}${LOG_FILE}${COL_NC}\n"

# [0/7] Usuário dedicado
criar_usuario_dedicado() {
  if ! id "${APP_USER}" &> /dev/null; then
    useradd --system --create-home --home-dir "${APP_HOME}" --shell /bin/bash "${APP_USER}"
  fi
  usermod -aG dialout "${APP_USER}" 2>/dev/null || true
  usermod -aG systemd-journal "${APP_USER}" 2>/dev/null || true
}
run_step "Configurando usuário dedicado (${APP_USER}) e grupos" criar_usuario_dedicado

# [1/7] Dependências base + whiptail + ttyd (com checagem prévia)
PACOTES_APT=(python3-pip python3-dev curl unzip git openssh-client whiptail)
FALTANDO_APT=()
for pkg in "${PACOTES_APT[@]}"; do
  if ! dpkg -s "${pkg}" &> /dev/null; then
    FALTANDO_APT+=("${pkg}")
  fi
done

if [ "${#FALTANDO_APT[@]}" -eq 0 ]; then
  printf "  %b Dependências base (apt) já instaladas\n" "${TICK}"
else
  printf "  %b Faltando pacotes apt: %b%s%b\n" "${CROSS}" "${COL_RED}" "${FALTANDO_APT[*]}" "${COL_NC}"
  instalar_apt_faltantes() {
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends "${FALTANDO_APT[@]}"
  }
  run_step "Instalando pacotes faltantes (${FALTANDO_APT[*]})" instalar_apt_faltantes
fi

if command -v ttyd &> /dev/null; then
  printf "  %b Terminal web (ttyd) já instalado\n" "${TICK}"
else
  printf "  %b Terminal web (ttyd) não encontrado\n" "${CROSS}"
  instalar_ttyd() {
    export DEBIAN_FRONTEND=noninteractive
    if ! apt-get install -y -qq --no-install-recommends ttyd 2>/dev/null; then
      apt-get update -qq && apt-get install -y -qq --no-install-recommends ttyd 2>/dev/null || {
        local arch ttyd_arch=""
        arch="$(uname -m)"
        case "${arch}" in
          x86_64) ttyd_arch="x86_64" ;;
          aarch64|arm64) ttyd_arch="aarch64" ;;
          armv7l|armhf) ttyd_arch="armhf" ;;
        esac
        if [ -n "${ttyd_arch}" ]; then
          curl -fsSL "https://github.com/tsl0922/ttyd/releases/latest/download/ttyd.${ttyd_arch}" -o /usr/local/bin/ttyd && chmod +x /usr/local/bin/ttyd
        fi
      }
    fi
  }
  run_step "Instalando terminal web (ttyd)" instalar_ttyd || true
fi

# [2/7] Bibliotecas Python (com checagem prévia)
FALTANDO_PIP=()
python3 -c "import serial" 2>/dev/null || FALTANDO_PIP+=("pyserial")
python3 -c "import tinytuya" 2>/dev/null || FALTANDO_PIP+=("tinytuya")
python3 -c "import flask" 2>/dev/null || FALTANDO_PIP+=("flask")
python3 -c "import requests" 2>/dev/null || FALTANDO_PIP+=("requests")

if [ "${#FALTANDO_PIP[@]}" -eq 0 ]; then
  printf "  %b Bibliotecas Python já instaladas\n" "${TICK}"
else
  printf "  %b Faltando bibliotecas Python: %b%s%b\n" "${CROSS}" "${COL_RED}" "${FALTANDO_PIP[*]}" "${COL_NC}"
  run_step "Instalando bibliotecas Python (${FALTANDO_PIP[*]})" \
    pip3 install -q "${FALTANDO_PIP[@]}" --break-system-packages
fi

# [3/7] arduino-cli e core AVR (com checagem prévia)
TEM_ARDUINO_CLI=false
TEM_CORE_AVR=false
command -v arduino-cli &> /dev/null && TEM_ARDUINO_CLI=true
if [ "${TEM_ARDUINO_CLI}" = "true" ] && as_app_user arduino-cli core list 2>/dev/null | grep -q "arduino:avr"; then
  TEM_CORE_AVR=true
fi

if [ "${TEM_ARDUINO_CLI}" = "true" ] && [ "${TEM_CORE_AVR}" = "true" ]; then
  printf "  %b arduino-cli e plataforma arduino:avr já instalados\n" "${TICK}"
else
  [ "${TEM_ARDUINO_CLI}" = "false" ] && printf "  %b arduino-cli não encontrado\n" "${CROSS}"
  [ "${TEM_CORE_AVR}" = "false" ] && printf "  %b Plataforma arduino:avr não encontrada\n" "${CROSS}"
  instalar_arduino_cli() {
    if ! command -v arduino-cli &> /dev/null; then
      curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | BINDIR=/usr/local/bin sh
    fi
    as_app_user arduino-cli core update-index
    as_app_user arduino-cli core install arduino:avr
  }
  run_step "Instalando arduino-cli e plataforma arduino:avr" instalar_arduino_cli
fi

# [4/7] Repositório Git
sincronizar_repo() {
  mark_repos_safe "${INSTALL_REPO_DIR}"
  if [ -d "${INSTALL_REPO_DIR}/.git" ]; then
    git -C "${INSTALL_REPO_DIR}" pull --ff-only origin "${REPO_BRANCH}"
  else
    rm -rf "${INSTALL_REPO_DIR}"
    git clone -q --depth 1 --branch "${REPO_BRANCH}" "${REPO_URL}" "${INSTALL_REPO_DIR}"
  fi
  mark_repos_safe "${INSTALL_REPO_DIR}"
}
run_step "Baixando/atualizando repositório GitHub" sincronizar_repo

# [5/7] Arquivos do projeto e config.json
instalar_arquivos_projeto() {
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
}
run_step "Instalando arquivos da aplicação e scripts" instalar_arquivos_projeto

if [ ! -f /etc/monitor-energia/config.json ]; then
  wizard_config_inicial
  printf "  %b %s\n" "${TICK}" "Criado /etc/monitor-energia/config.json via assistente"
else
  printf "  %b %s\n" "${TICK}" "Configuração existente mantida (/etc/monitor-energia/config.json)"
  CFG_SKETCH="$(python3 -c 'import json; print(json.load(open("/etc/monitor-energia/config.json")).get("arduino", {}).get("sketch_dir", ""))' 2>/dev/null || true)"
  if [ -n "${CFG_SKETCH}" ] && [ -d "${CFG_SKETCH}" ]; then
    chown -R "${APP_USER}:${APP_USER}" "${CFG_SKETCH}"
  fi
fi

chown -R "${APP_USER}:${APP_USER}" /etc/monitor-energia /opt/monitor-energia-ui "${APP_HOME}" "${INSTALL_REPO_DIR}"

# [6/7] Systemd, Sudoers, Hardware Watchdog & SD Protect
configurar_systemd_e_sudoers() {
  local systemctl_bin
  systemctl_bin="$(command -v systemctl)"

  cat << EOF > /etc/sudoers.d/monitor-energia
${APP_USER} ALL=(root) NOPASSWD: ${systemctl_bin} start monitor-energia.service
${APP_USER} ALL=(root) NOPASSWD: ${systemctl_bin} stop monitor-energia.service
${APP_USER} ALL=(root) NOPASSWD: ${systemctl_bin} restart monitor-energia.service
${APP_USER} ALL=(root) NOPASSWD: ${systemctl_bin} restart monitor-energia-ui.service
${APP_USER} ALL=(root) NOPASSWD: ${systemctl_bin} daemon-reload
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
}
run_step "Configurando systemd, sudoers, hardware watchdog e proteção SD" configurar_systemd_e_sudoers

# [7/7] SSH, Arduino e Serviços
mkdir -p "${SSH_DIR}" && chmod 700 "${SSH_DIR}" && chown "${APP_USER}:${APP_USER}" "${SSH_DIR}"
if [ ! -f "${SSH_DIR}/id_ed25519" ]; then
  if [ -f /root/.ssh/id_ed25519 ] && [ -f /root/.ssh/id_ed25519.pub ]; then
    cp /root/.ssh/id_ed25519 "${SSH_DIR}/id_ed25519"
    cp /root/.ssh/id_ed25519.pub "${SSH_DIR}/id_ed25519.pub"
    printf "  %b %s\n" "${TICK}" "Chave Ed25519 existente importada de /root/.ssh/"
  else
    as_app_user ssh-keygen -t ed25519 -f "${SSH_DIR}/id_ed25519" -N "" -q
    printf "  %b %s\n" "${TICK}" "Nova chave Ed25519 gerada para ${APP_USER}"
  fi
fi
chmod 600 "${SSH_DIR}/id_ed25519" && chmod 644 "${SSH_DIR}/id_ed25519.pub"
chown -R "${APP_USER}:${APP_USER}" "${SSH_DIR}"

SSH_CONFIGURADO=false
DEFAULT_IP="192.168.31.46"
DEFAULT_USER="root"
read -r DEFAULT_IP DEFAULT_USER < <(python3 -c '
import json
try:
    py = json.load(open("/etc/monitor-energia/config.json", "r", encoding="utf-8")).get("python", {})
    print(py.get("proxmox_ip") or "192.168.31.46", py.get("proxmox_user") or "root")
except Exception:
    print("192.168.31.46 root")
') || true

PROXMOX_IP="${DEFAULT_IP}"
PROXMOX_USER="${DEFAULT_USER}"

printf "  %b Verificando conexão SSH sem senha (%s@%s)..." "${INFO}" "${PROXMOX_USER}" "${PROXMOX_IP}"
SSH_TEST_OUT=""
if SSH_TEST_OUT="$(as_app_user ssh -i "${SSH_DIR}/id_ed25519" -o UserKnownHostsFile="${SSH_DIR}/known_hosts" -o BatchMode=yes -o StrictHostKeyChecking=no -o ConnectTimeout=4 "${PROXMOX_USER}@${PROXMOX_IP}" "true" 2>&1)"; then
  printf "%b  %b Autenticação SSH sem senha já ativa (%s@%s)\n" "${OVER}" "${TICK}" "${PROXMOX_USER}" "${PROXMOX_IP}"
  SSH_CONFIGURADO=true
else
  printf "%b  %b SSH sem senha ainda não configurado (%s@%s)\n" "${OVER}" "${WARN}" "${PROXMOX_USER}" "${PROXMOX_IP}"
  CONFIGURAR_SSH_AGORA=false
  if has_whiptail; then
    if tui_yesno "Autenticação SSH sem Senha" "Deseja configurar e enviar a chave pública SSH para ${PROXMOX_USER}@${PROXMOX_IP} agora?"; then
      CONFIGURAR_SSH_AGORA=true
      PROXMOX_IP=$(tui_input "Servidor Alvo (SSH)" "IP do servidor alvo:" "${DEFAULT_IP}") || PROXMOX_IP="${DEFAULT_IP}"
      PROXMOX_USER=$(tui_input "Servidor Alvo (SSH)" "Usuário SSH:" "${DEFAULT_USER}") || PROXMOX_USER="${DEFAULT_USER}"
    fi
  elif [ -r /dev/tty ]; then
    read -r -p "  Deseja configurar e enviar a chave pública SSH agora? [S/n]: " RESP_SSH </dev/tty || RESP_SSH="n"
    RESP_SSH="${RESP_SSH:-S}"
    if [[ "${RESP_SSH}" =~ ^[SsYy]$ ]]; then
      CONFIGURAR_SSH_AGORA=true
      read -r -p "  IP do servidor alvo [${DEFAULT_IP}]: " INPUT_IP </dev/tty || INPUT_IP=""
      PROXMOX_IP="${INPUT_IP:-$DEFAULT_IP}"
      read -r -p "  Usuário SSH [${DEFAULT_USER}]: " INPUT_USER </dev/tty || INPUT_USER=""
      PROXMOX_USER="${INPUT_USER:-$DEFAULT_USER}"
    fi
  fi

  if [ "${CONFIGURAR_SSH_AGORA}" = "true" ]; then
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
' /etc/monitor-energia/config.json "${PROXMOX_IP}" "${PROXMOX_USER}" || true
    fi

    echo -e "  ${INFO} Enviando chave pública para ${PROXMOX_USER}@${PROXMOX_IP} (digite a senha se solicitado)..."
    if sudo -H -u "${APP_USER}" ssh-copy-id -o StrictHostKeyChecking=no -o UserKnownHostsFile="${SSH_DIR}/known_hosts" -i "${SSH_DIR}/id_ed25519.pub" "${PROXMOX_USER}@${PROXMOX_IP}" </dev/tty; then
      if as_app_user ssh -i "${SSH_DIR}/id_ed25519" -o UserKnownHostsFile="${SSH_DIR}/known_hosts" -o BatchMode=yes -o ConnectTimeout=5 "${PROXMOX_USER}@${PROXMOX_IP}" "hostname && uptime" >> "${LOG_FILE}" 2>&1; then
        printf "  %b %s\n" "${TICK}" "Autenticação SSH sem senha configurada e validada"
        SSH_CONFIGURADO=true
      else
        printf "  %b %s\n" "${WARN}" "Chave enviada, mas validação sem senha falhou"
      fi
    else
      printf "  %b %s\n" "${WARN}" "Não foi possível enviar a chave SSH agora"
    fi
  fi
fi

# Gravação inicial do Arduino se conectado
PORTA_CFG="$(python3 -c 'import json; print(json.load(open("/etc/monitor-energia/config.json")).get("python", {}).get("porta_serial", "/dev/ttyUSB0"))' 2>/dev/null || echo "/dev/ttyUSB0")"
FQBN_CFG="$(python3 -c 'import json; print(json.load(open("/etc/monitor-energia/config.json")).get("arduino", {}).get("fqbn", "arduino:avr:nano"))' 2>/dev/null || echo "arduino:avr:nano")"
if [ -e "${PORTA_CFG}" ]; then
  gravar_arduino_inicial() {
    as_app_user arduino-cli compile --fqbn "${FQBN_CFG}" "${SKETCH_DIR}"
    as_app_user arduino-cli upload -p "${PORTA_CFG}" --fqbn "${FQBN_CFG}" "${SKETCH_DIR}"
  }
  run_step "Compilando e gravando firmware no Arduino (${PORTA_CFG})" gravar_arduino_inicial || \
    printf "  %b %s\n" "${WARN}" "Falha ao gravar Arduino automaticamente (tente pela interface web)"
fi

iniciar_servicos() {
  systemctl restart monitor-energia.service monitor-energia-ui.service
  systemctl restart monitor-energia-terminal.service || true
}
run_step "Iniciando serviços monitor-energia, UI e Terminal Web" iniciar_servicos

IP_LOCAL="$(hostname -I | awk '{print $1}')"
echo ""
echo -e "  ${COL_GREEN}==================================================================${COL_NC}"
echo -e "  ${TICK} ${COL_GREEN}INSTALAÇÃO CONCLUÍDA COM SUCESSO!${COL_NC}"
echo -e "  ${COL_GREEN}==================================================================${COL_NC}"
echo -e "  ${INFO} Painel Web:       ${COL_CYAN}http://${IP_LOCAL}:8080${COL_NC}"
echo -e "  ${INFO} Terminal Web:     ${COL_CYAN}http://${IP_LOCAL}:7681${COL_NC}"
echo -e "  ${INFO} Usuário serviço:  ${APP_USER}"
echo -e "  ${INFO} Daemon status:    $(systemctl is-active monitor-energia.service 2>/dev/null || echo 'desconhecido')"
if [ "${SSH_CONFIGURADO}" = "true" ]; then
  echo -e "  ${TICK} SSH sem senha:    ${PROXMOX_USER}@${PROXMOX_IP}"
else
  echo -e "  ${WARN} SSH pendente — autorize esta chave pública no servidor alvo:"
  echo -e "      ${COL_DIM}$(cat "${SSH_DIR}/id_ed25519.pub")${COL_NC}"
fi
echo -e "  ${INFO} Log completo:     ${LOG_FILE}"
echo -e "  ${COL_GREEN}==================================================================${COL_NC}"

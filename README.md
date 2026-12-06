# Sensor de Energia (Arduino + Raspberry Pi)

Monitor de energia elétrica utilizando Arduino Nano conectado via serial ao Raspberry Pi, com painel web em Flask, integração com Home Assistant, shutdown remoto via SSH (Proxmox) e controle de relé Tuya.

## Instalação Rápida

Execute no Raspberry Pi como `root` (ou com `sudo`):

```bash
curl -sSL https://raw.githubusercontent.com/leufrasiojunior/sensor-energia/main/install.sh | sudo bash
```

O script `install.sh` realiza automaticamente:
1. Instalação das dependências de sistema (`python3-pip`, `python3-dev`, `curl`, `unzip`, `git`, `openssh-client`).
2. Instalação das bibliotecas Python (`pyserial`, `tinytuya`, `flask`, `requests`).
3. Instalação do `arduino-cli` e da plataforma `arduino:avr`.
4. Clone/atualização deste repositório em `/opt/sensor-energia` e cópia dos arquivos para os caminhos do sistema.
5. Criação de `/etc/monitor-energia/config.json` a partir de `config/config.example.json` (caso ainda não exista).
6. Configuração e ativação dos serviços `systemd` (`monitor-energia.service`, `monitor-energia-ui.service` e `monitor-energia-terminal.service` com `ttyd` na porta `7681`).
7. Geração da chave SSH do `root` (se necessário) e gravação do firmware no Arduino caso `/dev/ttyUSB0` esteja conectado.

## Estrutura do Repositório

- `arduino/sensor_energia/sensor_energia.ino` — Firmware do Arduino para leitura do sensor com debounce.
- `src/monitor_energia.py` — Daemon principal de monitoramento serial, automação Tuya, Home Assistant e SSH.
- `ui/app.py` e `ui/templates/index.html` — Painel web (porta `8080`) para configuração, logs, backup e atualização do Arduino.
- `scripts/atualiza_arduino.sh` — Script auxiliar para compilar e gravar o firmware via `arduino-cli`.
- `scripts/update-ui.sh` — Atualiza apenas o painel web (`ui/app.py` e `ui/templates/index.html`) no RPi e reinicia `monitor-energia-ui.service`.
- `systemd/` — Units `systemd` para o daemon e para o painel web.
- `config/config.example.json` — Modelo de configuração (sem credenciais reais).
- `install.sh` — Script de provisionamento e instalação de dependências.

## Atualizar Apenas a Interface no RPi

Quando houver atualizações apenas no painel web, execute no Raspberry Pi:

```bash
sudo bash /opt/sensor-energia/scripts/update-ui.sh
```

Ou diretamente via `curl`:

```bash
curl -sSL https://raw.githubusercontent.com/leufrasiojunior/sensor-energia/main/scripts/update-ui.sh | sudo bash
```

## Testar a Interface Localmente

Para rodar o painel web na sua máquina local usando uma cópia do arquivo de configuração:

```bash
cp config/config.example.json /tmp/config-dev.json
MONITOR_CONFIG_PATH=/tmp/config-dev.json FLASK_DEBUG=1 PORT=8080 python3 ui/app.py
```

## Configuração

Após a instalação:
- Acesse o painel web em `http://<IP-DO-RPI>:8080`, ou
- Edite `/etc/monitor-energia/config.json` (ou restaure seu backup `.zip`) preenchendo `tuya_device_id`, `tuya_local_key`, `ha_token`, IP do Proxmox e demais parâmetros.

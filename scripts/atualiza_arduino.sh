#!/usr/bin/env bash
set -euo pipefail

# --- CONFIGURAÇÕES ---
SERVICO="monitor-energia.service"
SKETCH_DIR="/var/lib/monitor-energia/sensor_energia"
PORTA="/dev/ttyUSB0"
FQBN="arduino:avr:nano" # Use arduino:avr:nano:cpu=atmega328old para clones CH340 antigos ou arduino:avr:uno para Uno

reiniciar_servico() {
    echo "[3/3] Religando ${SERVICO}..."
    sudo systemctl start "${SERVICO}"
}
trap reiniciar_servico EXIT

echo "[1/3] Compilando sketch em ${SKETCH_DIR}..."
arduino-cli compile --fqbn "${FQBN}" "${SKETCH_DIR}"

echo "[2/3] Parando ${SERVICO} e gravando na porta ${PORTA}..."
sudo systemctl stop "${SERVICO}"
sleep 1
arduino-cli upload -p "${PORTA}" --fqbn "${FQBN}" "${SKETCH_DIR}"

echo "Upload concluído com sucesso!"

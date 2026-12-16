#!/usr/bin/env python3
import json
import time
import traceback
import serial
import subprocess
import requests
import tinytuya
from datetime import datetime

CONFIG_PATH = "/etc/monitor-energia/config.json"
SERIAL_WATCHDOG_SEG = 90
HA_HEARTBEAT_SEG = 60
LOG_HEARTBEAT_SEG = 600


def carregar_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["python"]


def notificar_ha(cfg: dict, estado: str, motivo: str, silencioso: bool = False):
    """Cria/atualiza automaticamente a entidade no Home Assistant via REST API."""
    if not cfg.get("ha_habilitado") or not cfg.get("ha_token"):
        return
    url = f"{cfg['ha_url'].rstrip('/')}/api/states/{cfg['ha_entity_id']}"
    headers = {
        "Authorization": f"Bearer {cfg['ha_token']}",
        "Content-Type": "application/json",
    }
    payload = {
        "state": estado,
        "attributes": {
            "friendly_name": "Status Energia da Rua (RPi-Relé)",
            "icon": "mdi:transmission-tower" if estado == "online" else "mdi:transmission-tower-off",
            "motivo": motivo,
            "ultima_atualizacao": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
    }
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=5)
        if not silencioso or r.status_code not in (200, 201):
            print(f"[HA] Entidade {cfg['ha_entity_id']} -> '{estado}' (HTTP {r.status_code})", flush=True)
    except Exception as e:
        print(f"[HA] Falha ao atualizar Home Assistant (ignorado se HA já estiver offline): {e}", flush=True)


def aguardar_ping_e_estabilizar(cfg: dict):
    """Aguarda resposta de ping no DNS do Google (8.8.8.8) e conta tempo de estabilização."""
    host = cfg.get("ping_host", "8.8.8.8")
    estabilizacao = int(cfg.get("delay_pos_ping_seg", 30))
    print(f"[REDE] Aguardando resposta de ping em {host}...", flush=True)

    while True:
        res = subprocess.run(
            ["ping", "-c", "1", "-W", "2", host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        if res.returncode == 0:
            print(f"[REDE] Ping em {host} respondeu! Aguardando {estabilizacao}s de estabilização...", flush=True)
            break
        time.sleep(2)

    time.sleep(estabilizacao)


def controlar_rele(cfg: dict, ligar: bool) -> bool:
    acao = "ON" if ligar else "OFF"
    for tentativa in range(1, 5):
        try:
            d = tinytuya.OutletDevice(
                cfg["tuya_device_id"],
                cfg["tuya_ip"],
                cfg["tuya_local_key"]
            )
            d.set_version(float(cfg["tuya_version"]))
            d.set_socketTimeout(5)
            res = d.turn_on() if ligar else d.turn_off()
            print(f"[TUYA] Relé mini-pc -> {acao} (tentativa {tentativa}): {res}", flush=True)
            if isinstance(res, dict) and "dps" in res:
                return True
        except Exception as e:
            print(f"[TUYA] Falha ao enviar {acao} (tentativa {tentativa}): {e}", flush=True)
        time.sleep(3)
    return False


def garantir_rele_ligado_pos_blackout(cfg: dict):
    """Verifica o estado do relé após retorno de blackout sem cortar energia se já estiver ON."""
    for tentativa in range(1, 6):
        try:
            d = tinytuya.OutletDevice(
                cfg["tuya_device_id"],
                cfg["tuya_ip"],
                cfg["tuya_local_key"]
            )
            d.set_version(float(cfg["tuya_version"]))
            d.set_socketTimeout(5)
            st = d.status()
            estado_atual = st.get("dps", {}).get("1") if isinstance(st, dict) else None
            print(f"[TUYA] Status pós-blackout (tentativa {tentativa}): dps.1 = {estado_atual}", flush=True)

            if estado_atual is False:
                print("[TUYA] Relé estava OFF pós-blackout. Ligando agora...", flush=True)
                d.turn_on()
            return True
        except Exception as e:
            print(f"[TUYA] Tentativa {tentativa} falhou ao consultar relé: {e}", flush=True)
        time.sleep(4)
    return False


def desligar_servidor(cfg: dict):
    comando_remoto = "sudo shutdown -h now" if cfg["usar_sudo"] else "shutdown -h now"
    alvo = f"{cfg['proxmox_user']}@{cfg['proxmox_ip']}"
    print(f"[SSH] Enviando '{comando_remoto}' para {alvo}...", flush=True)
    cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=5",
        alvo,
        comando_remoto
    ]
    subprocess.run(cmd, check=False)


def main():
    cfg = carregar_config()
    print("[SISTEMA] Monitor de energia iniciado.", flush=True)

    while True:
        try:
            cfg = carregar_config()
            with serial.Serial(cfg["porta_serial"], int(cfg["baud_rate"]), timeout=1) as ser:
                print(f"[SERIAL] Conectado em {cfg['porta_serial']}", flush=True)
                ultimo_contato_arduino = time.time()
                ultimo_heartbeat_ha = 0.0
                ultimo_log_heartbeat = time.time()
                ultimo_estado = None

                while True:
                    linha = ser.readline().decode("utf-8", errors="ignore").strip()
                    agora = time.time()

                    if not linha:
                        if (agora - ultimo_contato_arduino) > SERIAL_WATCHDOG_SEG:
                            print(
                                f"[WATCHDOG] Sem resposta do Arduino há {SERIAL_WATCHDOG_SEG}s. "
                                "Reiniciando conexão serial...",
                                flush=True,
                            )
                            try:
                                ser.dtr = False
                                time.sleep(0.2)
                                ser.dtr = True
                            except Exception:
                                pass
                            break

                        if ultimo_estado and (agora - ultimo_heartbeat_ha) >= HA_HEARTBEAT_SEG:
                            notificar_ha(cfg, ultimo_estado, "Heartbeat periódico (sensor ativo)", silencioso=True)
                            ultimo_heartbeat_ha = agora
                        continue

                    ultimo_contato_arduino = agora

                    if linha in ("HEARTBEAT:ONLINE", "HEARTBEAT:OFFLINE"):
                        ultimo_estado = "online" if linha == "HEARTBEAT:ONLINE" else "offline"
                        if (agora - ultimo_heartbeat_ha) >= HA_HEARTBEAT_SEG:
                            notificar_ha(cfg, ultimo_estado, "Heartbeat periódico (sensor ativo)", silencioso=True)
                            ultimo_heartbeat_ha = agora
                        if (agora - ultimo_log_heartbeat) >= LOG_HEARTBEAT_SEG:
                            print(f"[HEARTBEAT] Arduino ativo ({ultimo_estado})", flush=True)
                            ultimo_log_heartbeat = agora
                        continue

                    print(f"[ARDUINO] {linha}", flush=True)

                    if linha == "STATUS:ONLINE":
                        ultimo_estado = "online"
                        print("[BOOT] Arduino iniciou com energia presente. Validando rede...", flush=True)
                        aguardar_ping_e_estabilizar(cfg)
                        garantir_rele_ligado_pos_blackout(cfg)
                        notificar_ha(cfg, "online", "Inicialização / Retorno pós-blackout")
                        ultimo_contato_arduino = time.time()
                        ultimo_heartbeat_ha = ultimo_contato_arduino

                    elif linha == "STATUS:OFFLINE":
                        ultimo_estado = "offline"
                        notificar_ha(cfg, "offline", "Arduino iniciou sem energia da rua")
                        ultimo_heartbeat_ha = time.time()

                    elif linha == "EVENTO:QUEDA":
                        ultimo_estado = "offline"
                        delay_queda = int(cfg["delay_queda_seg"])
                        notificar_ha(cfg, "offline", f"Queda detectada (aguardando {delay_queda}s)")
                        ultimo_heartbeat_ha = time.time()
                        print(f"[ALERTA] Queda detectada. Aguardando {delay_queda}s...", flush=True)

                        inicio = time.time()
                        energia_voltou_rapido = False

                        while (time.time() - inicio) < delay_queda:
                            check = ser.readline().decode("utf-8", errors="ignore").strip()
                            if check:
                                ultimo_contato_arduino = time.time()
                            if check == "EVENTO:RETORNO":
                                print("[INFO] Energia voltou antes do limite. Shutdown cancelado.", flush=True)
                                ultimo_estado = "online"
                                notificar_ha(cfg, "online", "Energia restabelecida antes do shutdown")
                                ultimo_heartbeat_ha = time.time()
                                energia_voltou_rapido = True
                                break

                        if not energia_voltou_rapido:
                            notificar_ha(cfg, "desligando_servidor", "Limite de queda atingido; iniciando shutdown do Proxmox")
                            time.sleep(2)  # Garante gravação no banco do HA antes de desligar a VM
                            desligar_servidor(cfg)

                            if cfg["desligar_rele_apos_shutdown"]:
                                espera = int(cfg["tempo_shutdown_servidor"])
                                print(f"[INFO] Aguardando {espera}s para cortar relé...", flush=True)
                                time.sleep(espera)
                                controlar_rele(cfg, False)
                        ultimo_contato_arduino = time.time()

                    elif linha == "EVENTO:RETORNO":
                        ultimo_estado = "online"
                        delay_ret = int(cfg["delay_retorno_seg"])
                        print(f"[INFO] Energia retornou. Aguardando {delay_ret}s para estabilizar...", flush=True)
                        time.sleep(delay_ret)

                        controlar_rele(cfg, False)
                        time.sleep(5)
                        controlar_rele(cfg, True)

                        # Aguarda rede/HA voltarem para registrar o estado online no histórico
                        aguardar_ping_e_estabilizar(cfg)
                        notificar_ha(cfg, "online", "Energia restabelecida e servidor religado")
                        ultimo_contato_arduino = time.time()
                        ultimo_heartbeat_ha = ultimo_contato_arduino

        except serial.SerialException as e:
            print(f"[ERRO SERIAL] {e}. Reconectando em 5s...", flush=True)
            time.sleep(5)
        except Exception as e:
            print(f"[ERRO INESPERADO] {e}. Reiniciando ciclo em 5s...", flush=True)
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    main()

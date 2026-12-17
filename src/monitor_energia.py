#!/usr/bin/env python3
import json
import os
import socket
import time
import traceback
import serial
import subprocess
import requests
import tinytuya
from datetime import datetime

CONFIG_PATH = "/etc/monitor-energia/config.json"
SERIAL_PING_SEG = 60
SERIAL_WATCHDOG_SEG = 90
HA_HEARTBEAT_SEG = 60
LOG_HEARTBEAT_SEG = 600


def _sd_notify(msg: str):
    """Envia notificação ao systemd (READY=1 / WATCHDOG=1) via $NOTIFY_SOCKET."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    try:
        if addr.startswith("@"):
            addr = "\0" + addr[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(msg.encode("utf-8"))
    except Exception:
        pass


def _sleep_com_watchdog(segundos: float):
    """Dorme em blocos curtos mantendo o watchdog do systemd alimentado."""
    restante = float(segundos)
    while restante > 0:
        _sd_notify("WATCHDOG=1")
        fatia = min(5.0, restante)
        time.sleep(fatia)
        restante -= fatia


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


def _host_responde_ping(host: str) -> bool:
    res = subprocess.run(
        ["ping", "-c", "1", "-W", "2", host],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    return res.returncode == 0


def aguardar_ping_e_estabilizar(cfg: dict):
    """Aguarda resposta de ping e conta tempo de estabilização."""
    host = cfg.get("ping_host", "8.8.8.8")
    estabilizacao = int(cfg.get("delay_pos_ping_seg", 30))
    print(f"[REDE] Aguardando resposta de ping em {host}...", flush=True)

    while True:
        _sd_notify("WATCHDOG=1")
        if _host_responde_ping(host):
            print(f"[REDE] Ping em {host} respondeu! Aguardando {estabilizacao}s de estabilização...", flush=True)
            break
        _sleep_com_watchdog(2)

    _sleep_com_watchdog(estabilizacao)


def controlar_rele(cfg: dict, ligar: bool) -> bool:
    acao = "ON" if ligar else "OFF"
    for tentativa in range(1, 5):
        _sd_notify("WATCHDOG=1")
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
        _sleep_com_watchdog(3)
    return False


def garantir_rele_ligado_pos_blackout(cfg: dict):
    """Verifica o estado do relé após retorno de blackout sem cortar energia se já estiver ON."""
    for tentativa in range(1, 6):
        _sd_notify("WATCHDOG=1")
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
        _sleep_com_watchdog(4)
    return False


def desligar_servidor(cfg: dict) -> bool:
    comando_remoto = "sudo shutdown -h now" if cfg["usar_sudo"] else "shutdown -h now"
    alvo = f"{cfg['proxmox_user']}@{cfg['proxmox_ip']}"
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=5",
        alvo,
        comando_remoto
    ]
    for tentativa in range(1, 4):
        _sd_notify("WATCHDOG=1")
        print(f"[SSH] Enviando '{comando_remoto}' para {alvo} (tentativa {tentativa}/3)...", flush=True)
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            print(f"[SSH] Comando de shutdown aceito por {alvo}.", flush=True)
            return True
        saida = (res.stderr or res.stdout or "").strip()
        print(f"[SSH] Tentativa {tentativa} falhou (código {res.returncode}): {saida}", flush=True)
        if tentativa < 3:
            _sleep_com_watchdog(5)
    return False


def _tratar_queda_energia(cfg: dict, ser, origem: str):
    """Executa a contagem de tolerância à queda e o shutdown seguro se não houver retorno."""
    delay_queda = int(cfg["delay_queda_seg"])
    notificar_ha(cfg, "offline", f"{origem} (aguardando {delay_queda}s)")
    print(f"[ALERTA] {origem}. Aguardando {delay_queda}s...", flush=True)

    inicio = time.time()
    ultimo_ha = inicio

    while (time.time() - inicio) < delay_queda:
        _sd_notify("WATCHDOG=1")
        check = ser.readline().decode("utf-8", errors="ignore").strip()
        if check == "EVENTO:RETORNO":
            print("[INFO] Energia voltou antes do limite. Shutdown cancelado.", flush=True)
            notificar_ha(cfg, "online", "Energia restabelecida antes do shutdown")
            return "online"
        if (time.time() - ultimo_ha) >= HA_HEARTBEAT_SEG:
            notificar_ha(cfg, "offline", "Queda em andamento (contagem regressiva)", silencioso=True)
            ultimo_ha = time.time()

    notificar_ha(cfg, "desligando_servidor", "Limite de queda atingido; iniciando shutdown do servidor")
    _sleep_com_watchdog(2)
    ssh_ok = desligar_servidor(cfg)

    if cfg.get("desligar_rele_apos_shutdown"):
        espera = int(cfg["tempo_shutdown_servidor"])
        print(f"[INFO] Aguardando {espera}s para concluir shutdown antes de cortar relé...", flush=True)
        _sleep_com_watchdog(espera)
        if ssh_ok or not _host_responde_ping(cfg["proxmox_ip"]):
            controlar_rele(cfg, False)
        else:
            print(
                f"[SEGURANÇA] SSH falhou e {cfg['proxmox_ip']} ainda responde ao ping. "
                "Corte do relé abortado para evitar desligamento bruto!",
                flush=True,
            )
    return "offline"


def main():
    _sd_notify("READY=1")
    print("[SISTEMA] Monitor de energia iniciado.", flush=True)

    while True:
        _sd_notify("WATCHDOG=1")
        try:
            cfg = carregar_config()
            with serial.Serial(cfg["porta_serial"], int(cfg["baud_rate"]), timeout=1) as ser:
                print(f"[SERIAL] Conectado em {cfg['porta_serial']}", flush=True)
                ultimo_contato_arduino = time.time()
                ultimo_heartbeat_ha = 0.0
                ultimo_log_heartbeat = time.time()
                ultimo_estado = None
                ping_serial_enviado = False

                while True:
                    _sd_notify("WATCHDOG=1")
                    linha = ser.readline().decode("utf-8", errors="ignore").strip()
                    agora = time.time()

                    if not linha:
                        sem_contato = agora - ultimo_contato_arduino
                        if not ping_serial_enviado and sem_contato >= SERIAL_PING_SEG:
                            try:
                                ser.write(b"STATUS?\n")
                                ping_serial_enviado = True
                            except Exception:
                                pass

                        if sem_contato > SERIAL_WATCHDOG_SEG:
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
                    ping_serial_enviado = False

                    if linha in ("HEARTBEAT:ONLINE", "HEARTBEAT:OFFLINE", "PONG"):
                        if linha != "PONG":
                            ultimo_estado = "online" if linha == "HEARTBEAT:ONLINE" else "offline"
                        if ultimo_estado and (agora - ultimo_heartbeat_ha) >= HA_HEARTBEAT_SEG:
                            notificar_ha(cfg, ultimo_estado, "Heartbeat periódico (sensor ativo)", silencioso=True)
                            ultimo_heartbeat_ha = agora
                        if (agora - ultimo_log_heartbeat) >= LOG_HEARTBEAT_SEG:
                            print(f"[HEARTBEAT] Arduino ativo ({ultimo_estado or 'desconhecido'})", flush=True)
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
                        ultimo_estado = _tratar_queda_energia(cfg, ser, "Arduino iniciou sem energia da rua")
                        ultimo_contato_arduino = time.time()
                        ultimo_heartbeat_ha = ultimo_contato_arduino

                    elif linha == "EVENTO:QUEDA":
                        ultimo_estado = _tratar_queda_energia(cfg, ser, "Queda de energia detectada")
                        ultimo_contato_arduino = time.time()
                        ultimo_heartbeat_ha = ultimo_contato_arduino

                    elif linha == "EVENTO:RETORNO":
                        ultimo_estado = "online"
                        delay_ret = int(cfg["delay_retorno_seg"])
                        print(f"[INFO] Energia retornou. Aguardando {delay_ret}s para estabilizar...", flush=True)
                        _sleep_com_watchdog(delay_ret)

                        controlar_rele(cfg, False)
                        _sleep_com_watchdog(5)
                        controlar_rele(cfg, True)

                        aguardar_ping_e_estabilizar(cfg)
                        notificar_ha(cfg, "online", "Energia restabelecida e servidor religado")
                        ultimo_contato_arduino = time.time()
                        ultimo_heartbeat_ha = ultimo_contato_arduino

        except serial.SerialException as e:
            print(f"[ERRO SERIAL] {e}. Reconectando em 5s...", flush=True)
            _sleep_com_watchdog(5)
        except Exception as e:
            print(f"[ERRO INESPERADO] {e}. Reiniciando ciclo em 5s...", flush=True)
            traceback.print_exc()
            _sleep_com_watchdog(5)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
from __future__ import annotations

from collections import deque
import json
import os
import socket
import threading
import time
import traceback
import serial
import subprocess
import requests
import tinytuya
from datetime import datetime

CONFIG_PATH = os.environ.get("MONITOR_CONFIG_PATH", "/etc/monitor-energia/config.json")
SERIAL_PING_SEG = 60
SERIAL_WATCHDOG_SEG = 90
LOG_HEARTBEAT_SEG = 600
DEFAULT_HA_STATUS_PATH = "/dev/shm/monitor-energia-ha-status.json"
FALLBACK_HA_STATUS_PATH = "/tmp/monitor-energia-ha-status.json"
HA_STATUS_PATH = os.environ.get("MONITOR_HA_STATUS_PATH", DEFAULT_HA_STATUS_PATH)
HA_INTERVALO_PADRAO_SEG = 60
HA_INTERVALO_MIN_SEG = 10
HA_HTTP_TIMEOUT_SEG = 4
HA_RETRY_BACKOFFS_SEG = (2, 4)
HA_EVENTO_QUEDA = "sensor_energia_queda"
HA_EVENTO_RETORNO = "sensor_energia_retorno"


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


def _obter_intervalo_ha(cfg: dict) -> int:
    bruto = cfg.get("ha_intervalo_envio_seg", HA_INTERVALO_PADRAO_SEG)
    if bruto is None:
        return HA_INTERVALO_PADRAO_SEG

    valor = None
    if isinstance(bruto, int) and not isinstance(bruto, bool):
        valor = bruto
    elif isinstance(bruto, str):
        limpo = bruto.strip()
        if limpo.isdigit():
            valor = int(limpo)

    if valor is not None and (valor == 0 or valor >= HA_INTERVALO_MIN_SEG):
        return valor

    print(
        f"[HA] Aviso: ha_intervalo_envio_seg inválido ({bruto!r}); "
        f"usando padrão {HA_INTERVALO_PADRAO_SEG}s.",
        flush=True,
    )
    return HA_INTERVALO_PADRAO_SEG


def _ha_esta_configurado(cfg: dict) -> bool:
    return (
        bool(cfg.get("ha_habilitado"))
        and bool(str(cfg.get("ha_url") or "").strip())
        and bool(str(cfg.get("ha_token") or "").strip())
        and bool(str(cfg.get("ha_entity_id") or "").strip())
    )


def _resumir_erro_ha(exc_ou_resp) -> str:
    if hasattr(exc_ou_resp, "status_code"):
        reason = getattr(exc_ou_resp, "reason", "") or ""
        return f"HTTP {exc_ou_resp.status_code}" + (f" ({reason})" if reason else "")
    if isinstance(exc_ou_resp, requests.exceptions.Timeout):
        return "Timeout ao conectar ao Home Assistant"
    if isinstance(exc_ou_resp, requests.exceptions.ConnectionError):
        return "Falha de conexão com o Home Assistant"
    return f"{type(exc_ou_resp).__name__}: {str(exc_ou_resp)}"[:160]


def _gravar_status_ha_tmpfs(status_dict: dict) -> None:
    alvos = [HA_STATUS_PATH]
    if HA_STATUS_PATH == DEFAULT_HA_STATUS_PATH:
        alvos.append(FALLBACK_HA_STATUS_PATH)

    payload_json = json.dumps(status_dict, ensure_ascii=False)
    for alvo in alvos:
        tmp_path = f"{alvo}.tmp.{os.getpid()}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(payload_json)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, alvo)
            return
        except OSError:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass


class NotificadorHA:
    """Worker assíncrono não-bloqueante para notificações imediatas e periódicas ao Home Assistant."""

    def __init__(self, cfg: dict):
        self._cond = threading.Condition(threading.Lock())
        self._cfg: dict = dict(cfg)
        self._intervalo_seg: int = _obter_intervalo_ha(cfg)
        self._fila: deque = deque()
        self._latest_seq: int = 0
        self._estado_conhecido: bool = False
        self._estado_atual: str | None = None
        self._estagio_atual: str = "inicializando"
        self._motivo_atual: str = ""
        self._proximo_periodico_mono: float = 0.0
        self._parar: bool = False
        self._thread: threading.Thread | None = None

    def _montar_snapshot_inativo(self, cfg: dict, estagio: str) -> dict:
        agora_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if _ha_esta_configurado(cfg):
            resultado = "pendente"
            resumo = "Nenhum envio registrado ainda."
        elif not cfg.get("ha_habilitado"):
            resultado = "desativado"
            resumo = "Integração com Home Assistant desativada nas configurações."
        else:
            resultado = "nao_configurado"
            resumo = "Integração não configurada (preencha URL, Entidade e Token do Home Assistant)."
        return {
            "atualizado_em": agora_str,
            "ultimo_envio_em": None,
            "ultimo_resultado": resultado,
            "ultimo_resumo": resumo,
            "ultimo_estado": None,
            "ultimo_estagio": estagio,
            "ultima_origem": None,
            "tentativas": 0,
        }

    def iniciar(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._parar = False
            snapshot = self._montar_snapshot_inativo(self._cfg, self._estagio_atual)
            self._thread = threading.Thread(
                target=self._executar_worker,
                name="ha-notifier",
                daemon=True,
            )
            self._thread.start()
        _gravar_status_ha_tmpfs(snapshot)

    def atualizar_config(self, cfg: dict) -> None:
        snapshot_inativo = None
        with self._cond:
            self._cfg = dict(cfg)
            self._intervalo_seg = _obter_intervalo_ha(cfg)
            if self._intervalo_seg > 0 and self._estado_conhecido:
                agora_mono = time.monotonic()
                alvo_novo = agora_mono + self._intervalo_seg
                self._proximo_periodico_mono = min(
                    self._proximo_periodico_mono or alvo_novo,
                    alvo_novo,
                )
            if not _ha_esta_configurado(self._cfg):
                self._fila.clear()
                snapshot_inativo = self._montar_snapshot_inativo(self._cfg, self._estagio_atual)
            self._cond.notify_all()
        if snapshot_inativo is not None:
            _gravar_status_ha_tmpfs(snapshot_inativo)

    def publicar(
        self,
        estado: str,
        estagio: str,
        origem: str,
        motivo: str,
        evento_tipo: str | None = None,
        shutdown_acionado: bool = False,
        duracao_queda_seg: int | None = None,
    ) -> None:
        with self._cond:
            self._latest_seq += 1
            seq = self._latest_seq
            self._estado_conhecido = True
            self._estado_atual = estado
            self._estagio_atual = estagio
            self._motivo_atual = motivo
            if not _ha_esta_configurado(self._cfg):
                return

            max_tentativas = (1 + len(HA_RETRY_BACKOFFS_SEG)) if origem in ("queda", "retorno") else 1
            self._fila = deque(j for j in self._fila if j.get("evento_tipo") is not None)
            while len(self._fila) >= 16:
                self._fila.popleft()

            self._fila.append(
                {
                    "seq": seq,
                    "estado": estado,
                    "estagio": estagio,
                    "origem": origem,
                    "motivo": motivo,
                    "evento_tipo": evento_tipo,
                    "shutdown_acionado": bool(shutdown_acionado),
                    "duracao_queda_seg": duracao_queda_seg,
                    "horario_evento": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "max_tentativas": max_tentativas,
                    "entidade_ok": False,
                    "evento_ok": evento_tipo is None,
                }
            )
            self._cond.notify_all()

    def parar(self) -> None:
        with self._cond:
            self._parar = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _executar_worker(self) -> None:
        while True:
            job = None
            with self._cond:
                if self._parar:
                    return
                if self._fila:
                    job = self._fila.popleft()
                elif (
                    _ha_esta_configurado(self._cfg)
                    and self._intervalo_seg > 0
                    and self._estado_conhecido
                ):
                    agora_mono = time.monotonic()
                    if self._proximo_periodico_mono <= 0.0:
                        self._proximo_periodico_mono = agora_mono + self._intervalo_seg
                    restante = self._proximo_periodico_mono - agora_mono
                    if restante <= 0.0:
                        job = {
                            "seq": self._latest_seq,
                            "estado": self._estado_atual,
                            "estagio": self._estagio_atual,
                            "origem": "periodico",
                            "motivo": f"Envio periódico ({self._estagio_atual})",
                            "evento_tipo": None,
                            "shutdown_acionado": False,
                            "duracao_queda_seg": None,
                            "horario_evento": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "max_tentativas": 1,
                            "entidade_ok": False,
                            "evento_ok": True,
                        }
                    else:
                        self._cond.wait(timeout=min(restante, 5.0))
                        continue
                else:
                    self._cond.wait(timeout=5.0)
                    continue

            try:
                self._processar_job(job)
            except Exception as e:
                print(f"[HA] Erro inesperado no worker de notificação: {e}", flush=True)

    def _processar_job(self, job: dict) -> None:
        with self._cond:
            cfg = dict(self._cfg)
            intervalo_seg = self._intervalo_seg
        if not _ha_esta_configurado(cfg):
            return

        base_url = str(cfg["ha_url"]).strip().rstrip("/")
        entity_id = str(cfg["ha_entity_id"]).strip()
        token = str(cfg["ha_token"]).strip()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        status_entidade_http = None
        status_evento_http = None

        for tentativa in range(1, job["max_tentativas"] + 1):
            with self._cond:
                if self._parar:
                    return
                estado_obsoleto = job["seq"] < self._latest_seq

            if estado_obsoleto and job["evento_tipo"] is None:
                return
            if estado_obsoleto and tentativa > 1:
                print(
                    f"[HA] [{job['origem']}] Retentativa {tentativa}/{job['max_tentativas']} "
                    "cancelada por transição mais recente.",
                    flush=True,
                )
                return

            pular_entidade = estado_obsoleto
            erro_entidade = None
            if not job["entidade_ok"] and not pular_entidade:
                payload_entidade = {
                    "state": job["estado"],
                    "attributes": {
                        "friendly_name": "Status Energia da Rua (RPi-Relé)",
                        "icon": (
                            "mdi:transmission-tower"
                            if job["estado"] == "online"
                            else "mdi:transmission-tower-off"
                        ),
                        "motivo": job["motivo"],
                        "ultima_atualizacao": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "estagio": job["estagio"],
                        "origem_atualizacao": job["origem"],
                        "intervalo_periodico_seg": intervalo_seg,
                    },
                }
                try:
                    r = requests.post(
                        f"{base_url}/api/states/{entity_id}",
                        headers=headers,
                        json=payload_entidade,
                        timeout=HA_HTTP_TIMEOUT_SEG,
                    )
                    if r.status_code in (200, 201):
                        job["entidade_ok"] = True
                        status_entidade_http = r.status_code
                    else:
                        erro_entidade = _resumir_erro_ha(r)
                except Exception as e:
                    erro_entidade = _resumir_erro_ha(e)

            erro_evento = None
            if job["evento_tipo"] and not job["evento_ok"]:
                payload_evento = {
                    "tipo": "queda" if job["evento_tipo"] == HA_EVENTO_QUEDA else "retorno",
                    "entity_id": entity_id,
                    "estado": job["estado"],
                    "estagio": job["estagio"],
                    "horario": job["horario_evento"],
                    "shutdown_acionado": bool(job["shutdown_acionado"]),
                    "motivo": job["motivo"],
                }
                if job["evento_tipo"] == HA_EVENTO_RETORNO:
                    payload_evento["duracao_queda_seg"] = job["duracao_queda_seg"]
                try:
                    r = requests.post(
                        f"{base_url}/api/events/{job['evento_tipo']}",
                        headers=headers,
                        json=payload_evento,
                        timeout=HA_HTTP_TIMEOUT_SEG,
                    )
                    if r.status_code in (200, 201):
                        job["evento_ok"] = True
                        status_evento_http = r.status_code
                    else:
                        erro_evento = _resumir_erro_ha(r)
                except Exception as e:
                    erro_evento = _resumir_erro_ha(e)

            agora_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            sucesso_completo = (job["entidade_ok"] or pular_entidade) and job["evento_ok"]
            if sucesso_completo:
                with self._cond:
                    if self._intervalo_seg > 0:
                        self._proximo_periodico_mono = time.monotonic() + self._intervalo_seg

                if job["evento_tipo"]:
                    resumo = f"Entidade + evento {job['evento_tipo']} enviados ({job['origem']})"
                else:
                    resumo = f"Entidade atualizada ({job['origem']} · HTTP {status_entidade_http or 200})"

                if tentativa > 1:
                    print(
                        f"[HA] [{job['origem']}] Reenvio concluído na tentativa "
                        f"{tentativa}/{job['max_tentativas']}: {resumo}",
                        flush=True,
                    )
                else:
                    extra_evento = (
                        f" | Evento {job['evento_tipo']} -> HTTP {status_evento_http or 200}"
                        if job["evento_tipo"]
                        else ""
                    )
                    print(
                        f"[HA] [{job['origem']}] Entidade {entity_id} -> '{job['estado']}' "
                        f"(estagio={job['estagio']}, HTTP {status_entidade_http or 200}){extra_evento}",
                        flush=True,
                    )

                _gravar_status_ha_tmpfs(
                    {
                        "atualizado_em": agora_str,
                        "ultimo_envio_em": agora_str,
                        "ultimo_resultado": "sucesso",
                        "ultimo_resumo": resumo,
                        "ultimo_estado": job["estado"],
                        "ultimo_estagio": job["estagio"],
                        "ultima_origem": job["origem"],
                        "tentativas": tentativa,
                    }
                )
                return

            if job["entidade_ok"] and erro_evento:
                resumo_erro = (
                    f"Falha parcial: entidade atualizada, mas evento {job['evento_tipo']} "
                    f"falhou ({erro_evento})"
                )
            elif job["evento_ok"] and job["evento_tipo"] and erro_entidade:
                resumo_erro = (
                    f"Falha parcial: evento {job['evento_tipo']} enviado, mas entidade "
                    f"falhou ({erro_entidade})"
                )
            elif erro_entidade and erro_evento:
                resumo_erro = f"Entidade: {erro_entidade} | Evento: {erro_evento}"
            else:
                resumo_erro = (
                    erro_entidade
                    or erro_evento
                    or "Falha desconhecida ao comunicar com o Home Assistant"
                )

            if tentativa < job["max_tentativas"]:
                espera = HA_RETRY_BACKOFFS_SEG[min(tentativa - 1, len(HA_RETRY_BACKOFFS_SEG) - 1)]
                print(
                    f"[HA] [{job['origem']}] Falha na tentativa {tentativa}/{job['max_tentativas']}: "
                    f"{resumo_erro}. Nova tentativa em {espera}s...",
                    flush=True,
                )
                with self._cond:
                    self._cond.wait_for(
                        lambda: self._parar or job["seq"] < self._latest_seq,
                        timeout=espera,
                    )
            else:
                print(
                    f"[HA] [{job['origem']}] Falha definitiva após {tentativa} tentativa(s): "
                    f"{resumo_erro}",
                    flush=True,
                )
                with self._cond:
                    if self._intervalo_seg > 0 and (
                        job["origem"] == "periodico"
                        or self._proximo_periodico_mono <= time.monotonic()
                    ):
                        self._proximo_periodico_mono = time.monotonic() + self._intervalo_seg

                _gravar_status_ha_tmpfs(
                    {
                        "atualizado_em": agora_str,
                        "ultimo_envio_em": agora_str,
                        "ultimo_resultado": "erro",
                        "ultimo_resumo": resumo_erro,
                        "ultimo_estado": job["estado"],
                        "ultimo_estagio": job["estagio"],
                        "ultima_origem": job["origem"],
                        "tentativas": tentativa,
                    }
                )
                return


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


def _tratar_queda_energia(
    cfg: dict,
    ser,
    notificador: NotificadorHA,
    origem: str,
    origem_inicial: bool = False,
    queda_iniciada_em: float | None = None,
) -> tuple[str, bool]:
    """Executa a contagem de tolerância à queda e o shutdown seguro se não houver retorno."""
    delay_queda = int(cfg["delay_queda_seg"])
    if origem_inicial:
        notificador.publicar(
            "offline",
            "queda_em_tolerancia",
            "inicializacao",
            f"{origem} (aguardando {delay_queda}s)",
        )
    else:
        notificador.publicar(
            "offline",
            "queda_em_tolerancia",
            "queda",
            f"{origem} (aguardando {delay_queda}s)",
            evento_tipo=HA_EVENTO_QUEDA,
            shutdown_acionado=False,
        )
    print(f"[ALERTA] {origem}. Aguardando {delay_queda}s...", flush=True)

    inicio = time.time()

    while (time.time() - inicio) < delay_queda:
        _sd_notify("WATCHDOG=1")
        check = ser.readline().decode("utf-8", errors="ignore").strip()
        if check == "EVENTO:RETORNO":
            print("[INFO] Energia voltou antes do limite. Shutdown cancelado.", flush=True)
            duracao = (
                max(0, round(time.time() - queda_iniciada_em))
                if queda_iniciada_em is not None
                else None
            )
            notificador.publicar(
                "online",
                "energia_normal",
                "retorno",
                "Energia restabelecida antes do shutdown",
                evento_tipo=HA_EVENTO_RETORNO,
                shutdown_acionado=False,
                duracao_queda_seg=duracao,
            )
            return ("online", False)

    notificador.publicar(
        "desligando_servidor",
        "desligamento_acionado",
        "mudanca_estagio",
        "Limite de queda atingido; iniciando shutdown do servidor",
    )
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

    notificador.publicar(
        "offline",
        "servidor_desligado",
        "mudanca_estagio",
        "Sequência de shutdown concluída; aguardando retorno da energia",
    )
    return ("offline", True)


def main():
    _sd_notify("READY=1")
    print("[SISTEMA] Monitor de energia iniciado.", flush=True)
    notificador: NotificadorHA | None = None

    try:
        while True:
            _sd_notify("WATCHDOG=1")
            try:
                cfg = carregar_config()
                if notificador is None:
                    notificador = NotificadorHA(cfg)
                    notificador.iniciar()
                else:
                    notificador.atualizar_config(cfg)

                with serial.Serial(cfg["porta_serial"], int(cfg["baud_rate"]), timeout=1) as ser:
                    print(f"[SERIAL] Conectado em {cfg['porta_serial']}", flush=True)
                    ultimo_contato_arduino = time.time()
                    ultimo_log_heartbeat = time.time()
                    ultimo_estado = None
                    ping_serial_enviado = False
                    sincronizacao_inicial_enviada = False
                    queda_iniciada_em: float | None = None
                    shutdown_acionado_na_queda = False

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
                            continue

                        ultimo_contato_arduino = agora
                        ping_serial_enviado = False

                        if linha in ("HEARTBEAT:ONLINE", "HEARTBEAT:OFFLINE", "PONG"):
                            if linha != "PONG":
                                novo_estado = "online" if linha == "HEARTBEAT:ONLINE" else "offline"
                                ultimo_estado = novo_estado
                                if not sincronizacao_inicial_enviada:
                                    sincronizacao_inicial_enviada = True
                                    if novo_estado == "online":
                                        notificador.publicar(
                                            "online",
                                            "energia_normal",
                                            "inicializacao",
                                            "Sincronização inicial (energia presente)",
                                        )
                                    else:
                                        notificador.publicar(
                                            "offline",
                                            "queda_em_tolerancia",
                                            "inicializacao",
                                            "Sincronização inicial (sem energia da rua)",
                                        )
                            if (agora - ultimo_log_heartbeat) >= LOG_HEARTBEAT_SEG:
                                print(f"[HEARTBEAT] Arduino ativo ({ultimo_estado or 'desconhecido'})", flush=True)
                                ultimo_log_heartbeat = agora
                            continue

                        print(f"[ARDUINO] {linha}", flush=True)

                        if linha == "STATUS:ONLINE":
                            sincronizacao_inicial_enviada = True
                            ultimo_estado = "online"
                            queda_iniciada_em = None
                            shutdown_acionado_na_queda = False
                            notificador.publicar(
                                "online",
                                "inicializando",
                                "inicializacao",
                                "Inicialização com energia presente",
                            )
                            print("[BOOT] Arduino iniciou com energia presente. Validando rede...", flush=True)
                            aguardar_ping_e_estabilizar(cfg)
                            garantir_rele_ligado_pos_blackout(cfg)
                            notificador.publicar(
                                "online",
                                "energia_normal",
                                "mudanca_estagio",
                                "Inicialização / Retorno pós-blackout concluído",
                            )
                            ultimo_contato_arduino = time.time()

                        elif linha == "STATUS:OFFLINE":
                            sincronizacao_inicial_enviada = True
                            queda_iniciada_em = time.time()
                            ultimo_estado, shutdown_acionado_na_queda = _tratar_queda_energia(
                                cfg,
                                ser,
                                notificador,
                                "Arduino iniciou sem energia da rua",
                                origem_inicial=True,
                                queda_iniciada_em=queda_iniciada_em,
                            )
                            if ultimo_estado == "online":
                                queda_iniciada_em = None
                                shutdown_acionado_na_queda = False
                            ultimo_contato_arduino = time.time()

                        elif linha == "EVENTO:QUEDA":
                            sincronizacao_inicial_enviada = True
                            queda_iniciada_em = time.time()
                            ultimo_estado, shutdown_acionado_na_queda = _tratar_queda_energia(
                                cfg,
                                ser,
                                notificador,
                                "Queda de energia detectada",
                                origem_inicial=False,
                                queda_iniciada_em=queda_iniciada_em,
                            )
                            if ultimo_estado == "online":
                                queda_iniciada_em = None
                                shutdown_acionado_na_queda = False
                            ultimo_contato_arduino = time.time()

                        elif linha == "EVENTO:RETORNO":
                            sincronizacao_inicial_enviada = True
                            ultimo_estado = "online"
                            duracao = (
                                max(0, round(time.time() - queda_iniciada_em))
                                if queda_iniciada_em is not None
                                else None
                            )
                            notificador.publicar(
                                "online",
                                "aguardando_religamento",
                                "retorno",
                                "Energia retornou; iniciando sequência de religamento",
                                evento_tipo=HA_EVENTO_RETORNO,
                                shutdown_acionado=shutdown_acionado_na_queda,
                                duracao_queda_seg=duracao,
                            )
                            queda_iniciada_em = None
                            shutdown_acionado_na_queda = False
                            delay_ret = int(cfg["delay_retorno_seg"])
                            print(f"[INFO] Energia retornou. Aguardando {delay_ret}s para estabilizar...", flush=True)
                            _sleep_com_watchdog(delay_ret)

                            controlar_rele(cfg, False)
                            _sleep_com_watchdog(5)
                            controlar_rele(cfg, True)

                            aguardar_ping_e_estabilizar(cfg)
                            notificador.publicar(
                                "online",
                                "energia_normal",
                                "mudanca_estagio",
                                "Energia restabelecida e servidor religado",
                            )
                            ultimo_contato_arduino = time.time()

            except serial.SerialException as e:
                print(f"[ERRO SERIAL] {e}. Reconectando em 5s...", flush=True)
                _sleep_com_watchdog(5)
            except Exception as e:
                print(f"[ERRO INESPERADO] {e}. Reiniciando ciclo em 5s...", flush=True)
                traceback.print_exc()
                _sleep_com_watchdog(5)
    finally:
        if notificador is not None:
            notificador.parar()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
from __future__ import annotations

import io
import json
import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import time
import zipfile
from datetime import datetime
import requests
import tinytuya
from flask import Flask, render_template, request, jsonify, send_file

app = Flask(__name__)
CONFIG_PATH = os.environ.get("MONITOR_CONFIG_PATH", "/etc/monitor-energia/config.json")
DEFAULT_HA_STATUS_PATH = "/dev/shm/monitor-energia-ha-status.json"
FALLBACK_HA_STATUS_PATH = "/tmp/monitor-energia-ha-status.json"
HA_STATUS_PATH = os.environ.get("MONITOR_HA_STATUS_PATH", DEFAULT_HA_STATUS_PATH)
HA_INTERVALO_PADRAO_SEG = 60
HA_INTERVALO_MIN_SEG = 10
_DEFAULT_REPO_DIR = "/opt/sensor-energia"
if not os.path.isdir(os.path.join(_DEFAULT_REPO_DIR, ".git")):
    _LOCAL_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.isdir(os.path.join(_LOCAL_REPO, ".git")):
        _DEFAULT_REPO_DIR = _LOCAL_REPO
REPO_DIR = os.environ.get("SENSOR_REPO_DIR", _DEFAULT_REPO_DIR)
_UPDATE_CACHE = {"ts": 0.0, "data": None}
UPDATE_CACHE_TTL = 300
APP_INSTANCE_ID = f"{os.getpid()}-{int(time.time() * 1000)}"
UPDATE_LOG_PATH = os.environ.get("MONITOR_UPDATE_LOG_PATH", "/tmp/monitor-energia-update.log")

INO_TEMPLATE = """// Gerado automaticamente pelo Painel Web Monitor Energia
#include <string.h>

const int PINO_SENSOR = {pino_sensor};
const unsigned long DEBOUNCE_MS = {debounce_ms};
const unsigned long AMOSTRAGEM_MS = 25;
const unsigned long HEARTBEAT_MS = 30000;
const int ESTADO_ONLINE = {estado_online};

int estadoEstavel = {estado_online};
int ultimaLeitura = {estado_online};
unsigned long ultimoTempoMudanca = 0;
unsigned long ultimoHeartbeat = 0;
unsigned long ultimaAmostragem = 0;

char cmdBuffer[24];
byte cmdIdx = 0;

void processarSerial() {{
  while (Serial.available() > 0) {{
    char c = (char)Serial.read();
    if (c == '\\n' || c == '\\r') {{
      if (cmdIdx > 0) {{
        cmdBuffer[cmdIdx] = '\\0';
        if (strcmp(cmdBuffer, "PING") == 0) {{
          Serial.println("PONG");
        }} else if (strcmp(cmdBuffer, "STATUS?") == 0) {{
          Serial.println(estadoEstavel == ESTADO_ONLINE ? "STATUS:ONLINE" : "STATUS:OFFLINE");
        }}
        cmdIdx = 0;
      }}
    }} else if (cmdIdx < (sizeof(cmdBuffer) - 1)) {{
      cmdBuffer[cmdIdx++] = c;
    }} else {{
      cmdIdx = 0;
    }}
  }}
}}

void setup() {{
  Serial.begin({baud_rate});
  pinMode(PINO_SENSOR, {pin_mode});
  delay(2000);
  estadoEstavel = digitalRead(PINO_SENSOR);
  ultimaLeitura = estadoEstavel;
  unsigned long agora = millis();
  ultimoTempoMudanca = agora;
  ultimoHeartbeat = agora;
  ultimaAmostragem = agora;
  Serial.println(estadoEstavel == ESTADO_ONLINE ? "STATUS:ONLINE" : "STATUS:OFFLINE");
}}

void loop() {{
  processarSerial();

  unsigned long agora = millis();

  if ((agora - ultimaAmostragem) >= AMOSTRAGEM_MS) {{
    ultimaAmostragem = agora;
    int leituraAtual = digitalRead(PINO_SENSOR);

    if (leituraAtual != ultimaLeitura) {{
      ultimoTempoMudanca = agora;
      ultimaLeitura = leituraAtual;
    }}

    if ((agora - ultimoTempoMudanca) >= DEBOUNCE_MS) {{
      if (leituraAtual != estadoEstavel) {{
        estadoEstavel = leituraAtual;
        ultimoHeartbeat = agora;
        if (estadoEstavel == ESTADO_ONLINE) {{
          Serial.println("EVENTO:RETORNO");
        }} else {{
          Serial.println("EVENTO:QUEDA");
        }}
      }}
    }}
  }}

  if ((agora - ultimoHeartbeat) >= HEARTBEAT_MS) {{
    ultimoHeartbeat = agora;
    Serial.println(estadoEstavel == ESTADO_ONLINE ? "HEARTBEAT:ONLINE" : "HEARTBEAT:OFFLINE");
  }}
}}
"""


def ler_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def salvar_config(data):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _validar_intervalo_ha(valor) -> tuple[int | None, str | None]:
    msg_erro = (
        "Intervalo de envio periódico ao Home Assistant inválido: "
        "informe 0 para desativar ou um número inteiro a partir de 10 segundos."
    )
    if valor is None or isinstance(valor, bool):
        return None, msg_erro

    if isinstance(valor, int):
        n = valor
    elif isinstance(valor, str):
        s = valor.strip()
        if not s or not re.fullmatch(r"-?\d+", s):
            return None, msg_erro
        n = int(s)
    else:
        return None, msg_erro

    if n == 0 or n >= HA_INTERVALO_MIN_SEG:
        return n, None
    return None, msg_erro


def _normalizar_config_ha(cfg: dict) -> dict:
    py = dict(cfg.get("python", {}))
    if "ha_intervalo_envio_seg" not in py or py.get("ha_intervalo_envio_seg") is None:
        py["ha_intervalo_envio_seg"] = HA_INTERVALO_PADRAO_SEG
    return {**cfg, "python": py}


def _ler_snapshot_ha_tmpfs() -> dict | None:
    caminhos = [HA_STATUS_PATH]
    if FALLBACK_HA_STATUS_PATH not in caminhos:
        caminhos.append(FALLBACK_HA_STATUS_PATH)

    for caminho in caminhos:
        if not os.path.isfile(caminho):
            continue
        try:
            with open(caminho, "r", encoding="utf-8") as f:
                dados = json.load(f)
            if isinstance(dados, dict):
                return dados
        except (OSError, ValueError):
            return None
    return None


def _obter_status_ha() -> dict:
    try:
        py = ler_config().get("python", {})
    except Exception:
        py = {}

    habilitado = bool(py.get("ha_habilitado", False))
    ha_url = str(py.get("ha_url") or "").strip()
    ha_token = str(py.get("ha_token") or "").strip()
    ha_entity_id = str(py.get("ha_entity_id") or "").strip()
    intervalo, erro = _validar_intervalo_ha(
        py.get("ha_intervalo_envio_seg", HA_INTERVALO_PADRAO_SEG)
    )
    intervalo_seg = intervalo if erro is None else HA_INTERVALO_PADRAO_SEG
    dados_ok = bool(ha_url and ha_token and ha_entity_id)
    configurado = habilitado and dados_ok

    base = {
        "configurado": configurado,
        "habilitado": habilitado,
        "entity_id": ha_entity_id,
        "intervalo_periodico_seg": intervalo_seg,
        "ultimo_envio_em": None,
        "ultimo_resultado": "pendente",
        "ultimo_resumo": "Nenhum envio registrado ainda.",
        "ultimo_estado": None,
        "ultimo_estagio": None,
        "ultima_origem": None,
        "tentativas": 0,
    }

    if not habilitado:
        base["ultimo_resultado"] = "desativado"
        base["ultimo_resumo"] = "Integração com Home Assistant desativada nas configurações."
        return base

    if not dados_ok:
        base["ultimo_resultado"] = "nao_configurado"
        base["ultimo_resumo"] = (
            "Integração não configurada (preencha URL, Entidade e Token do Home Assistant)."
        )
        return base

    snap = _ler_snapshot_ha_tmpfs()
    if snap and snap.get("ultimo_envio_em"):
        base["ultimo_envio_em"] = snap.get("ultimo_envio_em")
        if snap.get("ultimo_resultado") in ("sucesso", "erro", "pendente"):
            base["ultimo_resultado"] = snap["ultimo_resultado"]
        if snap.get("ultimo_resumo") is not None:
            base["ultimo_resumo"] = str(snap["ultimo_resumo"])
        base["ultimo_estado"] = snap.get("ultimo_estado")
        base["ultimo_estagio"] = snap.get("ultimo_estagio")
        base["ultima_origem"] = snap.get("ultima_origem")
        try:
            base["tentativas"] = int(snap.get("tentativas") or 0)
        except (TypeError, ValueError):
            base["tentativas"] = 0

    return base


def sincronizar_ino_para_config(codigo_ino: str, cfg: dict) -> list:
    """Extrai constantes conhecidas de um .ino enviado manualmente e atualiza o config.json."""
    alterados = []

    m_pino = re.search(r"PINO_SENSOR\s*=\s*(\d+)", codigo_ino)
    if m_pino:
        cfg["arduino"]["pino_sensor"] = int(m_pino.group(1))
        alterados.append(f"pino_sensor={m_pino.group(1)}")

    m_deb = re.search(r"DEBOUNCE_MS\s*=\s*(\d+)", codigo_ino)
    if m_deb:
        cfg["arduino"]["debounce_ms"] = int(m_deb.group(1))
        alterados.append(f"debounce_ms={m_deb.group(1)}")

    m_baud = re.search(r"Serial\.begin\s*\(\s*(\d+)\s*\)", codigo_ino)
    if m_baud:
        cfg["python"]["baud_rate"] = int(m_baud.group(1))
        alterados.append(f"baud_rate={m_baud.group(1)}")

    m_est = re.search(r"ESTADO_ONLINE\s*=\s*(HIGH|LOW)", codigo_ino)
    if m_est:
        cfg["arduino"]["energia_ativa_em_high"] = (m_est.group(1) == "HIGH")
        alterados.append(f"energia_ativa_em_high={m_est.group(1) == 'HIGH'}")

    if re.search(r"pinMode\s*\([^,]+,\s*INPUT_PULLUP\s*\)", codigo_ino):
        cfg["arduino"]["usar_pullup"] = True
        alterados.append("usar_pullup=True")
    elif re.search(r"pinMode\s*\([^,]+,\s*INPUT\s*\)", codigo_ino):
        cfg["arduino"]["usar_pullup"] = False
        alterados.append("usar_pullup=False")

    return alterados


def _systemctl_cmd(*args):
    base = ["systemctl"] if os.geteuid() == 0 else ["sudo", "-n", "systemctl"]
    return base + list(args)


def compilar_e_gravar_arduino(fqbn: str, porta: str, sketch_dir: str):
    prefixo_ctl = "" if os.geteuid() == 0 else "sudo -n "
    cmd = [
        "bash", "-c",
        f"{prefixo_ctl}systemctl stop monitor-energia.service && "
        f"arduino-cli compile --fqbn {shlex.quote(fqbn)} {shlex.quote(sketch_dir)} && "
        f"arduino-cli upload -p {shlex.quote(porta)} --fqbn {shlex.quote(fqbn)} {shlex.quote(sketch_dir)} && "
        f"{prefixo_ctl}systemctl start monitor-energia.service"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    subprocess.run(_systemctl_cmd("start", "monitor-energia.service"), check=False)
    return res


ABAS_VALIDAS = {"home", "ssh", "tempo", "tuya", "ha", "arduino", "terminal", "backup", "updates"}


@app.route("/")
@app.route("/<aba>")
def index(aba="home"):
    if aba not in ABAS_VALIDAS:
        return jsonify({"ok": False, "mensagem": "Página não encontrada."}), 404
    return render_template("index.html", aba_inicial=aba)


@app.route("/api/config", methods=["GET"])
def get_config():
    return jsonify(_normalizar_config_ha(ler_config()))


@app.route("/api/config", methods=["POST"])
def update_config():
    antiga = ler_config()
    nova = request.get_json(silent=True)
    if (
        not isinstance(nova, dict)
        or not isinstance(nova.get("python"), dict)
        or not isinstance(nova.get("arduino"), dict)
    ):
        return jsonify({"ok": False, "mensagem": "Payload de configuração inválido."}), 400

    if "ha_intervalo_envio_seg" in nova["python"]:
        intervalo_valido, erro_intervalo = _validar_intervalo_ha(
            nova["python"]["ha_intervalo_envio_seg"]
        )
        if erro_intervalo:
            return jsonify({"ok": False, "mensagem": erro_intervalo}), 400
        nova["python"]["ha_intervalo_envio_seg"] = intervalo_valido
    else:
        nova["python"]["ha_intervalo_envio_seg"] = antiga.get("python", {}).get(
            "ha_intervalo_envio_seg", HA_INTERVALO_PADRAO_SEG
        )

    arduino_mudou = (
        antiga["arduino"] != nova["arduino"]
        or antiga["python"]["baud_rate"] != nova["python"]["baud_rate"]
        or antiga["python"]["porta_serial"] != nova["python"]["porta_serial"]
    )
    python_mudou = antiga["python"] != nova["python"]

    salvar_config(nova)
    logs_execucao = []

    if arduino_mudou:
        ard = nova["arduino"]
        py = nova["python"]
        sketch_dir = ard["sketch_dir"]
        os.makedirs(sketch_dir, exist_ok=True)
        ino_path = os.path.join(sketch_dir, os.path.basename(sketch_dir) + ".ino")

        codigo_ino = INO_TEMPLATE.format(
            pino_sensor=int(ard["pino_sensor"]),
            debounce_ms=int(ard["debounce_ms"]),
            estado_online="HIGH" if ard["energia_ativa_em_high"] else "LOW",
            baud_rate=int(py["baud_rate"]),
            pin_mode="INPUT_PULLUP" if ard["usar_pullup"] else "INPUT"
        )
        with open(ino_path, "w", encoding="utf-8") as f:
            f.write(codigo_ino)

        logs_execucao.append(f"Arquivo .ino gerado em {ino_path}. Compilando e gravando via USB...")
        res = compilar_e_gravar_arduino(ard["fqbn"], py["porta_serial"], sketch_dir)

        if res.returncode != 0:
            return jsonify({
                "ok": False,
                "mensagem": "Falha ao gravar Arduino!",
                "detalhes": res.stdout + "\n" + res.stderr
            }), 500
        logs_execucao.append(res.stdout.strip())

    elif python_mudou:
        if shutil.which("systemctl"):
            logs_execucao.append("Variáveis do Python alteradas. Reiniciando monitor-energia.service...")
            res = subprocess.run(_systemctl_cmd("restart", "monitor-energia.service"), capture_output=True, text=True)
            if res.returncode != 0:
                return jsonify({"ok": False, "mensagem": "Erro ao reiniciar serviço", "detalhes": res.stderr}), 500
            logs_execucao.append("Serviço reiniciado com sucesso.")
        else:
            logs_execucao.append("Configurações salvas (systemctl indisponível neste ambiente local).")
    else:
        logs_execucao.append("Nenhuma alteração detectada.")

    return jsonify({
        "ok": True,
        "mensagem": "Configurações aplicadas com sucesso!",
        "detalhes": "\n".join(logs_execucao)
    })


@app.route("/api/upload-ino", methods=["POST"])
def upload_ino():
    if "arquivo_ino" not in request.files:
        return jsonify({"ok": False, "mensagem": "Nenhum arquivo enviado."}), 400

    arquivo = request.files["arquivo_ino"]
    if not arquivo.filename or not arquivo.filename.lower().endswith(".ino"):
        return jsonify({"ok": False, "mensagem": "Envie um arquivo válido com extensão .ino"}), 400

    cfg = ler_config()
    ard = cfg["arduino"]
    py = cfg["python"]
    sketch_dir = ard["sketch_dir"]
    os.makedirs(sketch_dir, exist_ok=True)
    ino_destino = os.path.join(sketch_dir, os.path.basename(sketch_dir) + ".ino")

    if os.path.exists(ino_destino):
        shutil.copy2(ino_destino, ino_destino + ".bak")

    arquivo.save(ino_destino)

    with open(ino_destino, "r", encoding="utf-8", errors="ignore") as f:
        conteudo_ino = f.read()

    sincronizados = sincronizar_ino_para_config(conteudo_ino, cfg)
    salvar_config(cfg)

    res = compilar_e_gravar_arduino(ard["fqbn"], py["porta_serial"], sketch_dir)
    if res.returncode != 0:
        return jsonify({
            "ok": False,
            "mensagem": f"Erro ao compilar/gravar {arquivo.filename} (backup anterior salvo em .ino.bak).",
            "detalhes": (res.stdout + "\n" + res.stderr).strip()
        }), 500

    info_sync = f"Campos sincronizados no painel: {', '.join(sincronizados)}" if sincronizados else "Nenhum parâmetro padrão alterado."
    return jsonify({
        "ok": True,
        "mensagem": f"Firmware '{arquivo.filename}' compilado e gravado com sucesso!",
        "detalhes": f"{info_sync}\n\n{res.stdout.strip()}"
    })


@app.route("/api/download-ino", methods=["GET"])
def download_ino():
    cfg = ler_config()
    sketch_dir = cfg["arduino"]["sketch_dir"]
    nome_arquivo = os.path.basename(sketch_dir) + ".ino"
    ino_path = os.path.join(sketch_dir, nome_arquivo)
    if not os.path.exists(ino_path):
        return jsonify({"ok": False, "mensagem": f"Arquivo {ino_path} ainda não existe."}), 404
    return send_file(
        ino_path,
        mimetype="text/plain",
        as_attachment=True,
        download_name=nome_arquivo
    )

@app.route("/api/backup", methods=["GET"])
def gerar_backup():
    cfg = ler_config()
    sketch_dir = cfg["arduino"]["sketch_dir"]

    alvos = [
        "/etc/monitor-energia/config.json",
        "/usr/local/bin/monitor_energia.py",
        "/usr/local/bin/atualiza_arduino.sh",
        "/usr/local/bin/update-ui.sh",
        "/etc/systemd/system/monitor-energia.service",
        "/etc/systemd/system/monitor-energia-ui.service",
        "/etc/systemd/system/monitor-energia-terminal.service",
        "/opt/monitor-energia-ui",
        sketch_dir,
    ]

    buffer_zip = io.BytesIO()
    with zipfile.ZipFile(buffer_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for caminho in alvos:
            if not os.path.exists(caminho):
                continue
            if os.path.isfile(caminho):
                zf.write(caminho, arcname=caminho.lstrip("/"))
            elif os.path.isdir(caminho):
                for raiz, _, arquivos in os.walk(caminho):
                    if "__pycache__" in raiz:
                        continue
                    for nome in arquivos:
                        completo = os.path.join(raiz, nome)
                        zf.write(completo, arcname=completo.lstrip("/"))

    buffer_zip.seek(0)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return send_file(
        buffer_zip,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"backup-monitor-energia-{timestamp}.zip"
    )


@app.route("/api/restaurar-backup", methods=["POST"])
def restaurar_backup():
    if "arquivo_zip" not in request.files:
        return jsonify({"ok": False, "mensagem": "Nenhum arquivo .zip enviado."}), 400
    f = request.files["arquivo_zip"]
    if not f.filename.endswith(".zip"):
        return jsonify({"ok": False, "mensagem": "Envie um arquivo com extensão .zip."}), 400

    apenas_config = request.form.get("apenas_config", "1") == "1"
    prefixos_permitidos = (
        "etc/monitor-energia/",
        "usr/local/bin/",
        "etc/systemd/system/",
        "opt/monitor-energia-ui/",
        "home/",
    )

    restaurados = []
    ignorados = []
    ui_alterada = False

    try:
        raw_bytes = io.BytesIO(f.read())
        with zipfile.ZipFile(raw_bytes, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = info.filename.lstrip("/")
                norm = os.path.normpath(rel)
                if norm.startswith("..") or "\\" in rel or not norm.startswith(prefixos_permitidos):
                    ignorados.append(rel)
                    continue

                if apenas_config and not (
                    norm == "etc/monitor-energia/config.json" or norm.endswith(".ino")
                ):
                    continue

                destino = "/" + norm
                if norm == "etc/monitor-energia/config.json":
                    json.loads(zf.read(info).decode("utf-8"))

                os.makedirs(os.path.dirname(destino), exist_ok=True)
                with open(destino, "wb") as out:
                    out.write(zf.read(info))

                if destino.endswith((".py", ".sh")):
                    os.chmod(destino, 0o755)
                if norm.startswith("opt/monitor-energia-ui/") or norm == "etc/systemd/system/monitor-energia-ui.service":
                    ui_alterada = True
                restaurados.append(destino)
    except Exception as e:
        return jsonify({"ok": False, "mensagem": f"Erro ao processar arquivo .zip: {e}"}), 400

    if not restaurados:
        return jsonify({
            "ok": False,
            "mensagem": "Nenhum arquivo compatível encontrado no backup para restaurar."
        }), 400

    if shutil.which("systemctl"):
        subprocess.run(_systemctl_cmd("daemon-reload"), check=False)
        subprocess.run(_systemctl_cmd("restart", "monitor-energia.service"), check=False)
        if ui_alterada:
            restart_cmd = " ".join(shlex.quote(c) for c in _systemctl_cmd("restart", "monitor-energia-ui.service"))
            subprocess.Popen(
                ["bash", "-c", f"sleep 1 && {restart_cmd}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )

    detalhes = "Arquivos restaurados:\n- " + "\n- ".join(restaurados)
    if ignorados:
        detalhes += "\n\nIgnorados por segurança:\n- " + "\n- ".join(ignorados)
    return jsonify({
        "ok": True,
        "ui_reiniciando": ui_alterada,
        "mensagem": f"Backup restaurado com sucesso ({len(restaurados)} arquivo(s))!",
        "detalhes": detalhes,
    })


@app.route("/api/status", methods=["GET"])
def status():
    ha_status = _obter_status_ha()
    try:
        svc = subprocess.run(["systemctl", "is-active", "monitor-energia.service"], capture_output=True, text=True)
        logs = subprocess.run(["journalctl", "-u", "monitor-energia.service", "-n", "25", "--no-pager"], capture_output=True, text=True)
        texto_logs = logs.stdout.strip() or logs.stderr.strip() or "Nenhum log registrado ainda para monitor-energia.service."
        return jsonify({
            "service_status": svc.stdout.strip() or "inactive",
            "logs": texto_logs,
            "ha_status": ha_status,
            "ui_instance_id": APP_INSTANCE_ID,
        })
    except FileNotFoundError:
        return jsonify({
            "service_status": "local-dev",
            "logs": "[Modo local] systemctl/journalctl não disponíveis neste ambiente.",
            "ha_status": ha_status,
            "ui_instance_id": APP_INSTANCE_ID,
        })


SSH_DIR = os.environ.get("MONITOR_SSH_DIR", os.path.expanduser("~/.ssh"))


def _buscar_chave_ssh():
    for nome in ("id_ed25519.pub", "id_rsa.pub", "id_ecdsa.pub"):
        pub_path = os.path.join(SSH_DIR, nome)
        priv_path = pub_path[:-4]
        if os.path.isfile(pub_path) and os.path.isfile(priv_path):
            with open(pub_path, "r", encoding="utf-8") as f:
                return pub_path, f.read().strip()
    return None, ""


def _garantir_chave_ssh():
    pub_path, pub_key = _buscar_chave_ssh()
    if pub_path and pub_key:
        return pub_path, pub_key, False

    os.makedirs(SSH_DIR, mode=0o700, exist_ok=True)
    os.chmod(SSH_DIR, 0o700)
    priv_path = os.path.join(SSH_DIR, "id_ed25519")
    pub_path = priv_path + ".pub"
    res = subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", priv_path, "-N", "", "-q"],
        capture_output=True, text=True
    )
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or "Falha ao gerar chave SSH").strip())
    with open(pub_path, "r", encoding="utf-8") as f:
        return pub_path, f.read().strip(), True


def _instalar_chave_via_pty(alvo: str, pub_key: str, password: str):
    q_key = shlex.quote(pub_key)
    remote_cmd = (
        f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
        f"(grep -qxF {q_key} ~/.ssh/authorized_keys 2>/dev/null || echo {q_key} >> ~/.ssh/authorized_keys) && "
        f"chmod 600 ~/.ssh/authorized_keys"
    )
    cmd = [
        "ssh", "-o", "StrictHostKeyChecking=no",
        "-o", "PubkeyAuthentication=no",
        "-o", "NumberOfPasswordPrompts=1",
        "-o", "ConnectTimeout=8",
        alvo, remote_cmd,
    ]
    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        cmd, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd, close_fds=True
    )
    os.close(slave_fd)

    saida = bytearray()
    senha_enviada = False
    deadline = time.time() + 15

    try:
        while time.time() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.3)
            if rlist:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                saida.extend(chunk)
                if not senha_enviada and b"password:" in saida.lower():
                    os.write(master_fd, (password + "\n").encode("utf-8"))
                    senha_enviada = True
            elif proc.poll() is not None:
                break
        rc = proc.wait(timeout=5)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
    return rc, saida.decode("utf-8", errors="replace").strip()


@app.route("/api/ssh-key", methods=["GET", "POST"])
def ssh_key():
    try:
        if request.method == "POST":
            pub_path, pub_key, gerada = _garantir_chave_ssh()
            return jsonify({
                "ok": True,
                "exists": True,
                "gerada": gerada,
                "key_path": pub_path,
                "public_key": pub_key,
            })
        pub_path, pub_key = _buscar_chave_ssh()
        return jsonify({
            "ok": True,
            "exists": bool(pub_path and pub_key),
            "key_path": pub_path or "",
            "public_key": pub_key,
        })
    except Exception as e:
        return jsonify({"ok": False, "exists": False, "erro": str(e)}), 500


@app.route("/api/instalar-ssh", methods=["POST"])
def instalar_ssh():
    body = request.get_json(silent=True) or {}
    py = ler_config()["python"]
    ip = (body.get("proxmox_ip") or py.get("proxmox_ip") or "").strip()
    user = (body.get("proxmox_user") or py.get("proxmox_user") or "").strip()
    password = body.get("password") or ""

    if not ip or not user:
        return jsonify({"ok": False, "saida": "Informe o IP e o usuário SSH do servidor alvo."}), 400
    if not password:
        return jsonify({"ok": False, "saida": "Informe a senha SSH do servidor alvo para enviar a chave."}), 400

    try:
        pub_path, pub_key, gerada = _garantir_chave_ssh()
    except Exception as e:
        return jsonify({"ok": False, "saida": f"Erro ao preparar chave SSH: {e}"}), 500

    alvo = f"{user}@{ip}"
    rc, saida_pty = _instalar_chave_via_pty(alvo, pub_key, password)
    if rc != 0:
        return jsonify({
            "ok": False,
            "key_path": pub_path,
            "public_key": pub_key,
            "gerada": gerada,
            "saida": f"Falha ao enviar chave para {alvo} (código {rc}).\n{saida_pty}",
        })

    teste = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=5", alvo, "hostname && uptime"],
        capture_output=True, text=True
    )
    msg_chave = "Nova chave Ed25519 gerada" if gerada else f"Chave existente reutilizada ({os.path.basename(pub_path)})"
    if teste.returncode == 0:
        return jsonify({
            "ok": True,
            "key_path": pub_path,
            "public_key": pub_key,
            "gerada": gerada,
            "saida": f"{msg_chave} e instalada em {alvo}!\nValidação sem senha:\n{teste.stdout.strip()}",
        })
    return jsonify({
        "ok": False,
        "key_path": pub_path,
        "public_key": pub_key,
        "gerada": gerada,
        "saida": f"{msg_chave} e enviada, mas a validação sem senha falhou:\n{(teste.stdout + teste.stderr).strip()}",
    })


@app.route("/api/testar-ssh", methods=["POST"])
def testar_ssh():
    py = ler_config()["python"]
    alvo = f"{py['proxmox_user']}@{py['proxmox_ip']}"
    cmd = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=4", alvo, "hostname && uptime"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return jsonify({
        "ok": res.returncode == 0,
        "saida": (res.stdout + res.stderr).strip()
    })


@app.route("/api/testar-rele", methods=["POST"])
def testar_rele():
    py = ler_config()["python"]
    try:
        d = tinytuya.OutletDevice(py["tuya_device_id"], py["tuya_ip"], py["tuya_local_key"])
        d.set_version(float(py["tuya_version"]))
        d.set_socketTimeout(5)
        st = d.status()
        return jsonify({"ok": True, "saida": f"Conectado com sucesso! Status atual: {st}"})
    except Exception as e:
        return jsonify({"ok": False, "saida": str(e)})


@app.route("/api/testar-ha", methods=["POST"])
def testar_ha():
    py = ler_config()["python"]
    if not py.get("ha_url") or not py.get("ha_token"):
        return jsonify({"ok": False, "saida": "URL ou Token do Home Assistant não preenchidos."})
    try:
        url = f"{py['ha_url'].rstrip('/')}/api/states/{py['ha_entity_id']}"
        headers = {"Authorization": f"Bearer {py['ha_token']}"}
        r = requests.get(url, headers=headers, timeout=5)
        return jsonify({
            "ok": r.status_code in (200, 201),
            "saida": f"HTTP {r.status_code} | Resposta: {r.text[:300]}"
        })
    except Exception as e:
        return jsonify({"ok": False, "saida": str(e)})


INSTALLED_VERSIONS_PATH = os.environ.get(
    "MONITOR_VERSIONS_PATH",
    os.path.join(os.path.dirname(CONFIG_PATH), "installed_versions.json"),
)
DEFAULT_VERSIONS = {"ui": "1.0.0", "daemon": "1.0.0", "arduino": "1.0.0", "scripts": "1.0.0"}


def _ler_versoes_locais():
    for path in (INSTALLED_VERSIONS_PATH, os.path.join(REPO_DIR, "versions.json")):
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return {k: str(data.get(k, DEFAULT_VERSIONS[k])) for k in DEFAULT_VERSIONS}
            except Exception:
                pass
    return dict(DEFAULT_VERSIONS)


def _registrar_versao_local(comp: str):
    repo_versions_path = os.path.join(REPO_DIR, "versions.json")
    if not os.path.isfile(repo_versions_path):
        return
    try:
        with open(repo_versions_path, "r", encoding="utf-8") as f:
            repo_v = json.load(f)
        atuais = _ler_versoes_locais()
        if comp in repo_v:
            atuais[comp] = str(repo_v[comp])
        os.makedirs(os.path.dirname(INSTALLED_VERSIONS_PATH), exist_ok=True)
        with open(INSTALLED_VERSIONS_PATH, "w", encoding="utf-8") as f:
            json.dump(atuais, f, indent=2)
    except Exception:
        pass


@app.route("/api/check-update", methods=["GET"])
def check_update():
    force = request.args.get("force") == "1"
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and (now - _UPDATE_CACHE["ts"]) < UPDATE_CACHE_TTL:
        return jsonify(_UPDATE_CACHE["data"])

    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        return jsonify({"ok": False, "update_available": False, "erro": f"Repositório git não encontrado em {REPO_DIR}"})

    try:
        git_base = ["git", "-c", f"safe.directory={REPO_DIR}", "-C", REPO_DIR]
        local_res = subprocess.run(
            git_base + ["rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5
        )
        remote_res = subprocess.run(
            git_base + ["ls-remote", "origin", "refs/heads/main"],
            capture_output=True, text=True, timeout=8
        )
        if local_res.returncode != 0 or remote_res.returncode != 0:
            erro = (local_res.stderr or remote_res.stderr).strip() or "Falha ao consultar GitHub."
            return jsonify({"ok": False, "update_available": False, "erro": erro})

        local_commit = local_res.stdout.strip()
        remote_line = remote_res.stdout.strip().split()
        remote_commit = remote_line[0][:len(local_commit)] if remote_line else ""
        if not remote_commit:
            return jsonify({"ok": False, "update_available": False, "erro": "Branch main não encontrada no remoto."})

        update_available = local_commit != remote_commit
        componentes = {"ui": False, "daemon": False, "arduino": False, "scripts": False}
        novos_commits = []
        versoes_locais = _ler_versoes_locais()
        versoes_remotas = dict(versoes_locais)

        try:
            rv = requests.get(
                f"https://raw.githubusercontent.com/leufrasiojunior/sensor-energia/main/versions.json?t={int(now)}",
                timeout=6
            )
            if rv.status_code == 200:
                rv_data = rv.json()
                for k in DEFAULT_VERSIONS:
                    if k in rv_data:
                        versoes_remotas[k] = str(rv_data[k])
                        if versoes_remotas[k] != versoes_locais[k]:
                            componentes[k] = True
                            update_available = True
        except Exception:
            pass

        if local_commit != remote_commit:
            obteve_diff = False
            try:
                comp_url = f"https://api.github.com/repos/leufrasiojunior/sensor-energia/compare/{local_commit}...{remote_commit}"
                r_comp = requests.get(comp_url, timeout=8)
                if r_comp.status_code == 200:
                    comp_data = r_comp.json()
                    for item in comp_data.get("files", []):
                        arq = item.get("filename", "")
                        if arq.startswith("ui/"):
                            componentes["ui"] = True
                        elif arq.startswith("src/"):
                            componentes["daemon"] = True
                        elif arq.startswith("arduino/"):
                            componentes["arduino"] = True
                        elif arq.startswith(("scripts/", "systemd/", "install.sh")):
                            componentes["scripts"] = True
                    for c in comp_data.get("commits", [])[-5:]:
                        sha = (c.get("sha") or "")[:7]
                        msg = ((c.get("commit") or {}).get("message") or "").splitlines()[0]
                        if sha and msg:
                            novos_commits.append(f"{sha} {msg}")
                    obteve_diff = True
            except Exception:
                pass

            if not obteve_diff:
                fetch_res = subprocess.run(
                    git_base + ["fetch", "--depth", "10", "origin", "main"],
                    capture_output=True, text=True, timeout=12
                )
                if fetch_res.returncode == 0:
                    diff_res = subprocess.run(
                        git_base + ["diff", "--name-only", "HEAD..FETCH_HEAD"],
                        capture_output=True, text=True, timeout=5
                    )
                    for arq in diff_res.stdout.splitlines():
                        if arq.startswith("ui/"):
                            componentes["ui"] = True
                        elif arq.startswith("src/"):
                            componentes["daemon"] = True
                        elif arq.startswith("arduino/"):
                            componentes["arduino"] = True
                        elif arq.startswith(("scripts/", "systemd/", "install.sh")):
                            componentes["scripts"] = True

                    log_res = subprocess.run(
                        git_base + ["log", "--oneline", "-n", "5", "HEAD..FETCH_HEAD"],
                        capture_output=True, text=True, timeout=5
                    )
                    novos_commits = [ln.strip() for ln in log_res.stdout.splitlines() if ln.strip()]

        payload = {
            "ok": True,
            "local_commit": local_commit,
            "remote_commit": remote_commit,
            "update_available": update_available,
            "componentes": componentes,
            "novos_commits": novos_commits,
            "versoes_locais": versoes_locais,
            "versoes_remotas": versoes_remotas,
        }
        _UPDATE_CACHE["ts"] = now
        _UPDATE_CACHE["data"] = payload
        return jsonify(payload)
    except Exception as e:
        return jsonify({"ok": False, "update_available": False, "erro": str(e)})


def _gravar_firmware_github(cfg: dict):
    py = cfg["python"]
    ard = cfg["arduino"]
    fqbn = ard.get("fqbn", "arduino:avr:nano")
    porta = py.get("porta_serial", "/dev/ttyUSB0")
    sketch_dir = ard.get("sketch_dir", "/var/lib/monitor-energia/sensor_energia")

    mapa_hex = {
        "arduino:avr:nano": "sensor_energia-nano.hex",
        "arduino:avr:nano:cpu=atmega328old": "sensor_energia-nano-old.hex",
        "arduino:avr:uno": "sensor_energia-uno.hex",
    }
    hex_name = mapa_hex.get(fqbn)
    hex_path = "/tmp/sensor_energia_github.hex"
    usou_hex = False

    if hex_name:
        url = f"https://github.com/leufrasiojunior/sensor-energia/releases/download/firmware-latest/{hex_name}"
        try:
            r = requests.get(url, timeout=15)
            if r.status_code == 200 and len(r.content) > 100:
                with open(hex_path, "wb") as f:
                    f.write(r.content)
                usou_hex = True
        except Exception:
            usou_hex = False

    repo_ino = os.path.join(REPO_DIR, "arduino", "sensor_energia", "sensor_energia.ino")
    if os.path.isdir(os.path.join(REPO_DIR, ".git")):
        subprocess.run(["git", "-c", f"safe.directory={REPO_DIR}", "-C", REPO_DIR, "pull", "--ff-only", "origin", "main"], capture_output=True, text=True)
    if os.path.isfile(repo_ino) and os.path.isdir(sketch_dir):
        shutil.copy2(repo_ino, os.path.join(sketch_dir, os.path.basename(sketch_dir) + ".ino"))

    prefixo_ctl = "" if os.geteuid() == 0 else "sudo -n "
    if usou_hex:
        cmd_upload = f"arduino-cli upload -p {shlex.quote(porta)} --fqbn {shlex.quote(fqbn)} -i {shlex.quote(hex_path)}"
        origem = f"binário pré-compilado do GitHub ({hex_name})"
    else:
        cmd_upload = (
            f"arduino-cli compile --fqbn {shlex.quote(fqbn)} {shlex.quote(sketch_dir)} && "
            f"arduino-cli upload -p {shlex.quote(porta)} --fqbn {shlex.quote(fqbn)} {shlex.quote(sketch_dir)}"
        )
        origem = "compilação local do .ino"

    cmd = [
        "bash", "-c",
        f"{prefixo_ctl}systemctl stop monitor-energia.service && "
        f"{cmd_upload} && "
        f"{prefixo_ctl}systemctl start monitor-energia.service"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    subprocess.run(_systemctl_cmd("start", "monitor-energia.service"), check=False)
    if res.returncode == 0:
        _registrar_versao_local("arduino")
        return True, f"Firmware gravado com sucesso via {origem}!", (res.stdout or "").strip()
    return False, f"Falha ao gravar firmware ({origem}).", (res.stdout + "\n" + res.stderr).strip()


def _iniciar_update_background(cmd_str: str) -> str:
    log_path = ""
    log_file = None
    for candidate in (UPDATE_LOG_PATH, f"/tmp/monitor-energia-update-{os.getuid()}.log"):
        try:
            log_file = open(candidate, "wb")
            log_path = candidate
            break
        except OSError:
            continue

    if log_file is not None:
        try:
            header = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {cmd_str}\n"
            log_file.write(header.encode("utf-8"))
            log_file.flush()
            subprocess.Popen(
                ["bash", "-c", cmd_str],
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            log_file.close()
    else:
        subprocess.Popen(
            ["bash", "-c", cmd_str],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    return log_path


@app.route("/api/atualizar-componente", methods=["POST"])
def atualizar_componente():
    body = request.get_json(silent=True) or {}
    comp = (body.get("componente") or "").strip()
    if comp not in ("ui", "daemon", "arduino", "scripts", "all"):
        return jsonify({"ok": False, "mensagem": "Componente inválido."}), 400

    _UPDATE_CACHE["ts"] = 0.0
    _UPDATE_CACHE["data"] = None

    if comp == "arduino":
        ok, msg, det = _gravar_firmware_github(ler_config())
        return jsonify({"ok": ok, "ui_reiniciando": False, "mensagem": msg, "detalhes": det}), (200 if ok else 500)

    script_path = "/usr/local/bin/update-componente.sh" if os.path.isfile("/usr/local/bin/update-componente.sh") else os.path.join(REPO_DIR, "scripts", "update-componente.sh")
    if not os.path.isfile(script_path):
        return jsonify({"ok": False, "mensagem": f"Script não encontrado em {script_path}"}), 404

    if os.geteuid() != 0:
        chk = subprocess.run(["sudo", "-n", "-l", script_path, comp], capture_output=True, text=True)
        if chk.returncode != 0:
            return jsonify({"ok": False, "mensagem": f"Permissão sudo não configurada para '{comp}'. Rode o install.sh uma vez."}), 403
        cmd = ["sudo", "-n", script_path, comp]
    else:
        cmd = ["bash", script_path, comp]

    if comp in ("ui", "all"):
        cmd_str = "sleep 1 && " + " ".join(shlex.quote(c) for c in cmd)
        log_path = _iniciar_update_background(cmd_str)
        return jsonify({
            "ok": True,
            "ui_reiniciando": True,
            "ui_instance_id": APP_INSTANCE_ID,
            "log_path": log_path,
            "mensagem": f"Atualização de '{comp}' iniciada! Reiniciando o painel web...",
        })

    res = subprocess.run(cmd, capture_output=True, text=True)
    return jsonify({
        "ok": res.returncode == 0,
        "ui_reiniciando": False,
        "mensagem": f"Componente '{comp}' atualizado!" if res.returncode == 0 else f"Erro ao atualizar '{comp}'.",
        "detalhes": (res.stdout + "\n" + res.stderr).strip(),
    }), (200 if res.returncode == 0 else 500)


@app.route("/api/atualizar-ui", methods=["POST"])
def atualizar_ui():
    script_path = "/usr/local/bin/update-ui.sh" if os.path.isfile("/usr/local/bin/update-ui.sh") else os.path.join(REPO_DIR, "scripts", "update-ui.sh")
    if not os.path.isfile(script_path):
        return jsonify({"ok": False, "mensagem": f"Script não encontrado em {script_path}"}), 404

    if os.geteuid() != 0:
        chk = subprocess.run(["sudo", "-n", "-l", script_path], capture_output=True, text=True)
        if chk.returncode != 0:
            return jsonify({"ok": False, "mensagem": "Permissão sudo não configurada para atualizar a UI."}), 403
        cmd_str = f"sleep 1 && sudo -n {shlex.quote(script_path)}"
    else:
        cmd_str = f"sleep 1 && bash {shlex.quote(script_path)}"

    _UPDATE_CACHE["ts"] = 0.0
    _UPDATE_CACHE["data"] = None
    log_path = _iniciar_update_background(cmd_str)
    return jsonify({
        "ok": True,
        "ui_reiniciando": True,
        "ui_instance_id": APP_INSTANCE_ID,
        "log_path": log_path,
        "mensagem": "Atualização iniciada! Reiniciando o painel web...",
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    debug = os.environ.get("FLASK_DEBUG", "0").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug)

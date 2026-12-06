#!/usr/bin/env python3
import io
import json
import os
import re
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
_DEFAULT_REPO_DIR = "/opt/sensor-energia"
if not os.path.isdir(os.path.join(_DEFAULT_REPO_DIR, ".git")):
    _LOCAL_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.isdir(os.path.join(_LOCAL_REPO, ".git")):
        _DEFAULT_REPO_DIR = _LOCAL_REPO
REPO_DIR = os.environ.get("SENSOR_REPO_DIR", _DEFAULT_REPO_DIR)
_UPDATE_CACHE = {"ts": 0.0, "data": None}
UPDATE_CACHE_TTL = 300

INO_TEMPLATE = """// Gerado automaticamente pelo Painel Web Monitor Energia
const int PINO_SENSOR = {pino_sensor};
const unsigned long DEBOUNCE_MS = {debounce_ms};
const int ESTADO_ONLINE = {estado_online};

int estadoEstavel = {estado_online};
int ultimaLeitura = {estado_online};
unsigned long ultimoTempoMudanca = 0;

void setup() {{
  Serial.begin({baud_rate});
  pinMode(PINO_SENSOR, {pin_mode});
  delay(2000);
  estadoEstavel = digitalRead(PINO_SENSOR);
  ultimaLeitura = estadoEstavel;
  Serial.println(estadoEstavel == ESTADO_ONLINE ? "STATUS:ONLINE" : "STATUS:OFFLINE");
}}

void loop() {{
  int leituraAtual = digitalRead(PINO_SENSOR);

  if (leituraAtual != ultimaLeitura) {{
    ultimoTempoMudanca = millis();
    ultimaLeitura = leituraAtual;
  }}

  if ((millis() - ultimoTempoMudanca) > DEBOUNCE_MS) {{
    if (leituraAtual != estadoEstavel) {{
      estadoEstavel = leituraAtual;
      if (estadoEstavel == ESTADO_ONLINE) {{
        Serial.println("EVENTO:RETORNO");
      }} else {{
        Serial.println("EVENTO:QUEDA");
      }}
    }}
  }}
}}
"""


def ler_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def salvar_config(data):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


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


def compilar_e_gravar_arduino(fqbn: str, porta: str, sketch_dir: str):
    cmd = [
        "bash", "-c",
        f"systemctl stop monitor-energia.service && "
        f"arduino-cli compile --fqbn {fqbn} {sketch_dir} && "
        f"arduino-cli upload -p {porta} --fqbn {fqbn} {sketch_dir} && "
        f"systemctl start monitor-energia.service"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    subprocess.run(["systemctl", "start", "monitor-energia.service"], check=False)
    return res


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/config", methods=["GET"])
def get_config():
    return jsonify(ler_config())


@app.route("/api/config", methods=["POST"])
def update_config():
    antiga = ler_config()
    nova = request.json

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
        logs_execucao.append("Variáveis do Python alteradas. Reiniciando monitor-energia.service...")
        res = subprocess.run(["systemctl", "restart", "monitor-energia.service"], capture_output=True, text=True)
        if res.returncode != 0:
            return jsonify({"ok": False, "mensagem": "Erro ao reiniciar serviço", "detalhes": res.stderr}), 500
        logs_execucao.append("Serviço reiniciado com sucesso.")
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
        "/etc/systemd/system/monitor-energia.service",
        "/etc/systemd/system/monitor-energia-ui.service",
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


@app.route("/api/status", methods=["GET"])
def status():
    try:
        svc = subprocess.run(["systemctl", "is-active", "monitor-energia.service"], capture_output=True, text=True)
        logs = subprocess.run(["journalctl", "-u", "monitor-energia.service", "-n", "25", "--no-pager"], capture_output=True, text=True)
        return jsonify({
            "service_status": svc.stdout.strip() or "inactive",
            "logs": logs.stdout
        })
    except FileNotFoundError:
        return jsonify({
            "service_status": "local-dev",
            "logs": "[Modo local] systemctl/journalctl não disponíveis neste ambiente."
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


@app.route("/api/check-update", methods=["GET"])
def check_update():
    force = request.args.get("force") == "1"
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and (now - _UPDATE_CACHE["ts"]) < UPDATE_CACHE_TTL:
        return jsonify(_UPDATE_CACHE["data"])

    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        return jsonify({"ok": False, "update_available": False, "erro": f"Repositório git não encontrado em {REPO_DIR}"})

    try:
        local_res = subprocess.run(
            ["git", "-C", REPO_DIR, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5
        )
        remote_res = subprocess.run(
            ["git", "-C", REPO_DIR, "ls-remote", "origin", "refs/heads/main"],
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

        payload = {
            "ok": True,
            "local_commit": local_commit,
            "remote_commit": remote_commit,
            "update_available": local_commit != remote_commit,
        }
        _UPDATE_CACHE["ts"] = now
        _UPDATE_CACHE["data"] = payload
        return jsonify(payload)
    except Exception as e:
        return jsonify({"ok": False, "update_available": False, "erro": str(e)})


@app.route("/api/atualizar-ui", methods=["POST"])
def atualizar_ui():
    script_path = os.path.join(REPO_DIR, "scripts", "update-ui.sh")
    if not os.path.isfile(script_path):
        return jsonify({"ok": False, "mensagem": f"Script não encontrado em {script_path}"}), 404
    if os.geteuid() != 0:
        return jsonify({"ok": False, "mensagem": "Atualização pela UI requer execução como root (serviço systemd no RPi)."}), 403

    _UPDATE_CACHE["ts"] = 0.0
    _UPDATE_CACHE["data"] = None
    subprocess.Popen(
        ["bash", "-c", f"sleep 1 && bash {shlex.quote(script_path)}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return jsonify({"ok": True, "mensagem": "Atualização iniciada! Reiniciando o painel web..."})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    debug = os.environ.get("FLASK_DEBUG", "0").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug)

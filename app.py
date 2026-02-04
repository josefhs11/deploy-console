from flask import Flask, render_template, request, redirect, url_for
import os
import subprocess
import shutil
import time
import zipfile
import glob
from werkzeug.utils import secure_filename
import requests

BASE_DIR = "/wide/primecash"
UPLOAD_TMP = "/tmp/primecash_uploads"
DEPLOY_LOG = "/wide/primecash/log/primecash-deployments.log"

SERVICE_PORTS = {
    "api-gateway": 8080,
    "service-registry": 8761,
    "core-app": 8081,
}

os.makedirs(UPLOAD_TMP, exist_ok=True)

app = Flask(__name__)

def is_valid_service(service):
    return service.replace("-", "").isalnum()

def health_check(service):
    port = SERVICE_PORTS.get(service)
    if not port:
        return "unknown"

    try:
        r = requests.get(f"http://127.0.0.1:{port}/actuator/health", timeout=1)
        data = r.json()
        return "up" if data.get("status") == "UP" else "down"
    except:
        return "down"

def list_services():
    return sorted([
        d for d in os.listdir(BASE_DIR)
        if os.path.isdir(os.path.join(BASE_DIR, d))
    ])

def systemctl(action, service):
    return subprocess.run(
        ["systemctl", action, f"primecash@{service}"],
        capture_output=True,
        text=True
    )

def service_status(service):
    r = subprocess.run(
        ["systemctl", "is-active", f"primecash@{service}"],
        capture_output=True,
        text=True
    )
    return r.stdout.strip()

def get_metrics(service):
    port = SERVICE_PORTS.get(service)
    if not port:
        return {"cpu": None, "mem_used": None, "mem_max": None}

    try:
        cpu = requests.get(
            f"http://127.0.0.1:{port}/actuator/metrics/process.cpu.usage",
            timeout=1
        ).json()["measurements"][0]["value"] * 100

        mem_used = requests.get(
            f"http://127.0.0.1:{port}/actuator/metrics/jvm.memory.used?tag=area:heap",
            timeout=1
        ).json()["measurements"][0]["value"] / 1024 / 1024

        mem_max = requests.get(
            f"http://127.0.0.1:{port}/actuator/metrics/jvm.memory.max?tag=area:heap",
            timeout=1
        ).json()["measurements"][0]["value"] / 1024 / 1024

        return {
            "cpu": round(cpu, 1),
            "mem_used": round(mem_used, 1),
            "mem_max": round(mem_max, 1)
        }

    except:
        return {"cpu": None, "mem_used": None, "mem_max": None}

def log_deployment(service, filename):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(DEPLOY_LOG, "a") as f:
        f.write(f"{ts} | {service} | {filename}\n")


@app.route("/")
def index():
    services = list_services()
    status = {s: service_status(s) for s in services}
    health = {s: health_check(s) for s in services}
    metrics = {s: get_metrics(s) for s in services}

    return render_template(
        "index.html",
        services=services,
        status=status,
        health=health,
        metrics=metrics
    )

@app.route("/action/<service>/<cmd>")
def action(service, cmd):
    if not is_valid_service(service):
        return "Invalid service", 400

    if cmd in ["start", "stop", "restart"]:
        systemctl(cmd, service)

    return redirect(url_for("index"))

@app.route("/deploy/<service>", methods=["POST"])
def deploy(service):
    if not is_valid_service(service):
        return "Invalid service", 400

    file = request.files.get("jar")
    if not file or not file.filename.endswith(".zip"):
        return "Invalid package (ZIP required)", 400

    service_dir = os.path.join(BASE_DIR, service)
    if not os.path.isdir(service_dir):
        return "Service not found", 404

    tmp_zip = os.path.join(UPLOAD_TMP, secure_filename(file.filename))
    extract_dir = os.path.join(UPLOAD_TMP, f"{service}_extract")

    os.makedirs(extract_dir, exist_ok=True)
    file.save(tmp_zip)

    # Stop service first
    stop_res = systemctl("stop", service)
    if stop_res.returncode != 0:
        return f"Failed to stop {service}: {stop_res.stderr}", 500

    # Extract ZIP
    with zipfile.ZipFile(tmp_zip, "r") as z:
        z.extractall(extract_dir)

    # Backup existing files
    ts = time.strftime("%Y%m%d%H%M%S")
    for fname in ["application.yml", "env.conf"]:
        old_path = os.path.join(service_dir, fname)
        if os.path.exists(old_path):
            shutil.copy2(old_path, old_path + f".bak.{ts}")

    for old_jar in glob.glob(os.path.join(service_dir, "*.jar")):
        shutil.copy2(old_jar, old_jar + f".bak.{ts}")

    # Deploy new files
    if os.path.exists(os.path.join(extract_dir, "application.yml")):
        shutil.copy2(
            os.path.join(extract_dir, "application.yml"),
            os.path.join(service_dir, "application.yml")
        )

    if os.path.exists(os.path.join(extract_dir, "env.conf")):
        shutil.copy2(
            os.path.join(extract_dir, "env.conf"),
            os.path.join(service_dir, "env.conf")
        )

    new_jars = glob.glob(os.path.join(extract_dir, "*.jar"))
    if not new_jars:
        return "No JAR found in ZIP", 400

    # Replace JAR (support any jar name)
    for old_jar in glob.glob(os.path.join(service_dir, "*.jar")):
        os.remove(old_jar)

    shutil.copy2(new_jars[0], service_dir)

    jar_name = os.path.basename(new_jars[0])
    
    env_path = os.path.join(service_dir, "env.conf")
    if os.path.exists(env_path):
        with open(env_path) as f:
            env_content = f.read()
        if f"JAR_NAME={jar_name}" not in env_content:
            return f"env.conf JAR_NAME does not match uploaded JAR ({jar_name})", 400


    # Cleanup
    shutil.rmtree(extract_dir)
    os.remove(tmp_zip)

    # Start service
    start_res = systemctl("start", service)
    if start_res.returncode != 0:
        return f"Failed to start {service}: {start_res.stderr}", 500

    log_deployment(service, file.filename)

    return "OK"



# @app.route("/history")
# def history():
#     if not os.path.exists(DEPLOY_LOG):
#         return []

#     with open(DEPLOY_LOG) as f:
#         lines = f.readlines()[-50:]  # last 50

#     records = [l.strip().split(" | ") for l in reversed(lines)]
#     return render_template("history.html", records=records)


@app.route("/history")
def history():
    if not os.path.exists(DEPLOY_LOG):
        return render_template("history.html", records=[])

    with open(DEPLOY_LOG) as f:
        lines = f.readlines()[-50:]

    records = [l.strip().split(" | ") for l in reversed(lines)]
    return render_template("history.html", records=records)


@app.route("/rollback/<service>")
def rollback(service):
    if not is_valid_service(service):
        return "Invalid service", 400

    service_dir = os.path.join(BASE_DIR, service)
    backups = sorted(
        [f for f in os.listdir(service_dir) if ".bak." in f],
        reverse=True
    )

    if not backups:
        return "No backup found", 404

    latest = os.path.join(service_dir, backups[0])
    target_jar = os.path.join(service_dir, f"{service}.jar")

    systemctl("stop", service)
    shutil.copy2(latest, target_jar)
    systemctl("start", service)

    return redirect(url_for("index"))

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=9000)

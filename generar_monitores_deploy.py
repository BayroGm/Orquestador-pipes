#!/usr/bin/env python3
"""
Genera el child pipeline dinamico 'deploy-monitors.yml'.

Por cada job de despliegue (nombre que empieza con DEPLOY_PREFIX) de cada
proyecto lanzado por el orquestador se crea UN job monitor en el child pipeline.

Fuente de pipelines (en este orden):
  1. TARGETS="7146:568270,8000:600123"   (project_id:pipeline_id, para pruebas)
  2. PIPELINES_FILE=ruta.json            (formato mapa_ejecucion.json)
  3. Repo de datos: pendientes/<TARGET_BRANCH>/mapa_ejecucion.json (DATA_PROJECT_ID)

Descubrimiento adaptativo: recorre el pipeline y sus child pipelines (bridges).
Espera mientras exista algun bridge que todavia no creo su downstream, porque
ese child puede traer mas jobs deploy-*. Si pasa DISCOVERY_TIMEOUT genera lo que
encontro y agrega un job que falla para el proyecto incompleto.

Solo usa libreria estandar.
"""
import json
import os
import re
import shlex
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
API = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()
TARGET_BRANCH = os.getenv("TARGET_BRANCH", "").strip()
TARGETS = os.getenv("TARGETS", "").strip()
PIPELINES_FILE = os.getenv("PIPELINES_FILE", "").strip()
ORCH_ID_PROYECTOS = {x.strip() for x in os.getenv("ORCH_ID_PROYECTOS", "").split(",") if x.strip()}

DEPLOY_PREFIX = os.getenv("DEPLOY_PREFIX", "deploy-").strip()
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "10"))
DISCOVERY_TIMEOUT = int(os.getenv("DISCOVERY_TIMEOUT", "600"))   # segundos
MAX_DEPTH = int(os.getenv("MAX_DEPTH", "3"))                     # niveles de child pipelines
INCLUDE_MANUAL = os.getenv("INCLUDE_MANUAL", "false").strip().lower() == "true"

OUTPUT_YML = os.getenv("OUTPUT_YML", "deploy-monitors.yml").strip()
WAIT_SCRIPT = os.getenv("WAIT_SCRIPT", "esperar_deploy_job.py").strip()
MONITOR_STAGE = os.getenv("MONITOR_STAGE", "deploy-monitor").strip()
MONITOR_IMAGE = (os.getenv("MONITOR_IMAGE") or os.getenv("CI_JOB_IMAGE") or "").strip()
RUNNER_TAGS = [x.strip() for x in os.getenv("RUNNER_TAGS", "qro").split(",") if x.strip()]

CTX = ssl._create_unverified_context()
PIPE_DONE = {"success", "failed", "canceled", "cancelled", "skipped", "manual"}


def fail(msg):
    print(f"ERROR: {msg}")
    sys.exit(1)


def enc(value):
    value = str(value).strip()
    return value if value.isdigit() else urllib.parse.quote(value, safe="")


def api(path, params=None, raw=False):
    """Devuelve (http_code, data). code 0 = error de red / respuesta invalida."""
    url = f"{API}/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": ACCESS_TOKEN})
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (body if raw else json.loads(body or "null"))
    except urllib.error.HTTPError as err:
        return err.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def api_list(path):
    items, page = [], 1
    while True:
        code, data = api(path, {"per_page": 100, "page": page})
        if code != 200 or not isinstance(data, list):
            return code, None
        items.extend(data)
        if len(data) < 100:
            return 200, items
        page += 1


# ───────────────────────── Objetivos ─────────────────────────
def resolve_pipeline_id(project_id, url):
    m = re.search(r"/pipelines/(\d+)", url or "")
    if m:
        return m.group(1)
    m = re.search(r"/jobs/(\d+)", url or "")          # la URL puede ser de un job
    if m:
        code, job = api(f"projects/{enc(project_id)}/jobs/{m.group(1)}")
        if code == 200 and isinstance(job, dict):
            return str((job.get("pipeline") or {}).get("id") or "")
    return ""


def load_targets():
    items = []
    if TARGETS:
        for part in TARGETS.split(","):
            if ":" not in part:
                fail(f"TARGETS invalido: '{part}' (use project_id:pipeline_id)")
            pj, pl = [x.strip() for x in part.split(":", 1)]
            items.append({"project_id": pj, "project_name": f"proyecto-{pj}", "pipeline_id": pl})
    else:
        if PIPELINES_FILE:
            with open(PIPELINES_FILE, "r", encoding="utf-8") as fh:
                mapa = json.load(fh)
        else:
            if not TARGET_BRANCH:
                fail("Falta TARGET_BRANCH (o TARGETS / PIPELINES_FILE)")
            path = urllib.parse.quote(f"pendientes/{TARGET_BRANCH}/mapa_ejecucion.json", safe="")
            code, body = api(f"projects/{enc(DATA_PROJECT_ID)}/repository/files/{path}/raw",
                             {"ref": DATA_PROJECT_BRANCH}, raw=True)
            if code != 200:
                fail(f"No se pudo leer mapa_ejecucion.json (HTTP {code})")
            mapa = json.loads(body)
        items = mapa.get("pipelines", []) if isinstance(mapa, dict) else []

    targets, seen = [], set()
    for it in items:
        pj = str(it.get("project_id", "")).strip()
        if not pj or (ORCH_ID_PROYECTOS and pj not in ORCH_ID_PROYECTOS):
            continue
        pl = str(it.get("pipeline_id") or "").strip() or resolve_pipeline_id(pj, it.get("pipeline_url", ""))
        if not pl or (pj, pl) in seen:
            continue
        seen.add((pj, pl))
        targets.append({"name": str(it.get("project_name") or pj), "project_id": pj, "pipeline_id": pl,
                        "deploys": [], "root_status": "", "error": "", "resolved": False, "timeout": False})
    if not targets:
        fail("No hay pipelines que monitorear")
    return targets


# ───────────────────────── Descubrimiento ─────────────────────────
def scan(project_id, pipeline_id):
    """Devuelve (deploys, unresolved, root_status, err_code)."""
    deploys, unresolved, root_status = {}, False, ""
    stack, seen = [(str(project_id), str(pipeline_id), 0)], set()
    while stack:
        pj, pl, depth = stack.pop()
        if (pj, pl) in seen:
            continue
        seen.add((pj, pl))
        code, info = api(f"projects/{enc(pj)}/pipelines/{pl}")
        if code != 200 or not isinstance(info, dict):
            if depth == 0 and code in (401, 403, 404):
                return [], False, "", code
            unresolved = True
            continue
        status = info.get("status", "")
        if depth == 0:
            root_status = status
        _, jobs = api_list(f"projects/{enc(pj)}/pipelines/{pl}/jobs")
        if jobs is None:
            unresolved = True
            continue
        if not jobs and status not in PIPE_DONE:     # el pipeline aun no creo sus jobs
            unresolved = True
        for j in jobs:
            name = str(j.get("name", ""))
            if name.startswith(DEPLOY_PREFIX):
                key = (pj, pl, name)
                if key not in deploys or int(j["id"]) > int(deploys[key]["job_id"]):
                    deploys[key] = {"name": name, "job_id": str(j["id"]), "status": j.get("status", ""),
                                    "project_id": pj, "pipeline_id": pl, "url": j.get("web_url", "")}
        _, bridges = api_list(f"projects/{enc(pj)}/pipelines/{pl}/bridges")
        if bridges is None:
            unresolved = True
            bridges = []
        for b in bridges:
            d = b.get("downstream_pipeline")
            if d and d.get("id"):
                if depth < MAX_DEPTH:
                    stack.append((str(d.get("project_id") or pj), str(d["id"]), depth + 1))
            elif b.get("status") not in PIPE_DONE:   # bridge que todavia no lanza su child
                unresolved = True
    return list(deploys.values()), unresolved, root_status, None


def discover(targets):
    start = time.time()
    last_sig = None
    while True:
        for t in targets:
            if t["resolved"]:
                continue
            deploys, unresolved, root, err = scan(t["project_id"], t["pipeline_id"])
            if err:
                t["error"] = {401: "ACCESS_TOKEN no autorizado", 403: "sin permisos sobre el proyecto",
                              404: "pipeline o proyecto no encontrado"}[err]
                t["resolved"] = True
                continue
            t["deploys"], t["root_status"] = deploys, root
            if not unresolved:
                t["resolved"] = True
            elif time.time() - start >= DISCOVERY_TIMEOUT:
                t["timeout"] = True
                t["resolved"] = True
        ready = sum(1 for t in targets if t["resolved"])
        found = sum(len(t["deploys"]) for t in targets)
        sig = (ready, found)
        if sig != last_sig:
            print(f"Descubriendo despliegues: {ready}/{len(targets)} proyectos listos | "
                  f"{found} job(s) '{DEPLOY_PREFIX}*' encontrados")
            sys.stdout.flush()
            last_sig = sig
        if ready == len(targets):
            return
        time.sleep(CHECK_INTERVAL)


# ───────────────────────── Generacion de YAML ─────────────────────────
def q(value):
    return json.dumps(str(value), ensure_ascii=False)


def slug(text):
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(text)).strip("-") or "x"


def build_entries(targets):
    entries = []     # dicts: kind monitor|note, name, ...
    for t in targets:
        base = {"project": t["name"]}
        for d in sorted(t["deploys"], key=lambda x: (x["pipeline_id"], x["name"])):
            if d["status"] == "manual" and not INCLUDE_MANUAL:
                entries.append(dict(base, kind="skip", job=d["name"], reason="manual (no se monitorea)"))
                continue
            entries.append(dict(base, kind="monitor", job=d["name"], project_id=d["project_id"],
                                pipeline_id=d["pipeline_id"], job_id=d["job_id"]))
        if t["error"]:
            entries.append(dict(base, kind="fail", job="-", message=f"{t['name']}: {t['error']}"))
        elif t["timeout"]:
            entries.append(dict(base, kind="fail", job="-",
                                message=f"{t['name']}: descubrimiento incompleto tras {DISCOVERY_TIMEOUT // 60} min "
                                        f"(hay child pipelines sin crear)"))
        elif not t["deploys"]:
            if t["root_status"] in ("failed", "canceled", "cancelled"):
                entries.append(dict(base, kind="fail", job="-",
                                    message=f"{t['name']}: el pipeline {t['pipeline_id']} termino "
                                            f"{t['root_status']} antes de crear un job '{DEPLOY_PREFIX}*'"))
            else:
                entries.append(dict(base, kind="note", job="-",
                                    message=f"{t['name']}: sin jobs '{DEPLOY_PREFIX}*' en el pipeline {t['pipeline_id']}"))
    return entries


def write_yaml(entries):
    out = ["# Generado automaticamente por generar_monitores_deploy.py. No editar.",
           "stages:", f"  - {MONITOR_STAGE}", "", "default:"]
    if MONITOR_IMAGE:
        out.append(f"  image: {q(MONITOR_IMAGE)}")
    if RUNNER_TAGS:
        out.append("  tags: [" + ", ".join(q(x) for x in RUNNER_TAGS) + "]")
    out.append("")
    used = set()
    plan = []
    for e in entries:
        if e["kind"] == "skip":
            plan.append((e["project"], e["job"], "OMITIDO", e["reason"]))
            continue
        if e["kind"] == "monitor":
            name = f"monitor-{slug(e['project'])}-{slug(e['job'])}"
        else:
            name = f"{'error' if e['kind'] == 'fail' else 'info'}-{slug(e['project'])}"
        if name in used:
            name = f"{name}-{e.get('job_id') or len(used)}"
        used.add(name)
        out.append(f"{name}:")
        out.append(f"  stage: {MONITOR_STAGE}")
        if e["kind"] == "monitor":
            out += ["  variables:",
                    f"    PROJECT_NAME: {q(e['project'])}",
                    f"    PROJECT_ID: {q(e['project_id'])}",
                    f"    PIPELINE_ID: {q(e['pipeline_id'])}",
                    f"    JOB_ID: {q(e['job_id'])}",
                    f"    JOB_NAME: {q(e['job'])}",
                    "  script:",
                    f"    - {q('python3 ' + shlex.quote(WAIT_SCRIPT))}"]
            plan.append((e["project"], e["job"], "MONITOR", f"pipeline {e['pipeline_id']}"))
        else:
            code = 1 if e["kind"] == "fail" else 0
            out += ["  script:", f"    - {q('echo ' + shlex.quote(e['message']) + '; exit ' + str(code))}"]
            plan.append((e["project"], e["job"], "ERROR" if code else "INFO", e["message"]))
        out.append("")
    if not used:
        out += ["info-sin-despliegues:", f"  stage: {MONITOR_STAGE}", "  script:",
                f"    - {q('echo ' + shlex.quote('No se encontraron jobs de despliegue'))}", ""]
    with open(OUTPUT_YML, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))
    return plan


def main():
    if not ACCESS_TOKEN:
        fail("Falta ACCESS_TOKEN")
    if not API:
        fail("Falta CI_API_V4_URL")
    if not MONITOR_IMAGE:
        print("WARN: sin MONITOR_IMAGE/CI_JOB_IMAGE; los monitores usaran la imagen por defecto del runner")
    targets = load_targets()
    print(f"Generador de monitores | prefijo '{DEPLOY_PREFIX}' | {len(targets)} pipeline(s) | "
          f"timeout {DISCOVERY_TIMEOUT}s")
    discover(targets)
    plan = write_yaml(build_entries(targets))

    w = [max(len(str(r[i])) for r in plan + [("PROYECTO", "JOB", "ACCION", "DETALLE")]) for i in range(3)]
    print("\n" + "  ".join(h.ljust(w[i]) for i, h in enumerate(("PROYECTO", "JOB", "ACCION"))) + "  DETALLE")
    for r in plan:
        print("  ".join(str(r[i]).ljust(w[i]) for i in range(3)) + f"  {r[3]}")
    n = sum(1 for r in plan if r[2] == "MONITOR")
    print(f"\nChild pipeline generado: {OUTPUT_YML} ({n} monitor(es) de despliegue)")


if __name__ == "__main__":
    main()

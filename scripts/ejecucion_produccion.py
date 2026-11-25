#!/usr/bin/env python3
"""
ejecucion_produccion.py

Ejecuta despliegues productivos para una sala especifica (A o B).
El mismo job manual (trigger-sala-a / trigger-sala-b) dispara el deploy
y lo monitorea hasta que termina.

Flujo:
  1. Clona el repositorio de datos (DATA_PROJECT_ID).
  2. Lee datos_ejecucion.json -> seccion 'main'.
  3. Para cada proyecto en la sala indicada:
     a. CREA un pipeline nuevo en la rama 'main' del proyecto.
     b. Espera a que aparezcan (y esten en 'manual') los jobs deploy-prd*
        de la sala:
          - Sala A: deploy-prd* que NO terminan en 'b'  (deploy-prd4, deploy-prd10)
          - Sala B: deploy-prd* que terminan en 'b'     (deploy-prd4b, deploy-prd10b)
     c. Ejecuta (play) cada job y lo monitorea con esperar_deploy_job.py
        hasta SUCCESS / FAILED.
     d. Registra en datos_ejecucion.json:
        executionId, environment, room, project, pipelineId,
        deployJob, status, startedAt, finishedAt
  4. Actualiza ejecuciones_pendientes.json con los proyectos fallidos.
  5. Hace commit y push al repositorio de datos.

Variables de entorno requeridas:
  ACCESS_TOKEN          Personal Access Token con permisos api
  CI_API_V4_URL         URL base de la API GitLab
  DATA_PROJECT_ID       ID del proyecto de datos
  DATA_PROJECT_BRANCH   Rama del proyecto de datos (default: main)
  DATOS_EJECUCION_DIR   Directorio del archivo de datos (default: datos_ejecucion)
  DATOS_EJECUCION_FILE  Nombre del archivo de datos (default: datos_ejecucion.json)
  PENDIENTES_FILE       Ruta relativa del archivo de pendientes
  SALA                  'A' o 'B'
  ENVIRONMENT           Nombre del ambiente (default: produccion)
  CI_PIPELINE_ID        ID del pipeline orquestador (inyectado por GitLab)

Variables opcionales:
  PIPELINE_WAIT_TIMEOUT   Segundos max. esperando los deploy-prd* (default: 1800)
  PIPELINE_WAIT_INTERVAL  Segundos entre consultas (default: 15)
"""

import json
import os
import ssl
import sys
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime


# ─────────────────────────────────────────
# Configuracion desde variables de entorno
# ─────────────────────────────────────────

ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
CI_PIPELINE_ID = os.getenv("CI_PIPELINE_ID", "local").strip()

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()
PENDIENTES_FILE = os.getenv("PENDIENTES_FILE", "ejecuciones_pendientes.json").strip()

SALA = os.getenv("SALA", "").strip().upper()
ENVIRONMENT = os.getenv("ENVIRONMENT", "produccion").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_prod").strip()

# Prefijo de jobs productivos a detectar dinamicamente
DEPLOY_JOB_PREFIX = "deploy-prd"

# Rama de produccion en los proyectos destino
PROD_BRANCH = "main"

# Espera de los jobs deploy-prd* en el pipeline recien creado
PIPELINE_WAIT_TIMEOUT = int(os.getenv("PIPELINE_WAIT_TIMEOUT", "1800"))
PIPELINE_WAIT_INTERVAL = int(os.getenv("PIPELINE_WAIT_INTERVAL", "15"))
MAX_CONSECUTIVE_ERRORS = 20

# Monitor de deploy (mismo script que usa dev/qa)
MONITOR_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "esperar_deploy_job.py"
)

# Estados de job que aun no estan listos para play / aun avanzan solos
JOB_NOT_READY = {
    "created", "pending", "running", "preparing",
    "waiting_for_resource", "scheduled"
}


# ─────────────────────────────────────────
# Utilidades generales
# ─────────────────────────────────────────

ORCH_ID_PROYECTOS = {
    item.strip()
    for item in os.getenv("ORCH_ID_PROYECTOS", "").split(",")
    if item.strip()
}


def project_selected(project_id):
    """
    True si el proyecto esta en ORCH_ID_PROYECTOS (input JSON del pipeline).
    Si la variable esta vacia no se filtra nada (comportamiento legacy).
    """
    if not ORCH_ID_PROYECTOS:
        return True
    return str(project_id).strip() in ORCH_ID_PROYECTOS


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def safe_string(value):
    if value is None:
        return ""
    return str(value).replace("\n", " ").replace("\r", " ").strip()


def now_iso():
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def encode_gitlab_id(value):
    value = safe_string(value)
    if value.isdigit():
        return value
    return urllib.parse.quote(value, safe="")


def validate_env():
    errors = []
    if not ACCESS_TOKEN:
        errors.append("ACCESS_TOKEN")
    if not CI_API_V4_URL:
        errors.append("CI_API_V4_URL")
    if not DATA_PROJECT_ID:
        errors.append("DATA_PROJECT_ID")
    if not SALA:
        errors.append("SALA")
    if SALA not in ("A", "B"):
        errors.append("SALA debe ser 'A' o 'B'")
    if errors:
        fail("Faltan variables de entorno o valores invalidos: " + ", ".join(errors))


# ─────────────────────────────────────────
# GitLab API
# ─────────────────────────────────────────

def gitlab_request(method, path, params=None, data=None, allow_error=False):
    url = f"{CI_API_V4_URL}/{path.lstrip('/')}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    headers = {"PRIVATE-TOKEN": ACCESS_TOKEN}
    body = None

    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    request = urllib.request.Request(url, data=body, headers=headers, method=method)

    try:
        with urllib.request.urlopen(
            request, context=ssl._create_unverified_context(), timeout=60
        ) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    except urllib.error.HTTPError as exc:
        raw_error = exc.read().decode("utf-8", errors="replace")
        print(f"\nERROR HTTP {exc.code} | {method} {url}")
        print(raw_error)
        if allow_error:
            return {"_error": True, "status_code": exc.code, "raw": raw_error}
        sys.exit(1)

    except urllib.error.URLError as exc:
        print(f"\nERROR conexion | {method} {url} | {exc}")
        if allow_error:
            return {"_error": True, "raw": str(exc)}
        sys.exit(1)

    except json.JSONDecodeError:
        print(f"\nERROR JSON invalido | {method} {url}")
        if allow_error:
            return {"_error": True, "raw": "json_decode_error"}
        sys.exit(1)


def gitlab_get(path, params=None, allow_error=False):
    return gitlab_request("GET", path, params=params, allow_error=allow_error)


def gitlab_post(path, data=None, allow_error=False):
    return gitlab_request("POST", path, data=data, allow_error=allow_error)


def gitlab_get_all_pages(path, extra_params=None):
    extra_params = extra_params or {}
    page = 1
    items = []
    while True:
        params = dict(extra_params)
        params["per_page"] = 100
        params["page"] = page
        data = gitlab_get(path, params=params)
        if not isinstance(data, list):
            break
        if not data:
            break
        items.extend(data)
        page += 1
    return items


def get_project_info(project_id):
    return gitlab_get(f"projects/{encode_gitlab_id(project_id)}")


def get_pipeline_jobs_safe(project_id, pipeline_id):
    """
    Retorna todos los jobs de un pipeline o None si GitLab fallo.
    No termina el script ante errores transitorios (se usa en polling).
    """
    items = []
    page = 1
    while True:
        data = gitlab_get(
            f"projects/{encode_gitlab_id(project_id)}/pipelines/{encode_gitlab_id(pipeline_id)}/jobs",
            params={"per_page": 100, "page": page},
            allow_error=True
        )
        if isinstance(data, dict) and data.get("_error"):
            return None
        if not isinstance(data, list):
            return None
        items.extend(data)
        if len(data) < 100:
            return items
        page += 1


def get_pipeline_status_safe(project_id, pipeline_id):
    """
    Retorna el status del pipeline o '' si no se pudo consultar.
    """
    data = gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}/pipelines/{encode_gitlab_id(pipeline_id)}",
        allow_error=True
    )
    if not isinstance(data, dict) or data.get("_error"):
        return ""
    return safe_string(data.get("status")).lower()


def play_job(project_id, job_id):
    """
    Ejecuta (play) un job manual en GitLab.
    Retorna el objeto job actualizado o dict con _error.
    """
    return gitlab_post(
        f"projects/{encode_gitlab_id(project_id)}/jobs/{encode_gitlab_id(job_id)}/play",
        allow_error=True
    )


def create_pipeline(project_id, branch):
    """
    Crea un pipeline NUEVO en la rama indicada.
    Retorna el pipeline creado o dict con _error.
    """
    return gitlab_post(
        f"projects/{encode_gitlab_id(project_id)}/pipeline",
        data={"ref": branch},
        allow_error=True
    )


# ─────────────────────────────────────────
# Clasificacion de jobs productivos
# ─────────────────────────────────────────

def is_deploy_prd_job(job_name):
    """
    Retorna True si el nombre del job comienza con 'deploy-prd'.
    """
    return safe_string(job_name).lower().startswith(DEPLOY_JOB_PREFIX)


def classify_job_sala(job_name):
    """
    Clasifica un job deploy-prd* en sala A o sala B.

    Reglas:
      - Sala B: el nombre termina con 'b' (case-insensitive)
                Ejemplos: deploy-prd4b, deploy-prd10b
      - Sala A: el nombre NO termina con 'b'
                Ejemplos: deploy-prd4, deploy-prd10

    Retorna 'A' o 'B'.
    """
    name = safe_string(job_name).lower()
    if name.endswith("b"):
        return "B"
    return "A"


def find_deploy_jobs_for_sala(jobs, sala):
    """
    Filtra y retorna los jobs deploy-prd* que corresponden a la sala indicada.
    Cada elemento es el dict completo del job de GitLab.
    """
    result = []
    for job in jobs:
        job_name = safe_string(job.get("name"))
        if not is_deploy_prd_job(job_name):
            continue
        job_sala = classify_job_sala(job_name)
        if job_sala == sala:
            result.append(job)
    return result


# ─────────────────────────────────────────
# Espera de jobs y monitoreo del deploy
# ─────────────────────────────────────────

def wait_for_deploy_jobs(project_id, pipeline_id, sala, timeout, interval):
    """
    Espera a que el pipeline recien creado genere los jobs deploy-prd*
    de la sala y que queden listos (status 'manual').

    Termina cuando:
      - existen jobs de la sala y ninguno esta pendiente de avanzar, o
      - el pipeline llego a un estado final (failed/canceled/skipped/success), o
      - se agota el timeout, o
      - GitLab falla demasiadas veces seguidas.

    Retorna la lista de jobs de la sala encontrados (puede ser []).
    """
    print("")
    print("====================================")
    print("Esperando jobs de produccion")
    print("====================================")
    print(f"Proyecto : {project_id}")
    print(f"Pipeline : {pipeline_id}")
    print(f"Sala     : {sala}")
    print(f"Timeout  : {timeout}s")
    print("")

    start = time.time()
    last_snapshot = None
    errors = 0
    sala_jobs = []

    while True:
        elapsed = int(time.time() - start)

        jobs = get_pipeline_jobs_safe(project_id, pipeline_id)

        if jobs is None:
            errors += 1
            print(f"WARN: no se pudo consultar jobs ({errors}/{MAX_CONSECUTIVE_ERRORS})")
            if errors >= MAX_CONSECUTIVE_ERRORS:
                print("ERROR: GitLab no responde, se abandona la espera.")
                return sala_jobs
            time.sleep(interval)
            continue

        errors = 0
        pipeline_status = get_pipeline_status_safe(project_id, pipeline_id)

        snapshot = (
            pipeline_status,
            tuple(sorted(
                (safe_string(j.get("name")), safe_string(j.get("status")))
                for j in jobs
            ))
        )
        if snapshot != last_snapshot:
            print(f"\nPipeline {pipeline_id}: {pipeline_status or 'desconocido'} (elapsed={elapsed}s)")
            for name, status in snapshot[1]:
                print(f"  - {name}: {status}")
            last_snapshot = snapshot
            sys.stdout.flush()

        sala_jobs = find_deploy_jobs_for_sala(jobs, sala)

        if sala_jobs:
            not_ready = [
                j for j in sala_jobs
                if safe_string(j.get("status")).lower() in JOB_NOT_READY
            ]
            if not not_ready:
                print(f"\nJobs de Sala {sala} listos: {len(sala_jobs)}")
                return sala_jobs

        if pipeline_status in ("failed", "canceled", "cancelled", "skipped", "success"):
            print(f"\nPipeline {pipeline_id} termino con estado '{pipeline_status}'.")
            return sala_jobs

        if elapsed >= timeout:
            print(
                f"\nERROR: Timeout ({timeout}s) esperando jobs "
                f"'{DEPLOY_JOB_PREFIX}*' de Sala {sala}"
            )
            return sala_jobs

        time.sleep(interval)


def wait_for_deploy_job(project_id, project_name, pipeline_id, job_id, job_name):
    """
    Ejecuta esperar_deploy_job.py para monitorear el job productivo
    que acabamos de disparar.

    Retorna:
      True  -> deploy termino SUCCESS
      False -> deploy termino FAILED/CANCELED/SKIPPED
    """
    print("")
    print("====================================")
    print("Monitoreando despliegue")
    print("====================================")
    print(f"Proyecto : {project_name}")
    print(f"Pipeline : {pipeline_id}")
    print(f"Job      : {job_name}")
    print(f"Job ID   : {job_id}")
    print("")
    sys.stdout.flush()

    env = os.environ.copy()
    env["PROJECT_ID"] = safe_string(project_id)
    env["PROJECT_NAME"] = safe_string(project_name)
    env["PIPELINE_ID"] = safe_string(pipeline_id)
    env["JOB_ID"] = safe_string(job_id)
    env["JOB_NAME"] = safe_string(job_name)
    env["PYTHONUNBUFFERED"] = "1"

    result = subprocess.run([sys.executable, MONITOR_SCRIPT], env=env)

    if result.returncode == 0:
        print("")
        print(f"OK: deploy '{job_name}' termino correctamente.")
        return True

    print("")
    print(f"ERROR: deploy '{job_name}' termino con error.")
    return False


# ─────────────────────────────────────────
# Git helpers
# ─────────────────────────────────────────

def run_command(command, cwd=None, allow_error=False):
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True)
    if result.stdout:
        print(result.stdout.strip())
    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())
        if not allow_error:
            raise RuntimeError("Error ejecutando: " + " ".join(command))
    return result


def build_authenticated_repo_url(http_url_to_repo):
    if not http_url_to_repo:
        fail("http_url_to_repo vacio")
    parsed = urllib.parse.urlsplit(http_url_to_repo)
    token = urllib.parse.quote(ACCESS_TOKEN, safe="")
    netloc = f"oauth2:{token}@{parsed.netloc}"
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
    )


def clone_datos_orquestador():
    project = get_project_info(DATA_PROJECT_ID)
    http_url = safe_string(project.get("http_url_to_repo"))
    project_name = safe_string(project.get("name"))

    print("")
    print("====================================")
    print("Clonando repositorio de datos")
    print("====================================")
    print(f"ID    : {DATA_PROJECT_ID}")
    print(f"Nombre: {project_name}")
    print(f"Rama  : {DATA_PROJECT_BRANCH}")

    if os.path.exists(CLONE_DIR):
        shutil.rmtree(CLONE_DIR)

    repo_url = build_authenticated_repo_url(http_url)
    run_command([
        "git", "-c", "http.sslVerify=false",
        "clone", "--branch", DATA_PROJECT_BRANCH,
        "--single-branch", repo_url, CLONE_DIR
    ])


# ─────────────────────────────────────────
# JSON helpers
# ─────────────────────────────────────────

def get_datos_path():
    return os.path.join(CLONE_DIR, DATOS_EJECUCION_DIR, DATOS_EJECUCION_FILE)


def get_pendientes_path():
    path = os.path.join(CLONE_DIR, PENDIENTES_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def load_json(path, default=None):
    if not os.path.exists(path):
        if default is not None:
            return default
        fail(f"No existe: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_datos_ejecucion():
    return load_json(get_datos_path())


def load_pendientes():
    default = {
        "proyecto": "",
        "fecha": "",
        "pipelines_pendientes_ambiente_prev": [],
        "pipelines_pendientes_ambiente_prod": []
    }
    data = load_json(get_pendientes_path(), default=default)
    if not isinstance(data.get("pipelines_pendientes_ambiente_prod"), list):
        data["pipelines_pendientes_ambiente_prod"] = []
    if not isinstance(data.get("pipelines_pendientes_ambiente_prev"), list):
        data["pipelines_pendientes_ambiente_prev"] = []
    return data


# ─────────────────────────────────────────
# Registro en datos_ejecucion.json
# ─────────────────────────────────────────

def build_execution_id():
    """
    Genera un ID de ejecucion unico basado en pipeline ID y timestamp.
    Formato: ORCH-{CI_PIPELINE_ID}-{YYYYMMDDHHMMSS}
    """
    ts = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    return f"ORCH-{CI_PIPELINE_ID}-{ts}"


def build_prod_execution_record(
    execution_id, project_name, pipeline_id, deploy_job_name, status
):
    """
    Construye el registro de ejecucion productiva para datos_ejecucion.json.
    """
    return {
        "executionId": execution_id,
        "environment": ENVIRONMENT,
        "room": SALA,
        "project": project_name,
        "pipelineId": safe_string(pipeline_id),
        "deployJob": deploy_job_name,
        "status": status,
        "startedAt": now_iso(),
        "finishedAt": ""
    }


def upsert_prod_execution(datos, record):
    """
    Inserta o actualiza el registro de ejecucion productiva en datos_ejecucion.json.
    Busca por (project, room, deployJob) y actualiza si existe, sino inserta.
    """
    prod_executions = datos.get("prod_executions", [])
    if not isinstance(prod_executions, list):
        prod_executions = []

    key = (
        safe_string(record.get("project")),
        safe_string(record.get("room")),
        safe_string(record.get("deployJob"))
    )

    for i, existing in enumerate(prod_executions):
        existing_key = (
            safe_string(existing.get("project")),
            safe_string(existing.get("room")),
            safe_string(existing.get("deployJob"))
        )
        if existing_key == key:
            prod_executions[i] = record
            datos["prod_executions"] = prod_executions
            return

    prod_executions.append(record)
    datos["prod_executions"] = prod_executions


# ─────────────────────────────────────────
# Pendientes productivos
# ─────────────────────────────────────────

def build_prod_pending_entry(
    project_id, project_name, pipeline_id, deploy_job_name, pipeline_url, status, motivo
):
    return {
        "id": safe_string(project_id),
        "name": safe_string(project_name),
        "branch": PROD_BRANCH,
        "sala": SALA,
        "name_job": safe_string(deploy_job_name),
        "pipeline_id": safe_string(pipeline_id),
        "path_pipeline": safe_string(pipeline_url),
        "status": safe_string(status),
        "motivo": safe_string(motivo)
    }


def add_prod_pending(pendientes, entry):
    existing = pendientes.get("pipelines_pendientes_ambiente_prod", [])
    key = (
        safe_string(entry.get("id")),
        safe_string(entry.get("name_job"))
    )
    for item in existing:
        if (
            safe_string(item.get("id")) == key[0]
            and safe_string(item.get("name_job")) == key[1]
        ):
            print(f"[PENDIENTE YA EXISTE PROD] id={key[0]} job={key[1]}")
            return
    existing.append(entry)
    pendientes["pipelines_pendientes_ambiente_prod"] = existing
    print(
        f"\n[NUEVO PENDIENTE PROD]\n"
        f"  Proyecto : {entry.get('name')}\n"
        f"  Job      : {entry.get('name_job')}\n"
        f"  Motivo   : {entry.get('motivo')}"
    )


# ─────────────────────────────────────────
# Git commit y push
# ─────────────────────────────────────────

def commit_and_push(datos_path, pendientes_path):
    print("")
    print("====================================")
    print("Guardando cambios en repositorio de datos")
    print("====================================")

    run_command(["git", "config", "user.name", GIT_USER_NAME], cwd=CLONE_DIR)
    run_command(["git", "config", "user.email", GIT_USER_EMAIL], cwd=CLONE_DIR)
    run_command(["git", "config", "http.sslVerify", "false"], cwd=CLONE_DIR)

    rel_datos = os.path.relpath(datos_path, CLONE_DIR)
    rel_pendientes = os.path.relpath(pendientes_path, CLONE_DIR)

    run_command(["git", "add", rel_datos, rel_pendientes], cwd=CLONE_DIR)

    status = run_command(
        ["git", "status", "--porcelain", "--", rel_datos, rel_pendientes],
        cwd=CLONE_DIR
    )

    if not status.stdout.strip():
        print("Sin cambios. No se genera commit.")
        return False

    print("Cambios detectados:")
    print(status.stdout.strip())

    commit_msg = (
        f"Ejecucion produccion Sala {SALA} "
        f"pipeline={CI_PIPELINE_ID} [skip ci]"
    )
    run_command(["git", "commit", "-m", commit_msg], cwd=CLONE_DIR)
    run_command(
        ["git", "push", "origin", f"HEAD:{DATA_PROJECT_BRANCH}"],
        cwd=CLONE_DIR
    )
    print("Commit enviado correctamente.")
    return True


# ─────────────────────────────────────────
# Logica principal de ejecucion por sala
# ─────────────────────────────────────────

def process_project(project_entry, datos, pendientes, execution_id):
    """
    Procesa un proyecto de la seccion 'main' del datos_ejecucion.json.

    1. Crea un pipeline nuevo en main.
    2. Espera los jobs deploy-prd* de la sala.
    3. Ejecuta cada uno y lo monitorea hasta que termine.

    Retorna (jobs_ejecutados, jobs_fallidos).
    """
    project_id = safe_string(project_entry.get("id"))
    project_name = safe_string(
        project_entry.get("name") or project_entry.get("path") or project_id
    )

    print("")
    print("====================================")
    print(f"Proyecto : {project_name}")
    print(f"ID       : {project_id}")
    print(f"Sala     : {SALA}")
    print("====================================")

    if not project_id:
        print("SKIP: proyecto sin ID")
        return 0, 0

    # ── 1. Crear pipeline nuevo en main ──
    print("")
    print(f"Creando pipeline de produccion en rama {PROD_BRANCH}...")

    pipeline = create_pipeline(project_id, PROD_BRANCH)

    if not isinstance(pipeline, dict) or pipeline.get("_error") or not pipeline.get("id"):
        motivo = f"No se pudo crear pipeline en rama {PROD_BRANCH}"
        print(f"ERROR: {motivo}")
        add_prod_pending(pendientes, build_prod_pending_entry(
            project_id, project_name, "", "", "", "failed", motivo
        ))
        record = build_prod_execution_record(
            execution_id, project_name, "", "", "PIPELINE_CREATE_FAILED"
        )
        record["finishedAt"] = now_iso()
        upsert_prod_execution(datos, record)
        return 0, 1

    pipeline_id = safe_string(pipeline.get("id"))
    pipeline_url = safe_string(pipeline.get("web_url"))

    print(f"Pipeline productivo creado: id={pipeline_id} url={pipeline_url}")

    # ── 2. Esperar los deploy-prd* de la sala ──
    sala_jobs = wait_for_deploy_jobs(
        project_id=project_id,
        pipeline_id=pipeline_id,
        sala=SALA,
        timeout=PIPELINE_WAIT_TIMEOUT,
        interval=PIPELINE_WAIT_INTERVAL
    )

    if not sala_jobs:
        motivo = (
            f"No se encontraron jobs '{DEPLOY_JOB_PREFIX}*' "
            f"para Sala {SALA} en pipeline {pipeline_id}"
        )
        print(f"ERROR: {motivo}")
        add_prod_pending(pendientes, build_prod_pending_entry(
            project_id, project_name, pipeline_id, "", pipeline_url, "failed", motivo
        ))
        record = build_prod_execution_record(
            execution_id, project_name, pipeline_id, "", "NO_JOB_FOUND"
        )
        record["finishedAt"] = now_iso()
        upsert_prod_execution(datos, record)
        return 0, 1

    print(f"Jobs Sala {SALA} detectados ({len(sala_jobs)}):")
    for j in sala_jobs:
        print(f"  - {j.get('name')} (status={j.get('status')}, id={j.get('id')})")

    jobs_ejecutados = 0
    jobs_fallidos = 0

    # ── 3. Play + monitoreo de cada deploy ──
    for job in sala_jobs:
        job_id = safe_string(job.get("id"))
        job_name = safe_string(job.get("name"))
        job_status = safe_string(job.get("status"))
        job_url = safe_string(job.get("web_url"))

        print("")
        print(f"Ejecutando job: {job_name} (id={job_id}, status_actual={job_status})")

        # Solo se puede hacer play a jobs en estado manual
        if job_status != "manual":
            print(
                f"INFO: job '{job_name}' tiene status '{job_status}'. "
                f"Se registra el estado actual sin ejecutar."
            )
            record = build_prod_execution_record(
                execution_id, project_name, pipeline_id, job_name,
                job_status.upper()
            )
            record["finishedAt"] = now_iso()
            upsert_prod_execution(datos, record)

            if job_status == "success":
                jobs_ejecutados += 1
            else:
                jobs_fallidos += 1
                add_prod_pending(pendientes, build_prod_pending_entry(
                    project_id, project_name, pipeline_id, job_name,
                    job_url, job_status,
                    f"Job en estado {job_status}, no se pudo ejecutar"
                ))
            continue

        # Ejecutar el job
        play_response = play_job(project_id, job_id)

        if play_response.get("_error"):
            motivo = safe_string(play_response.get("raw", "Error al ejecutar job"))
            print(f"ERROR ejecutando job {job_name}: {motivo}")
            jobs_fallidos += 1

            record = build_prod_execution_record(
                execution_id, project_name, pipeline_id, job_name, "FAILED"
            )
            record["finishedAt"] = now_iso()
            upsert_prod_execution(datos, record)

            add_prod_pending(pendientes, build_prod_pending_entry(
                project_id, project_name, pipeline_id, job_name,
                job_url, "failed", motivo
            ))
            continue

        new_status = safe_string(play_response.get("status", "running"))
        played_job_id = safe_string(play_response.get("id") or job_id)

        print(f"OK: job '{job_name}' ejecutado. Nuevo status: {new_status}")

        # Registrar inicio del deploy
        record = build_prod_execution_record(
            execution_id, project_name, pipeline_id, job_name,
            new_status.upper()
        )
        upsert_prod_execution(datos, record)

        # Monitorear hasta que termine
        deploy_success = wait_for_deploy_job(
            project_id=project_id,
            project_name=project_name,
            pipeline_id=pipeline_id,
            job_id=played_job_id,
            job_name=job_name
        )

        if deploy_success:
            jobs_ejecutados += 1

            record = build_prod_execution_record(
                execution_id, project_name, pipeline_id, job_name, "SUCCESS"
            )
            record["finishedAt"] = now_iso()
            upsert_prod_execution(datos, record)

        else:
            jobs_fallidos += 1

            record = build_prod_execution_record(
                execution_id, project_name, pipeline_id, job_name, "FAILED"
            )
            record["finishedAt"] = now_iso()
            upsert_prod_execution(datos, record)

            add_prod_pending(pendientes, build_prod_pending_entry(
                project_id, project_name, pipeline_id, job_name,
                job_url, "failed",
                "El deploy termino con error durante el monitoreo"
            ))

    return jobs_ejecutados, jobs_fallidos


def get_sala_projects(datos):
    """
    Obtiene la lista de proyectos de la sala indicada desde datos_ejecucion.json.
    Busca en datos['main']['sala_a'] o datos['main']['sala_b'].
    """
    sala_key = f"sala_{SALA.lower()}"
    main_section = datos.get("main", {})

    if not isinstance(main_section, dict):
        print("WARN: La seccion 'main' en datos_ejecucion.json no es un objeto.")
        return []

    projects = main_section.get(sala_key, [])

    if not isinstance(projects, list):
        print(f"WARN: datos['main']['{sala_key}'] no es una lista.")
        return []

    return [p for p in projects if project_selected(p.get("id"))]


# ─────────────────────────────────────────
# Main
# ─────────────────────────────────────────

def main():
    validate_env()

    print("====================================")
    print("Ejecucion Produccion")
    print("====================================")
    print(f"CI_API_V4_URL      : {CI_API_V4_URL}")
    print(f"DATA_PROJECT_ID    : {DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH: {DATA_PROJECT_BRANCH}")
    print(f"DATOS_EJECUCION_DIR: {DATOS_EJECUCION_DIR}")
    print(f"DATOS_EJECUCION_FILE: {DATOS_EJECUCION_FILE}")
    print(f"PENDIENTES_FILE    : {PENDIENTES_FILE}")
    print(f"SALA               : {SALA}")
    print(f"ENVIRONMENT        : {ENVIRONMENT}")
    print(f"CI_PIPELINE_ID     : {CI_PIPELINE_ID}")
    print(f"DEPLOY_JOB_PREFIX  : {DEPLOY_JOB_PREFIX}")
    print(f"ORCH_ID_PROYECTOS  : {','.join(sorted(ORCH_ID_PROYECTOS)) or '(todos)'}")
    print(f"PROD_BRANCH        : {PROD_BRANCH}")
    print(f"WAIT TIMEOUT/INTERV: {PIPELINE_WAIT_TIMEOUT}s / {PIPELINE_WAIT_INTERVAL}s")
    print(f"MONITOR_SCRIPT     : {MONITOR_SCRIPT}")

    if not os.path.exists(MONITOR_SCRIPT):
        fail(f"No existe el script de monitoreo: {MONITOR_SCRIPT}")

    clone_datos_orquestador()

    datos = load_datos_ejecucion()
    pendientes = load_pendientes()

    projects = get_sala_projects(datos)

    if ORCH_ID_PROYECTOS:
        main_section = datos.get("main", {}) if isinstance(datos.get("main"), dict) else {}
        ids_en_datos = set()
        for key in ("sala_a", "sala_b"):
            for item in main_section.get(key, []) or []:
                ids_en_datos.add(safe_string(item.get("id")))
        faltantes = sorted(ORCH_ID_PROYECTOS - ids_en_datos)
        if faltantes:
            print(f"WARN: IDs de ORCH_INPUT que NO existen en main.sala_a/sala_b: {faltantes}")
            print(f"      IDs disponibles ({len(ids_en_datos)}): {sorted(ids_en_datos)[:30]}")
        if len(faltantes) == len(ORCH_ID_PROYECTOS):
            fail("Ninguno de los id_proyectos existe en datos_ejecucion.json (main). "
                 "No se ejecuto nada ni se modifico el repo de datos.")

    if not projects:
        print("")
        print(f"WARN: No se encontraron proyectos en Sala {SALA} "
              f"(datos['main']['sala_{SALA.lower()}'])")
        print("Verifica que datos_ejecucion.json tenga la estructura:")
        print("  { \"main\": { \"sala_a\": [...], \"sala_b\": [...] } }")

    execution_id = build_execution_id()

    print("")
    print(f"Execution ID : {execution_id}")
    print(f"Proyectos Sala {SALA}: {len(projects)}")

    total_ejecutados = 0
    total_fallidos = 0

    for project_entry in projects:
        ejecutados, fallidos = process_project(
            project_entry, datos, pendientes, execution_id
        )
        total_ejecutados += ejecutados
        total_fallidos += fallidos

    # Actualizar metadata en datos_ejecucion.json
    metadata = datos.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}

    prod_meta_key = f"ejecucion_produccion_sala_{SALA.lower()}"
    metadata[prod_meta_key] = {
        "execution_id": execution_id,
        "sala": SALA,
        "environment": ENVIRONMENT,
        "ci_pipeline_id": CI_PIPELINE_ID,
        "proyectos_procesados": len(projects),
        "jobs_ejecutados": total_ejecutados,
        "jobs_fallidos": total_fallidos,
        "fecha": now_iso()
    }
    datos["metadata"] = metadata

    # Guardar datos_ejecucion.json actualizado
    datos_path = get_datos_path()
    save_json(datos_path, datos)
    print(f"\ndatos_ejecucion actualizado: {datos_path}")

    # Guardar pendientes actualizado
    pendientes["fecha"] = now_iso()
    pendientes_path = get_pendientes_path()
    save_json(pendientes_path, pendientes)
    print(f"ejecuciones_pendientes actualizado: {pendientes_path}")

    # Commit y push
    commit_and_push(datos_path, pendientes_path)

    # Resumen final
    print("")
    print("====================================")
    print(f"Resumen Sala {SALA}")
    print("====================================")
    print(f"Proyectos procesados : {len(projects)}")
    print(f"Jobs ejecutados      : {total_ejecutados}")
    print(f"Jobs fallidos        : {total_fallidos}")
    print(f"Pendientes prod      : {len(pendientes.get('pipelines_pendientes_ambiente_prod', []))}")

    if total_fallidos > 0:
        print("")
        print(f"WARN: {total_fallidos} job(s) fallaron. Revisa ejecuciones_pendientes.json")
        sys.exit(1)


if __name__ == "__main__":
    main()
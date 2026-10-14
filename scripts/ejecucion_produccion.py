#!/usr/bin/env python3
"""
ejecucion_produccion.py

Ejecuta el despliegue productivo de UN job de deploy de un proyecto
(un job por proyecto y cluster, generado en production-child.yml).

Flujo:
  1. El job 'launch-pipeline' (lanzar_pipelines_produccion.py) ya creo el
     pipeline nuevo de cada proyecto en main y dejo los IDs en el artefacto
     launched_pipelines.json. Este script NO crea pipelines.
  2. Lee el pipeline del proyecto desde ese artefacto. Si no existe usa el
     ultimo pipeline de main del proyecto.
  3. Busca el job DEPLOY_JOB_NAME (nombre exacto, ej: deploy-prd-8 o
     deploy-prdsb-1) en el pipeline y en sus child pipelines downstream
     (bridges, de forma recursiva, incluso si el downstream es de otro proyecto).
     Espera a que el job exista y quede disponible (manual).
  4. Si lo encuentra en estado manual, lo ejecuta (play) en el proyecto/pipeline
     donde vive el job.
  5. Registra el resultado en datos_ejecucion.json (prod_executions) y los
     fallidos en ejecuciones_pendientes.json.
  6. Hace commit y push al repositorio de datos.

Si DEPLOY_JOB_NAME viene vacio (compatibilidad) se buscan los jobs deploy-prd*
de la sala: Sala B si el nombre contiene 'prdsb', Sala A en caso contrario.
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


# -----------------------------------------
# Configuracion desde variables de entorno
# -----------------------------------------

ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
CI_PIPELINE_ID = os.getenv("CI_PIPELINE_ID", "local").strip()
PROJECT_ID = os.getenv("PROJECT_ID", "").strip()
PROJECT_NAME = os.getenv("PROJECT_NAME", "").strip()
DEPLOY_JOB_NAME = os.getenv("DEPLOY_JOB_NAME", "").strip()
DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()
PENDIENTES_FILE = os.getenv("PENDIENTES_FILE", "ejecuciones_pendientes.json").strip()

# Artefacto generado por launch-pipeline con los pipelines creados por proyecto
LAUNCHED_PIPELINES_FILE = os.getenv("LAUNCHED_PIPELINES_FILE", "launched_pipelines.json").strip()

SALA = os.getenv("SALA", "").strip().upper()
ENVIRONMENT = os.getenv("ENVIRONMENT", "produccion").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_prod").strip()

# Prefijo de jobs productivos (solo para el modo compatibilidad sin DEPLOY_JOB_NAME)
DEPLOY_JOB_PREFIX = "deploy-prd"

# Rama de produccion en los proyectos destino
PROD_BRANCH = "main"

# Espera de la aparicion del job (puede estar en un child pipeline downstream)
PIPELINE_POLL_SECONDS = int(os.getenv("PIPELINE_POLL_SECONDS", "15"))
PIPELINE_POLL_RETRIES = int(os.getenv("PIPELINE_POLL_RETRIES", "120"))
MAX_DOWNSTREAM_DEPTH = int(os.getenv("MAX_DOWNSTREAM_DEPTH", "5"))

# Estados de pipeline que ya no cambian solos (manual espera accion del usuario)
SETTLED_PIPELINE_STATUSES = {"success", "failed", "canceled", "cancelled", "skipped", "manual"}
# Estados de job que indican que ya arranco o esta por arrancar
RUNNING_JOB_STATUSES = {"pending", "running", "waiting_for_resource", "preparing", "scheduled"}


# -----------------------------------------
# Utilidades generales
# -----------------------------------------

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


# -----------------------------------------
# GitLab API
# -----------------------------------------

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


def gitlab_list_safe(path, extra_params=None):
    """
    Igual que gitlab_get_all_pages pero tolerante a errores (403/404, etc.):
    nunca termina el proceso y devuelve lo que alcanzo a leer.
    Util para pipelines downstream de proyectos a los que quiza no hay acceso.
    """
    extra_params = extra_params or {}
    page = 1
    items = []
    while True:
        params = dict(extra_params)
        params["per_page"] = 100
        params["page"] = page
        data = gitlab_get(path, params=params, allow_error=True)
        if not isinstance(data, list) or not data:
            break
        items.extend(data)
        page += 1
    return items


def get_project_info(project_id):
    return gitlab_get(f"projects/{encode_gitlab_id(project_id)}")


def create_pipeline(project_id, branch):
    """
    Crea un nuevo pipeline en el proyecto para la rama indicada.
    Retorna el objeto pipeline o None si fallo.
    (Lo usa launch-pipeline: lanzar_pipelines_produccion.py)
    """
    print(f"Creando pipeline en proyecto={project_id} rama={branch}")
    response = gitlab_post(
        f"projects/{encode_gitlab_id(project_id)}/pipeline",
        data={"ref": branch},
        allow_error=True
    )
    if response.get("_error"):
        print(f"ERROR creando pipeline: {response.get('raw', '')}")
        return None
    pipeline_id = safe_string(response.get("id"))
    pipeline_url = safe_string(response.get("web_url"))
    pipeline_status = safe_string(response.get("status"))
    print(f"Pipeline creado: id={pipeline_id} status={pipeline_status} url={pipeline_url}")
    return response


def get_latest_pipeline(project_id, branch):
    """
    Retorna el pipeline mas reciente del proyecto en la rama indicada.
    Solo se usa como respaldo si no existe el artefacto de launch-pipeline.
    """
    pipelines = gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}/pipelines",
        params={"ref": branch, "per_page": 1, "order_by": "id", "sort": "desc"},
        allow_error=True
    )
    if not isinstance(pipelines, list) or not pipelines:
        return None
    return pipelines[0]


def play_job(project_id, job_id):
    """
    Ejecuta (play) un job manual en GitLab.
    Retorna el objeto job actualizado o dict con _error.
    """
    return gitlab_post(
        f"projects/{encode_gitlab_id(project_id)}/jobs/{encode_gitlab_id(job_id)}/play",
        allow_error=True
    )


# -----------------------------------------
# Busqueda de jobs (pipeline + child pipelines downstream)
# -----------------------------------------

def collect_pipeline_tree(project_id, pipeline_id, depth=0, visited=None):
    """
    Recorre un pipeline y todos sus child/downstream pipelines (via bridges).

    Retorna (jobs, statuses):
      - jobs: lista de jobs; cada uno anotado con _project_id y _pipeline_id
        (proyecto y pipeline donde realmente vive el job).
      - statuses: estados de los pipelines recorridos (y 'running' si hay un
        bridge cuyo downstream aun no se crea).
    """
    if visited is None:
        visited = set()

    key = (safe_string(project_id), safe_string(pipeline_id))
    if key in visited or depth > MAX_DOWNSTREAM_DEPTH:
        return [], []
    visited.add(key)

    base = f"projects/{encode_gitlab_id(project_id)}/pipelines/{encode_gitlab_id(pipeline_id)}"

    statuses = []
    info = gitlab_get(base, allow_error=True)
    if isinstance(info, dict) and not info.get("_error"):
        statuses.append(safe_string(info.get("status")).lower())

    jobs = []
    for job in gitlab_list_safe(f"{base}/jobs"):
        job["_project_id"] = safe_string(project_id)
        job["_pipeline_id"] = safe_string(pipeline_id)
        jobs.append(job)

    for bridge in gitlab_list_safe(f"{base}/bridges"):
        downstream = bridge.get("downstream_pipeline")

        if not isinstance(downstream, dict) or not downstream.get("id"):
            bridge_status = safe_string(bridge.get("status")).lower()
            if bridge_status not in SETTLED_PIPELINE_STATUSES:
                # El bridge aun no creo su pipeline downstream
                statuses.append("running")
            continue

        downstream_project = downstream.get("project_id") or project_id
        sub_jobs, sub_statuses = collect_pipeline_tree(
            downstream_project, downstream.get("id"), depth + 1, visited
        )
        jobs.extend(sub_jobs)
        statuses.extend(sub_statuses)

    return jobs, statuses


def is_deploy_prd_job(job_name):
    """
    Retorna True si el nombre del job comienza con 'deploy-prd'.
    """
    return safe_string(job_name).lower().startswith(DEPLOY_JOB_PREFIX)


def classify_job_sala(job_name):
    """
    Clasifica un job deploy-prd* en sala A o sala B (solo modo compatibilidad).
      - Sala B: el nombre contiene 'prdsb' (ej: deploy-prdsb-4)
      - Sala A: el nombre NO contiene 'prdsb' (ej: deploy-prd4)
    """
    name = safe_string(job_name).lower()
    if "prdsb" in name:
        return "B"
    return "A"


def find_target_jobs(jobs, sala):
    """
    Jobs que debe ejecutar este job de deploy.

    - Con DEPLOY_JOB_NAME: coincidencia exacta de nombre (sin importar mayusculas),
      en el pipeline o en cualquier child pipeline downstream.
    - Sin DEPLOY_JOB_NAME: todos los deploy-prd* de la sala (compatibilidad).
    """
    if DEPLOY_JOB_NAME:
        expected = DEPLOY_JOB_NAME.lower()
        return [j for j in jobs if safe_string(j.get("name")).lower() == expected]

    return [
        j for j in jobs
        if is_deploy_prd_job(j.get("name")) and classify_job_sala(j.get("name")) == sala
    ]


def wait_for_target_jobs(project_id, pipeline_id, sala):
    """
    Espera a que aparezca el job buscado y quede disponible para ejecutarse.

    El job puede vivir en un child pipeline downstream que se crea despues de
    que arranca el pipeline raiz, y puede estar en 'created' mientras las etapas
    previas terminan. Se hace polling hasta que:
      - el job exista y ya no este en 'created', o
      - todos los pipelines recorridos esten estables (terminados o en manual)
        durante 2 lecturas seguidas sin que aparezca el job, o
      - se agoten los reintentos.

    Retorna (targets, all_jobs).
    """
    label = DEPLOY_JOB_NAME or f"{DEPLOY_JOB_PREFIX}* (Sala {sala})"
    print(
        f"Buscando job '{label}' en pipeline {pipeline_id} y sus downstream "
        f"(max {PIPELINE_POLL_RETRIES} intentos cada {PIPELINE_POLL_SECONDS}s)"
    )

    stable_reads = 0
    targets = []
    all_jobs = []

    for attempt in range(1, PIPELINE_POLL_RETRIES + 1):
        all_jobs, statuses = collect_pipeline_tree(project_id, pipeline_id)
        targets = find_target_jobs(all_jobs, sala)

        pipelines_estables = bool(statuses) and all(
            s in SETTLED_PIPELINE_STATUSES for s in statuses
        )
        listos = [j for j in targets if safe_string(j.get("status")).lower() != "created"]

        print(
            f"  Intento {attempt}/{PIPELINE_POLL_RETRIES} - jobs={len(all_jobs)} "
            f"encontrados={len(targets)} disponibles={len(listos)} "
            f"pipelines={sorted(set(statuses))}"
        )

        if targets and len(listos) == len(targets):
            return targets, all_jobs

        if pipelines_estables:
            stable_reads += 1
            if stable_reads >= 2:
                print("Pipelines estables y el job no esta disponible. Se deja de esperar.")
                return targets, all_jobs
        else:
            stable_reads = 0

        time.sleep(PIPELINE_POLL_SECONDS)

    print(f"WARN: se agotaron los reintentos buscando el job '{label}'")
    return targets, all_jobs


# -----------------------------------------
# Pipeline lanzado por launch-pipeline
# -----------------------------------------

def load_launched_pipelines():
    """
    Lee el artefacto launched_pipelines.json generado por launch-pipeline.
    Retorna dict {project_id: {pipeline_id, pipeline_url, status, error}}.
    """
    if not os.path.isfile(LAUNCHED_PIPELINES_FILE):
        print(f"WARN: no existe el artefacto {LAUNCHED_PIPELINES_FILE}")
        return {}
    try:
        with open(LAUNCHED_PIPELINES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"WARN: no se pudo leer {LAUNCHED_PIPELINES_FILE}: {exc}")
        return {}
    pipelines = data.get("pipelines") if isinstance(data, dict) else None
    return pipelines if isinstance(pipelines, dict) else {}


def resolve_root_pipeline(project_id):
    """
    Retorna (pipeline, motivo_error).
    El pipeline se toma del artefacto de launch-pipeline; si no esta, se usa
    como respaldo el ultimo pipeline de la rama main del proyecto.
    """
    launched = load_launched_pipelines().get(project_id)

    if isinstance(launched, dict):
        if launched.get("pipeline_id"):
            return {
                "id": launched.get("pipeline_id"),
                "web_url": launched.get("pipeline_url", ""),
            }, ""
        return None, safe_string(launched.get("error")) or "launch-pipeline no creo el pipeline"

    print(
        f"WARN: proyecto {project_id} no esta en {LAUNCHED_PIPELINES_FILE}. "
        f"Se usa el ultimo pipeline de {PROD_BRANCH}."
    )
    latest = get_latest_pipeline(project_id, PROD_BRANCH)
    if latest:
        return latest, ""
    return None, f"No se encontro pipeline lanzado ni previo en rama {PROD_BRANCH}"


# -----------------------------------------
# Git helpers
# -----------------------------------------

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


# -----------------------------------------
# JSON helpers
# -----------------------------------------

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


# -----------------------------------------
# Registro en datos_ejecucion.json
# -----------------------------------------

def build_execution_id():
    """
    Genera un ID de ejecucion unico basado en pipeline ID y timestamp.
    Formato: ORCH-{CI_PIPELINE_ID}-{YYYYMMDDHHMMSS}
    """
    ts = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    return f"ORCH-{CI_PIPELINE_ID}-{ts}"


def build_prod_execution_record(
    execution_id, project_name, pipeline_id, pipeline_url, deploy_job_name, status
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
        "pipelineUrl": safe_string(pipeline_url),
        "deployJob": safe_string(deploy_job_name),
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


# -----------------------------------------
# Pendientes productivos
# -----------------------------------------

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


# -----------------------------------------
# Git commit y push
# -----------------------------------------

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


# -----------------------------------------
# Logica principal de ejecucion
# -----------------------------------------

def job_pipeline_info(job, root_pipeline_id, root_pipeline_url):
    """
    Pipeline donde vive realmente el job (puede ser un child downstream).
    """
    pipeline = job.get("pipeline")
    if isinstance(pipeline, dict) and pipeline.get("id"):
        return (
            safe_string(pipeline.get("id")),
            safe_string(pipeline.get("web_url")) or root_pipeline_url,
        )
    return safe_string(job.get("_pipeline_id")) or root_pipeline_id, root_pipeline_url


def process_project(project_entry, datos, pendientes, execution_id):
    """
    Procesa un proyecto de la seccion 'main' del datos_ejecucion.json.
    Busca el job de deploy (DEPLOY_JOB_NAME) en el pipeline lanzado por
    launch-pipeline y en sus child pipelines downstream, y lo ejecuta.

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
    print(f"Job      : {DEPLOY_JOB_NAME or '(deploy-prd* de la sala)'}")
    print("====================================")

    if not project_id:
        print("SKIP: proyecto sin ID")
        return 0, 0

    # Paso 1: pipeline lanzado por launch-pipeline
    pipeline, motivo = resolve_root_pipeline(project_id)

    if not pipeline:
        print(f"SKIP: {motivo}")
        add_prod_pending(pendientes, build_prod_pending_entry(
            project_id, project_name, "", DEPLOY_JOB_NAME, "", "failed", motivo
        ))
        upsert_prod_execution(datos, build_prod_execution_record(
            execution_id, project_name, "", "", DEPLOY_JOB_NAME, "FAILED"
        ))
        return 0, 1

    pipeline_id = safe_string(pipeline.get("id"))
    pipeline_url = safe_string(pipeline.get("web_url"))
    print(f"Pipeline: id={pipeline_id} url={pipeline_url}")

    # Paso 2: esperar y buscar el job (pipeline raiz + downstream)
    sala_jobs, all_jobs = wait_for_target_jobs(project_id, pipeline_id, SALA)

    print(f"Total jobs vistos (incluye downstream): {len(all_jobs)}")
    for j in all_jobs:
        print(
            f"  - {j.get('name')} (status={j.get('status')}, "
            f"proyecto={j.get('_project_id')}, pipeline={j.get('_pipeline_id')})"
        )

    if not sala_jobs:
        motivo = (
            f"No se encontro el job '{DEPLOY_JOB_NAME or DEPLOY_JOB_PREFIX + '*'}' "
            f"para Sala {SALA} en pipeline {pipeline_id} ni en sus child pipelines"
        )
        print(f"SKIP: {motivo}")
        add_prod_pending(pendientes, build_prod_pending_entry(
            project_id, project_name, pipeline_id, DEPLOY_JOB_NAME, pipeline_url, "failed", motivo
        ))
        upsert_prod_execution(datos, build_prod_execution_record(
            execution_id, project_name, pipeline_id, pipeline_url, DEPLOY_JOB_NAME, "NO_JOB_FOUND"
        ))
        return 0, 1

    print(f"Jobs detectados ({len(sala_jobs)}):")
    for j in sala_jobs:
        print(
            f"  - {j.get('name')} (status={j.get('status')}, id={j.get('id')}, "
            f"proyecto={j.get('_project_id')}, pipeline={j.get('_pipeline_id')})"
        )

    jobs_ejecutados = 0
    jobs_fallidos = 0

    for job in sala_jobs:
        job_id = safe_string(job.get("id"))
        job_name = safe_string(job.get("name"))
        job_status = safe_string(job.get("status")).lower()
        job_url = safe_string(job.get("web_url"))
        job_project_id = safe_string(job.get("_project_id")) or project_id
        job_pipeline_id, job_pipeline_url = job_pipeline_info(job, pipeline_id, pipeline_url)

        print("")
        print(
            f"Job: {job_name} (id={job_id}, status_actual={job_status}, "
            f"proyecto={job_project_id}, pipeline={job_pipeline_id})"
        )

        # Ya termino bien: solo se registra
        if job_status == "success":
            print(f"INFO: job '{job_name}' ya tiene status 'success'. Se registra sin re-ejecutar.")
            record = build_prod_execution_record(
                execution_id, project_name, job_pipeline_id, job_pipeline_url, job_name, "SUCCESS"
            )
            record["finishedAt"] = now_iso()
            upsert_prod_execution(datos, record)
            jobs_ejecutados += 1
            continue

        # Ya esta corriendo o por arrancar: no se vuelve a lanzar
        if job_status in RUNNING_JOB_STATUSES:
            print(f"INFO: job '{job_name}' ya esta en '{job_status}'. Se registra sin re-ejecutar.")
            upsert_prod_execution(datos, build_prod_execution_record(
                execution_id, project_name, job_pipeline_id, job_pipeline_url, job_name,
                job_status.upper()
            ))
            jobs_ejecutados += 1
            continue

        # Solo un job manual se puede ejecutar con play
        if job_status != "manual":
            motivo = f"Job en estado '{job_status}': no se puede ejecutar (se esperaba 'manual')"
            print(f"WARN: {motivo}")
            record = build_prod_execution_record(
                execution_id, project_name, job_pipeline_id, job_pipeline_url, job_name,
                job_status.upper() or "UNKNOWN"
            )
            record["finishedAt"] = now_iso()
            upsert_prod_execution(datos, record)
            jobs_fallidos += 1
            add_prod_pending(pendientes, build_prod_pending_entry(
                project_id, project_name, job_pipeline_id, job_name,
                job_url, job_status, motivo
            ))
            continue

        # Ejecutar el job en el proyecto/pipeline donde vive
        play_response = play_job(job_project_id, job_id)

        if play_response.get("_error"):
            motivo = safe_string(play_response.get("raw", "Error al ejecutar job"))
            print(f"ERROR ejecutando job {job_name}: {motivo}")
            jobs_fallidos += 1
            record = build_prod_execution_record(
                execution_id, project_name, job_pipeline_id, job_pipeline_url, job_name, "FAILED"
            )
            record["finishedAt"] = now_iso()
            upsert_prod_execution(datos, record)
            add_prod_pending(pendientes, build_prod_pending_entry(
                project_id, project_name, job_pipeline_id, job_name,
                job_url, "failed", motivo
            ))
        else:
            new_status = safe_string(play_response.get("status", "running"))
            print(f"OK: job '{job_name}' ejecutado. Nuevo status: {new_status}")
            jobs_ejecutados += 1
            upsert_prod_execution(datos, build_prod_execution_record(
                execution_id, project_name, job_pipeline_id, job_pipeline_url, job_name,
                new_status.upper()
            ))

    return jobs_ejecutados, jobs_fallidos


def get_sala_projects(datos):
    sala_key = f"sala_{SALA.lower()}"
    projects = datos.get("main", {}).get(sala_key, [])

    if PROJECT_ID:
        return [
            project for project in projects
            if safe_string(project.get("id")) == PROJECT_ID
        ]

    return projects


# -----------------------------------------
# Main
# -----------------------------------------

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
    print(f"LAUNCHED_PIPELINES : {LAUNCHED_PIPELINES_FILE}")
    print(f"SALA               : {SALA}")
    print(f"ENVIRONMENT        : {ENVIRONMENT}")
    print(f"CI_PIPELINE_ID     : {CI_PIPELINE_ID}")
    print(f"PROJECT_ID         : {PROJECT_ID or '(todos)'}")
    print(f"DEPLOY_JOB_NAME    : {DEPLOY_JOB_NAME or '(deploy-prd* de la sala)'}")
    print(f"PROD_BRANCH        : {PROD_BRANCH}")

    clone_datos_orquestador()

    datos = load_datos_ejecucion()
    pendientes = load_pendientes()

    projects = get_sala_projects(datos)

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

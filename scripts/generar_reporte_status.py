#!/usr/bin/env python3

import json
import os
import re
import ssl
import sys
import shutil
import subprocess
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()

PENDIENTES_FILE = os.getenv("PENDIENTES_FILE", "ejecuciones_pendientes.json").strip()

REPORTES_DIR = os.getenv("REPORTES_DIR", "reportes").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_status").strip()

TARGET_BRANCH = os.getenv("TARGET_BRANCH", "").strip().lower()

CI_PIPELINE_ID = os.getenv("CI_PIPELINE_ID", "local").strip()
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()
CI_COMMIT_BRANCH = os.getenv("CI_COMMIT_BRANCH", TARGET_BRANCH).strip()

# Si SKIP_STATUS=true se marcan todos los proyectos como pasados y el job termina exitosamente
SKIP_STATUS = os.getenv("SKIP_STATUS", "false").strip().lower() == "true"

# Si FAIL_ON_PENDING=false el job termina exitosamente aunque haya pendientes (util en dev sin MR)
FAIL_ON_PENDING = os.getenv("FAIL_ON_PENDING", "true").strip().lower() != "false"

# Archivo JSON con proyectos que no necesitan ser considerados en pendientes
# Ruta relativa dentro del repo de datos, ej: "config/proyectos_excluidos.json"
PROYECTOS_EXCLUIDOS_FILE = os.getenv(
    "PROYECTOS_EXCLUIDOS_FILE",
    "config/proyectos_excluidos.json"
).strip()

# Identificador del comentario del orquestador en el MR (para no crear duplicados)
MR_COMMENT_MARKER = "<!-- orquestador-reports-status -->"

COMMIT_MESSAGE = os.getenv(
    "COMMIT_MESSAGE_REPORTE_STATUS",
    "Genera reporte status pipelines [skip ci]"
).strip()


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


def filtrar_datos_por_ids(datos):
    """
    Devuelve una copia de datos_ejecucion solo con los proyectos de id_proyectos.
    No modifica el archivo original (este script solo lee).
    """
    if not ORCH_ID_PROYECTOS:
        return datos

    filtrado = dict(datos)

    prev = datos.get("prev_enviroments", [])
    if isinstance(prev, list):
        filtrado["prev_enviroments"] = [
            p for p in prev if project_selected(p.get("id"))
        ]

    main_section = datos.get("main", {})
    if isinstance(main_section, dict):
        main_filtrado = dict(main_section)
        for key in ("projects", "sala_a", "sala_b"):
            if isinstance(main_section.get(key), list):
                main_filtrado[key] = [
                    p for p in main_section[key] if project_selected(p.get("id"))
                ]
        filtrado["main"] = main_filtrado

    print(f"Filtro id_proyectos activo: {sorted(ORCH_ID_PROYECTOS)}")
    return filtrado


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def validate_env():
    if not ACCESS_TOKEN:
        fail("Falta ACCESS_TOKEN")
    if not CI_API_V4_URL:
        fail("Falta CI_API_V4_URL")
    if not DATA_PROJECT_ID:
        fail("Falta DATA_PROJECT_ID")
    if not DATA_PROJECT_BRANCH:
        fail("Falta DATA_PROJECT_BRANCH")
    if not DATOS_EJECUCION_DIR:
        fail("Falta DATOS_EJECUCION_DIR")
    if not DATOS_EJECUCION_FILE:
        fail("Falta DATOS_EJECUCION_FILE")
    if not PENDIENTES_FILE:
        fail("Falta PENDIENTES_FILE")


def safe_string(value):
    if value is None:
        return ""
    return str(value).replace("\n", " ").replace("\r", " ").strip()


def encode_gitlab_id(value):
    value = safe_string(value)
    if value.isdigit():
        return value
    return urllib.parse.quote(value, safe="")


def build_url(path, params=None):
    if params is None:
        params = {}
    url = f"{CI_API_V4_URL}/{path.lstrip('/')}"
    if params:
        query = urllib.parse.urlencode(params)
        url = f"{url}?{query}"
    return url


def parse_gitlab_error(raw_error):
    raw_error = safe_string(raw_error)
    if not raw_error:
        return "Error desconocido"
    try:
        data = json.loads(raw_error)
    except Exception:
        return raw_error
    message = data.get("message")
    if isinstance(message, str):
        return message
    if isinstance(message, dict):
        parts = []
        for key, value in message.items():
            if isinstance(value, list):
                values = ", ".join([safe_string(item) for item in value])
                parts.append(f"{key}: {values}")
            else:
                parts.append(f"{key}: {safe_string(value)}")
        return " | ".join(parts)
    return raw_error


def gitlab_request(method, path, params=None, data=None, allow_error=False):
    url = build_url(path, params)
    headers = {"PRIVATE-TOKEN": ACCESS_TOKEN}
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, context=ssl._create_unverified_context()) as response:
            raw = response.read().decode("utf-8")
            if not raw:
                return {}
            return json.loads(raw)
    except urllib.error.HTTPError as error:
        raw_error = error.read().decode("utf-8", errors="replace")
        motivo = parse_gitlab_error(raw_error)
        print(f"\nERROR HTTP GitLab | METHOD: {method} | URL: {url} | STATUS: {error.code}")
        print(raw_error)
        if allow_error:
            return {"_error": True, "status_code": error.code, "motivo": motivo, "raw_error": raw_error}
        sys.exit(1)
    except urllib.error.URLError as error:
        motivo = safe_string(error)
        print(f"\nERROR conexion GitLab | METHOD: {method} | URL: {url}")
        print(motivo)
        if allow_error:
            return {"_error": True, "status_code": "", "motivo": motivo, "raw_error": motivo}
        sys.exit(1)
    except json.JSONDecodeError:
        motivo = "GitLab no regreso JSON valido"
        print(f"\nERROR: {motivo} | METHOD: {method} | URL: {url}")
        if allow_error:
            return {"_error": True, "status_code": "", "motivo": motivo, "raw_error": motivo}
        sys.exit(1)


def gitlab_get(path, params=None, allow_error=False):
    return gitlab_request("GET", path, params=params, allow_error=allow_error)


def gitlab_post(path, data=None, allow_error=False):
    return gitlab_request("POST", path, data=data, allow_error=allow_error)


def gitlab_put(path, data=None, allow_error=False):
    return gitlab_request("PUT", path, data=data, allow_error=allow_error)


def gitlab_get_all_pages(path, extra_params=None):
    if extra_params is None:
        extra_params = {}
    page = 1
    items = []
    while True:
        params = dict(extra_params)
        params["per_page"] = 100
        params["page"] = page
        data = gitlab_get(path, params=params)
        if not isinstance(data, list):
            print("ERROR: La respuesta de GitLab no fue una lista")
            print(json.dumps(data, indent=2, ensure_ascii=False))
            sys.exit(1)
        if not data:
            break
        items.extend(data)
        page += 1
    return items


# ─────────────────────────────────────────
# GitLab API helpers
# ─────────────────────────────────────────

def get_project(project_id):
    return gitlab_get(f"projects/{encode_gitlab_id(project_id)}")


def get_pipeline(project_id, pipeline_id):
    return gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}/pipelines/{encode_gitlab_id(pipeline_id)}",
        allow_error=True
    )


def get_pipeline_jobs(project_id, pipeline_id):
    return gitlab_get_all_pages(
        f"projects/{encode_gitlab_id(project_id)}/pipelines/{encode_gitlab_id(pipeline_id)}/jobs"
    )


def get_job(project_id, job_id):
    return gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}/jobs/{encode_gitlab_id(job_id)}",
        allow_error=True
    )


# ─────────────────────────────────────────
# MR helpers
# ─────────────────────────────────────────

def find_mr_for_branch(project_id, branch):
    """
    Busca el MR abierto cuyo source_branch coincide con la rama actual.
    Retorna el primer MR encontrado o None.
    """
    if not project_id or not branch:
        return None
    mrs = gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}/merge_requests",
        params={"state": "opened", "source_branch": branch, "per_page": 5},
        allow_error=True
    )
    if not isinstance(mrs, list) or not mrs:
        return None
    return mrs[0]


def get_mr_notes(project_id, mr_iid):
    return gitlab_get_all_pages(
        f"projects/{encode_gitlab_id(project_id)}/merge_requests/{mr_iid}/notes"
    )


def find_existing_comment(project_id, mr_iid):
    """
    Busca el comentario previo del orquestador en el MR.
    Retorna el note_id si existe, o None.
    """
    notes = get_mr_notes(project_id, mr_iid)
    for note in notes:
        body = safe_string(note.get("body", ""))
        if MR_COMMENT_MARKER in body:
            return note.get("id")
    return None


def create_mr_comment(project_id, mr_iid, body):
    result = gitlab_post(
        f"projects/{encode_gitlab_id(project_id)}/merge_requests/{mr_iid}/notes",
        data={"body": body},
        allow_error=True
    )
    if result and not result.get("_error"):
        print(f"Comentario creado en MR !{mr_iid}")
    else:
        print(f"WARN: No se pudo crear comentario en MR !{mr_iid}")
    return result


def update_mr_comment(project_id, mr_iid, note_id, body):
    result = gitlab_put(
        f"projects/{encode_gitlab_id(project_id)}/merge_requests/{mr_iid}/notes/{note_id}",
        data={"body": body},
        allow_error=True
    )
    if result and not result.get("_error"):
        print(f"Comentario actualizado en MR !{mr_iid} (note_id={note_id})")
    else:
        print(f"WARN: No se pudo actualizar comentario en MR !{mr_iid}")
    return result


def upsert_mr_comment(project_id, mr_iid, body):
    """
    Actualiza el comentario existente del orquestador o crea uno nuevo.
    """
    note_id = find_existing_comment(project_id, mr_iid)
    if note_id:
        update_mr_comment(project_id, mr_iid, note_id, body)
    else:
        create_mr_comment(project_id, mr_iid, body)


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
            raise RuntimeError("Error ejecutando comando: " + " ".join(command))
    return result


def build_authenticated_repo_url(http_url_to_repo):
    if not http_url_to_repo:
        fail("El proyecto datos_orquestador no regreso http_url_to_repo")
    parsed = urllib.parse.urlsplit(http_url_to_repo)
    token = urllib.parse.quote(ACCESS_TOKEN, safe="")
    netloc = f"oauth2:{token}@{parsed.netloc}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def clone_datos_orquestador():
    project = get_project(DATA_PROJECT_ID)
    project_name = safe_string(project.get("name"))
    project_path = safe_string(project.get("path_with_namespace"))
    http_url_to_repo = safe_string(project.get("http_url_to_repo"))

    print("\n====================================")
    print("Clonando datos_orquestador")
    print("====================================")
    print(f"ID: {DATA_PROJECT_ID}")
    print(f"Nombre: {project_name}")
    print(f"Path: {project_path}")
    print(f"Rama: {DATA_PROJECT_BRANCH}")

    if os.path.exists(CLONE_DIR):
        shutil.rmtree(CLONE_DIR)

    repo_url = build_authenticated_repo_url(http_url_to_repo)
    run_command(["git", "-c", "http.sslVerify=false", "clone",
                 "--branch", DATA_PROJECT_BRANCH, "--single-branch", repo_url, CLONE_DIR])


# ─────────────────────────────────────────
# Rutas de archivos
# ─────────────────────────────────────────

def get_datos_ejecucion_path():
    return os.path.join(CLONE_DIR, DATOS_EJECUCION_DIR, DATOS_EJECUCION_FILE)


def get_pendientes_path():
    return os.path.join(CLONE_DIR, PENDIENTES_FILE)


def get_reportes_dir():
    return os.path.join(CLONE_DIR, REPORTES_DIR)


def get_proyectos_excluidos_path():
    return os.path.join(CLONE_DIR, PROYECTOS_EXCLUIDOS_FILE)


# ─────────────────────────────────────────
# JSON helpers
# ─────────────────────────────────────────

def load_json_file(path, default_value=None):
    if not os.path.exists(path):
        if default_value is not None:
            return default_value
        fail(f"No existe archivo: {path}")
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def save_json_file(path, data):
    parent_dir = os.path.dirname(path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=2, ensure_ascii=False)
        file.write("\n")


def load_datos_ejecucion():
    return load_json_file(get_datos_ejecucion_path())


def load_pendientes():
    pendientes_path = get_pendientes_path()
    default_value = {
        "proyecto": "",
        "fecha": "",
        "pipelines_pendientes_ambiente_prev": [],
        "pipelines_pendientes_ambiente_prod": []
    }
    data = load_json_file(pendientes_path, default_value=default_value)
    if not isinstance(data.get("pipelines_pendientes_ambiente_prev"), list):
        data["pipelines_pendientes_ambiente_prev"] = []
    if not isinstance(data.get("pipelines_pendientes_ambiente_prod"), list):
        data["pipelines_pendientes_ambiente_prod"] = []
    return data


def load_proyectos_excluidos():
    """
    Carga la lista de proyectos excluidos del reporte.
    El archivo debe tener el formato:
    {
      "excluidos": ["nombre-proyecto-1", "nombre-proyecto-2"]
    }
    Retorna un set con los nombres en minusculas.
    """
    path = get_proyectos_excluidos_path()
    data = load_json_file(path, default_value={"excluidos": []})
    excluidos = data.get("excluidos", [])
    if not isinstance(excluidos, list):
        excluidos = []
    result = set(safe_string(p).lower() for p in excluidos if p)
    if result:
        print(f"Proyectos excluidos del reporte ({len(result)}): {', '.join(sorted(result))}")
    return result


def save_pendientes(data):
    data["fecha"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_json_file(get_pendientes_path(), data)
    print(f"\nejecuciones_pendientes actualizado:\n{get_pendientes_path()}")


# ─────────────────────────────────────────
# Status helpers
# ─────────────────────────────────────────

def clean_url(value):
    value = safe_string(value)
    if not value:
        return ""
    match = re.search(r"https?://[^\"'<>\s]+", value)
    url = match.group(0) if match else value
    return url.strip().strip('"').strip("'").rstrip(",").rstrip('"').rstrip("'")


def extract_pipeline_id_from_url(url):
    url = clean_url(url)
    if not url:
        return ""
    match = re.search(r"/-/pipelines/(\d+)", url) or re.search(r"/pipelines/(\d+)", url)
    return match.group(1) if match else ""


def extract_job_id_from_url(url):
    url = clean_url(url)
    if not url:
        return ""
    match = re.search(r"/-/jobs/(\d+)", url) or re.search(r"/jobs/(\d+)", url)
    return match.group(1) if match else ""


def status_category(status):
    status = safe_string(status).lower()
    if status == "success":
        return "success"
    if status in ["created", "pending", "running", "preparing",
                  "waiting_for_resource", "manual", "scheduled"]:
        return "pending"
    if status in ["failed", "canceled", "cancelled", "skipped"]:
        return "failed"
    if not status:
        return "unknown"
    return "other"


def status_emoji(status):
    category = status_category(status)
    if category == "success":
        return "🟢"
    if category == "pending":
        return "🟡"
    if category == "failed":
        return "🔴"
    return "⚪"


def get_failed_jobs_reason(project_id, pipeline_id):
    if not pipeline_id:
        return "No se pudo determinar pipeline_id"
    jobs = get_pipeline_jobs(project_id, pipeline_id)
    failed_jobs = [
        {
            "name": safe_string(job.get("name")),
            "status": safe_string(job.get("status")),
            "failure_reason": safe_string(job.get("failure_reason"))
        }
        for job in jobs
        if safe_string(job.get("status")).lower() in ["failed", "canceled", "cancelled"]
    ]
    if not failed_jobs:
        return "Pipeline fallido sin jobs fallidos visibles"
    parts = []
    for job in failed_jobs:
        job_name = job["name"] or "job_desconocido"
        job_status = job["status"] or "failed"
        failure_reason = job["failure_reason"]
        if failure_reason:
            parts.append(f"Job {job_name} {job_status}: {failure_reason}")
        else:
            parts.append(f"Job {job_name} {job_status}")
    return " | ".join(parts)


def get_pipeline_status_info(project_id, pipeline_url):
    pipeline_url = clean_url(pipeline_url)
    if not pipeline_url:
        return {
            "has_pipeline": False, "kind": "pipeline", "pipeline_id": "",
            "job_id": "", "pipeline_url": "", "status": "sin_pipeline",
            "emoji": "⚪", "motivo": "Sin path_last_pipeline"
        }
    job_id = extract_job_id_from_url(pipeline_url)
    if job_id:
        job = get_job(project_id, job_id)
        if not job or job.get("_error"):
            return {
                "has_pipeline": False, "kind": "job", "pipeline_id": "",
                "job_id": job_id, "pipeline_url": pipeline_url, "status": "unknown",
                "emoji": "⚪", "motivo": "No se pudo consultar job"
            }
        job_status = safe_string(job.get("status"))
        job_pipeline = job.get("pipeline", {})
        pipeline_id = safe_string(job_pipeline.get("id"))
        motivo = ""
        if status_category(job_status) == "failed":
            failure_reason = safe_string(job.get("failure_reason"))
            job_name = safe_string(job.get("name"))
            motivo = f"Job {job_name} {job_status}: {failure_reason}" if failure_reason else f"Job {job_name} {job_status}"
        return {
            "has_pipeline": True, "kind": "job", "pipeline_id": pipeline_id,
            "job_id": job_id, "pipeline_url": pipeline_url, "status": job_status,
            "emoji": status_emoji(job_status), "motivo": motivo
        }
    pipeline_id = extract_pipeline_id_from_url(pipeline_url)
    if not pipeline_id:
        return {
            "has_pipeline": False, "kind": "pipeline", "pipeline_id": "",
            "job_id": "", "pipeline_url": pipeline_url, "status": "unknown",
            "emoji": "⚪", "motivo": "No se pudo extraer pipeline_id desde path_last_pipeline"
        }
    pipeline = get_pipeline(project_id, pipeline_id)
    if not pipeline or pipeline.get("_error"):
        return {
            "has_pipeline": False, "kind": "pipeline", "pipeline_id": pipeline_id,
            "job_id": "", "pipeline_url": pipeline_url, "status": "unknown",
            "emoji": "⚪", "motivo": "No se pudo consultar pipeline"
        }
    pipeline_status = safe_string(pipeline.get("status"))
    motivo = ""
    if status_category(pipeline_status) == "failed":
        motivo = get_failed_jobs_reason(project_id, pipeline_id)
    return {
        "has_pipeline": True, "kind": "pipeline", "pipeline_id": pipeline_id,
        "job_id": "", "pipeline_url": pipeline_url, "status": pipeline_status,
        "emoji": status_emoji(pipeline_status), "motivo": motivo
    }


def branch_matches_target(branch):
    if not TARGET_BRANCH:
        return True
    branch_lower = safe_string(branch).lower()
    if branch_lower == TARGET_BRANCH:
        return True
    if branch_lower.endswith("-") and TARGET_BRANCH.startswith(branch_lower):
        return True
    return False


# ─────────────────────────────────────────
# Pendientes helpers
# ─────────────────────────────────────────

def pending_key_prev(item):
    return (safe_string(item.get("id")), safe_string(item.get("branch")))


def pending_key_prod(item):
    return (
        safe_string(item.get("id")), safe_string(item.get("branch")),
        safe_string(item.get("cluster")), safe_string(item.get("name_job"))
    )


def add_pending_prev(pendientes, entry):
    existing = set(pending_key_prev(item) for item in pendientes.get("pipelines_pendientes_ambiente_prev", []))
    key = pending_key_prev(entry)
    if key in existing:
        print(f"[PENDIENTE YA EXISTE PREV] id={key[0]} branch={key[1]}")
        return False
    pendientes["pipelines_pendientes_ambiente_prev"].append(entry)
    print(f"\n[NUEVO PENDIENTE PREV]\nID     : {entry.get('id')}\nBranch : {entry.get('branch')}\nMotivo : {entry.get('motivo')}")
    return True


def add_pending_prod(pendientes, entry):
    existing = set(pending_key_prod(item) for item in pendientes.get("pipelines_pendientes_ambiente_prod", []))
    key = pending_key_prod(entry)
    if key in existing:
        print(f"[PENDIENTE YA EXISTE PROD] id={key[0]} branch={key[1]} cluster={key[2]} job={key[3]}")
        return False
    pendientes["pipelines_pendientes_ambiente_prod"].append(entry)
    print(f"\n[NUEVO PENDIENTE PROD]\nID      : {entry.get('id')}\nBranch  : {entry.get('branch')}\nCluster : {entry.get('cluster')}\nJob     : {entry.get('name_job')}\nMotivo  : {entry.get('motivo')}")
    return True


def build_prev_pending_entry(project, release, info):
    return {
        "id": safe_string(project.get("id")),
        "branch": safe_string(release.get("branch")),
        "path_pipeline": safe_string(info.get("pipeline_url")),
        "status": safe_string(info.get("status")),
        "motivo": safe_string(info.get("motivo"))
    }


def build_prod_pending_entry(project, cluster, sala, info):
    return {
        "id": safe_string(project.get("id")),
        "branch": safe_string(cluster.get("branch")),
        "cluster": safe_string(cluster.get("name")),
        "sala": safe_string(sala),
        "name_job": safe_string(cluster.get("name_job")),
        "path_pipeline": safe_string(info.get("pipeline_url")),
        "status": safe_string(info.get("status")),
        "motivo": safe_string(info.get("motivo"))
    }


def should_mark_pending(status):
    return status_category(status) in ["failed", "unknown"]


# ─────────────────────────────────────────
# Recoleccion de status
# ─────────────────────────────────────────

def collect_prev_status(datos, pendientes, proyectos_excluidos):
    prev_enviroments = datos.get("prev_enviroments", [])
    results = []
    if not isinstance(prev_enviroments, list):
        return results
    for project in prev_enviroments:
        project_id = safe_string(project.get("id"))
        project_name = safe_string(project.get("name"))
        project_path = safe_string(project.get("path"))
        # Verificar si el proyecto esta excluido
        if project_name.lower() in proyectos_excluidos or project_path.lower() in proyectos_excluidos:
            print(f"⏭️  EXCLUIDO | {project_name}")
            continue
        releases = project.get("releases", [])
        if not isinstance(releases, list):
            continue
        for release in releases:
            environment = safe_string(release.get("environment"))
            branch = safe_string(release.get("branch"))
            path_last_pipeline = clean_url(release.get("path_last_pipeline"))
            if not branch_matches_target(branch):
                continue
            info = get_pipeline_status_info(project_id, path_last_pipeline)
            item = {
                "tipo": "prev",
                "project_id": project_id,
                "project_name": project_name,
                "project_path": project_path,
                "environment": environment,
                "branch": branch,
                "path_last_pipeline": path_last_pipeline,
                "pipeline_id": info.get("pipeline_id"),
                "job_id": info.get("job_id"),
                "status": info.get("status"),
                "emoji": info.get("emoji"),
                "motivo": info.get("motivo")
            }
            results.append(item)
            print(f"{item['emoji']} PREV | {project_name} | {environment} | {branch} | {item['status']}")
            if should_mark_pending(info.get("status")):
                add_pending_prev(pendientes, build_prev_pending_entry(project, release, info))
    return results


def collect_main_status(datos, pendientes, proyectos_excluidos):
    main = datos.get("main", {})
    results = []
    if not isinstance(main, dict):
        return results
    for sala in ["sala_a", "sala_b"]:
        projects = main.get(sala, [])
        if not isinstance(projects, list):
            continue
        for project in projects:
            project_id = safe_string(project.get("id"))
            project_name = safe_string(project.get("name"))
            project_path = safe_string(project.get("path"))
            if project_name.lower() in proyectos_excluidos or project_path.lower() in proyectos_excluidos:
                print(f"⏭️  EXCLUIDO | {project_name}")
                continue
            clusters = project.get("clusters", [])
            if not isinstance(clusters, list):
                continue
            for cluster in clusters:
                cluster_name = safe_string(cluster.get("name"))
                branch = safe_string(cluster.get("branch"))
                name_job = safe_string(cluster.get("name_job"))
                path_last_pipeline = clean_url(cluster.get("path_last_pipeline"))
                if not branch_matches_target(branch):
                    continue
                info = get_pipeline_status_info(project_id, path_last_pipeline)
                item = {
                    "tipo": "main",
                    "sala": sala,
                    "project_id": project_id,
                    "project_name": project_name,
                    "project_path": project_path,
                    "cluster": cluster_name,
                    "branch": branch,
                    "name_job": name_job,
                    "path_last_pipeline": path_last_pipeline,
                    "pipeline_id": info.get("pipeline_id"),
                    "job_id": info.get("job_id"),
                    "status": info.get("status"),
                    "emoji": info.get("emoji"),
                    "motivo": info.get("motivo")
                }
                results.append(item)
                print(f"{item['emoji']} MAIN | {sala} | {project_name} | {cluster_name} | {branch} | {item['status']}")
                if should_mark_pending(info.get("status")):
                    add_pending_prod(pendientes, build_prod_pending_entry(project, cluster, sala, info))
    return results


# ─────────────────────────────────────────
# Reporte y resumen
# ─────────────────────────────────────────

def build_summary(items):
    summary = {"total": len(items), "success": 0, "pending": 0, "failed": 0, "unknown": 0, "other": 0}
    for item in items:
        category = status_category(item.get("status"))
        summary[category] = summary.get(category, 0) + 1
    return summary


def generate_report(datos, prev_items, main_items):
    timestamp_readable = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    timestamp_file = datetime.now().strftime("%Y%m%d-%H%M%S")
    report_file_name = f"reporte_status-{timestamp_file}-{CI_PIPELINE_ID}.json"
    report_dir = get_reportes_dir()
    os.makedirs(report_dir, exist_ok=True)
    report_path = os.path.join(report_dir, report_file_name)
    all_items = prev_items + main_items
    report = {
        "metadata": {
            "fecha": timestamp_readable,
            "ci_pipeline_id": CI_PIPELINE_ID,
            "data_project_id": DATA_PROJECT_ID,
            "data_project_branch": DATA_PROJECT_BRANCH,
            "datos_ejecucion_file": os.path.join(DATOS_EJECUCION_DIR, DATOS_EJECUCION_FILE),
            "pendientes_file": PENDIENTES_FILE,
            "source_metadata": datos.get("metadata", {})
        },
        "resumen": {
            "general": build_summary(all_items),
            "prev_enviroments": build_summary(prev_items),
            "main": build_summary(main_items)
        },
        "prev_enviroments": prev_items,
        "main": main_items
    }
    save_json_file(report_path, report)
    print(f"\n====================================\nReporte status generado\n====================================\n{report_path}")
    return report_path, report


def commit_and_push(report_path):
    print("\n====================================\nValidando cambios\n====================================")
    run_command(["git", "config", "user.name", GIT_USER_NAME], cwd=CLONE_DIR)
    run_command(["git", "config", "user.email", GIT_USER_EMAIL], cwd=CLONE_DIR)
    run_command(["git", "config", "http.sslVerify", "false"], cwd=CLONE_DIR)
    relative_report_path = os.path.relpath(report_path, CLONE_DIR)
    files_to_add = [relative_report_path, PENDIENTES_FILE]
    run_command(["git", "add"] + files_to_add, cwd=CLONE_DIR)
    status = run_command(["git", "status", "--porcelain", "--"] + files_to_add, cwd=CLONE_DIR)
    if not status.stdout.strip():
        print("No hay cambios. No se genera commit.")
        return False
    print("Cambios detectados:")
    print(status.stdout.strip())
    run_command(["git", "commit", "-m", COMMIT_MESSAGE], cwd=CLONE_DIR)
    run_command(["git", "push", "origin", f"HEAD:{DATA_PROJECT_BRANCH}"], cwd=CLONE_DIR)
    print("Commit enviado correctamente.")
    return True


def print_summary(report):
    resumen = report.get("resumen", {})
    general = resumen.get("general", {})
    prev = resumen.get("prev_enviroments", {})
    main = resumen.get("main", {})
    print("\n====================================\nResumen reporte status\n====================================")
    for label, data in [("GENERAL", general), ("PREV", prev), ("MAIN", main)]:
        print(f"{label}")
        print(f"Total   : {data.get('total', 0)}")
        print(f"Success : {data.get('success', 0)}")
        print(f"Pending : {data.get('pending', 0)}")
        print(f"Failed  : {data.get('failed', 0)}")
        print(f"Unknown : {data.get('unknown', 0)}")
        print("")


# ─────────────────────────────────────────
# Comentario MR con tabla
# ─────────────────────────────────────────

def build_mr_comment(all_items, branch, skip_status_active=False):
    """
    Genera el cuerpo del comentario Markdown con tabla de semaforo.
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    success_items = [i for i in all_items if status_category(i.get("status")) == "success"]
    failed_items  = [i for i in all_items if status_category(i.get("status")) == "failed"]
    pending_items = [i for i in all_items if status_category(i.get("status")) == "pending"]
    other_items   = [i for i in all_items if status_category(i.get("status")) not in ["success", "failed", "pending"]]

    total = len(all_items)
    passed = len(success_items)

    progress_bar = build_progress_bar(passed, total)

    skip_banner = ""
    if skip_status_active:
        skip_banner = "\n> ⚡ **SKIP_STATUS=true** — Todos los proyectos fueron marcados como pasados automáticamente.\n"

    lines = [
        MR_COMMENT_MARKER,
        "",
        "## 📊 Reporte de Status de Pipelines",
        "",
        f"**Rama:** `{branch}` &nbsp;|&nbsp; **Actualizado:** `{now}`",
        "",
        skip_banner,
        f"### Progreso: {passed}/{total} {progress_bar}",
        "",
    ]

    # ── Tabla: Proyectos con pipelines correctos ──
    lines.append("### ✅ Proyectos con pipelines correctos")
    lines.append("")
    if success_items:
        lines.append("| # | 🚦 | Proyecto | Ambiente / Cluster | Rama | Pipeline |")
        lines.append("|---|---|---|---|---|---|")
        for idx, item in enumerate(success_items, 1):
            pipeline_link = build_pipeline_link(item)
            ambiente = item.get("environment") or item.get("cluster") or "-"
            lines.append(
                f"| {idx} | 🟢 | `{item.get('project_name', '-')}` "
                f"| {ambiente} | `{item.get('branch', '-')}` | {pipeline_link} |"
            )
    else:
        lines.append("_Ningún proyecto ha pasado aún._")
    lines.append("")

    # ── Tabla: Pipelines pendientes / fallidos ──
    lines.append("### ⏳ Pipelines pendientes / fallidos")
    lines.append("")
    pending_and_failed = failed_items + pending_items + other_items
    if pending_and_failed:
        lines.append("| # | 🚦 | Proyecto | Ambiente / Cluster | Rama | Pipeline | Motivo |")
        lines.append("|---|---|---|---|---|---|---|")
        for idx, item in enumerate(pending_and_failed, 1):
            pipeline_link = build_pipeline_link(item)
            ambiente = item.get("environment") or item.get("cluster") or "-"
            motivo = safe_string(item.get("motivo")) or "-"
            # Truncar motivo largo para que la tabla no se rompa
            if len(motivo) > 120:
                motivo = motivo[:117] + "..."
            emoji = item.get("emoji", "⚪")
            lines.append(
                f"| {idx} | {emoji} | `{item.get('project_name', '-')}` "
                f"| {ambiente} | `{item.get('branch', '-')}` | {pipeline_link} | {motivo} |"
            )
    else:
        lines.append("_🎉 ¡Todos los pipelines han pasado correctamente!_")
    lines.append("")

    # ── Resumen compacto ──
    lines.append("---")
    lines.append(
        f"🟢 **Correctos:** {passed} &nbsp;|&nbsp; "
        f"🔴 **Fallidos:** {len(failed_items)} &nbsp;|&nbsp; "
        f"🟡 **En progreso:** {len(pending_items)} &nbsp;|&nbsp; "
        f"⚪ **Sin pipeline:** {len(other_items)}"
    )
    lines.append("")
    lines.append(f"_Generado por pipeline [#{CI_PIPELINE_ID}]_")

    return "\n".join(lines)


def build_pipeline_link(item):
    url = safe_string(item.get("path_last_pipeline"))
    pipeline_id = safe_string(item.get("pipeline_id"))
    job_id = safe_string(item.get("job_id"))
    if url:
        label = f"#{pipeline_id}" if pipeline_id else (f"job #{job_id}" if job_id else "ver")
        return f"[{label}]({url})"
    return "-"


def build_progress_bar(passed, total, length=10):
    if total == 0:
        return "[----------] 0/0"
    filled = round((passed / total) * length)
    bar = "█" * filled + "░" * (length - filled)
    pct = int((passed / total) * 100)
    return f"[{bar}] {pct}%"


def post_mr_comment(all_items, skip_status_active=False):
    """
    Busca el MR de la rama actual en el proyecto orquestador y
    crea/actualiza el comentario de reporte.
    """
    if not CI_PROJECT_ID:
        print("WARN: CI_PROJECT_ID no definido, no se puede publicar comentario en MR")
        return

    branch = CI_COMMIT_BRANCH or TARGET_BRANCH
    if not branch:
        print("WARN: No se pudo determinar la rama para buscar el MR")
        return

    print("\n====================================\nPublicando comentario en MR\n====================================")
    print(f"Buscando MR abierto para rama: {branch}")

    mr = find_mr_for_branch(CI_PROJECT_ID, branch)
    if not mr:
        print(f"No se encontro MR abierto para la rama '{branch}'. No se publica comentario.")
        return

    mr_iid = mr.get("iid")
    mr_title = safe_string(mr.get("title"))
    print(f"MR encontrado: !{mr_iid} - {mr_title}")

    comment_body = build_mr_comment(all_items, branch, skip_status_active=skip_status_active)
    upsert_mr_comment(CI_PROJECT_ID, mr_iid, comment_body)


# ─────────────────────────────────────────
# SKIP_STATUS: pasar todo automaticamente
# ─────────────────────────────────────────

def build_skip_items(datos, proyectos_excluidos):
    """
    Cuando SKIP_STATUS=true, genera items ficticios con status=success
    para todos los proyectos (excepto excluidos) de la rama actual.
    """
    items = []
    prev_enviroments = datos.get("prev_enviroments", [])
    if isinstance(prev_enviroments, list):
        for project in prev_enviroments:
            project_name = safe_string(project.get("name"))
            project_path = safe_string(project.get("path"))
            if project_name.lower() in proyectos_excluidos or project_path.lower() in proyectos_excluidos:
                continue
            releases = project.get("releases", [])
            if not isinstance(releases, list):
                continue
            for release in releases:
                branch = safe_string(release.get("branch"))
                if not branch_matches_target(branch):
                    continue
                items.append({
                    "tipo": "prev",
                    "project_id": safe_string(project.get("id")),
                    "project_name": project_name,
                    "project_path": project_path,
                    "environment": safe_string(release.get("environment")),
                    "branch": branch,
                    "path_last_pipeline": clean_url(release.get("path_last_pipeline")),
                    "pipeline_id": "",
                    "job_id": "",
                    "status": "success",
                    "emoji": "🟢",
                    "motivo": "Omitido por SKIP_STATUS=true"
                })
    main = datos.get("main", {})
    if isinstance(main, dict):
        for sala in ["sala_a", "sala_b"]:
            projects = main.get(sala, [])
            if not isinstance(projects, list):
                continue
            for project in projects:
                project_name = safe_string(project.get("name"))
                project_path = safe_string(project.get("path"))
                if project_name.lower() in proyectos_excluidos or project_path.lower() in proyectos_excluidos:
                    continue
                clusters = project.get("clusters", [])
                if not isinstance(clusters, list):
                    continue
                for cluster in clusters:
                    branch = safe_string(cluster.get("branch"))
                    if not branch_matches_target(branch):
                        continue
                    items.append({
                        "tipo": "main",
                        "sala": sala,
                        "project_id": safe_string(project.get("id")),
                        "project_name": project_name,
                        "project_path": project_path,
                        "cluster": safe_string(cluster.get("name")),
                        "branch": branch,
                        "name_job": safe_string(cluster.get("name_job")),
                        "path_last_pipeline": clean_url(cluster.get("path_last_pipeline")),
                        "pipeline_id": "",
                        "job_id": "",
                        "status": "success",
                        "emoji": "🟢",
                        "motivo": "Omitido por SKIP_STATUS=true"
                    })
    return items


# ─────────────────────────────────────────
# Main
# ─────────────────────────────────────────

def main():
    validate_env()

    print("====================================")
    print("Generando reporte status de pipelines")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"DATA_PROJECT_ID={DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH={DATA_PROJECT_BRANCH}")
    print(f"DATOS_EJECUCION_DIR={DATOS_EJECUCION_DIR}")
    print(f"DATOS_EJECUCION_FILE={DATOS_EJECUCION_FILE}")
    print(f"PENDIENTES_FILE={PENDIENTES_FILE}")
    print(f"REPORTES_DIR={REPORTES_DIR}")
    print(f"CI_PIPELINE_ID={CI_PIPELINE_ID}")
    print(f"CI_PROJECT_ID={CI_PROJECT_ID}")
    print(f"CI_COMMIT_BRANCH={CI_COMMIT_BRANCH}")
    print(f"TARGET_BRANCH={TARGET_BRANCH or '(todos)'}")
    print(f"SKIP_STATUS={SKIP_STATUS}")
    print(f"PROYECTOS_EXCLUIDOS_FILE={PROYECTOS_EXCLUIDOS_FILE}")

    clone_datos_orquestador()

    datos = load_datos_ejecucion()
    datos = filtrar_datos_por_ids(datos)
    pendientes = load_pendientes()
    proyectos_excluidos = load_proyectos_excluidos()

    # ── SKIP_STATUS: pasar todo sin consultar pipelines ──
    if SKIP_STATUS:
        print("\n====================================\n⚡ SKIP_STATUS=true — Omitiendo consulta de pipelines\n====================================")
        all_items = build_skip_items(datos, proyectos_excluidos)
        post_mr_comment(all_items, skip_status_active=True)
        print(f"\nTotal proyectos marcados como pasados: {len(all_items)}")
        print("Job finalizado exitosamente (SKIP_STATUS=true)")
        return

    # ── Consulta normal de status ──
    print("\n====================================\nConsultando status prev_enviroments\n====================================")
    prev_items = collect_prev_status(datos, pendientes, proyectos_excluidos)

    print("\n====================================\nConsultando status main\n====================================")
    main_items = collect_main_status(datos, pendientes, proyectos_excluidos)

    all_items = prev_items + main_items

    save_pendientes(pendientes)

    report_path, report = generate_report(datos, prev_items, main_items)

    print_summary(report)

    commit_and_push(report_path)

    # ── Publicar comentario en MR ──
    post_mr_comment(all_items)

    # ── Validar si hay pendientes y salir con error ──
    pendientes_prev = pendientes.get("pipelines_pendientes_ambiente_prev", [])
    pendientes_prod = pendientes.get("pipelines_pendientes_ambiente_prod", [])
    total_pendientes = len(pendientes_prev) + len(pendientes_prod)

    if total_pendientes > 0:
        print("\n====================================\n❌ HAY PIPELINES PENDIENTES\n====================================")
        print(f"Pendientes PREV : {len(pendientes_prev)}")
        print(f"Pendientes PROD : {len(pendientes_prod)}")
        print(f"Total           : {total_pendientes}")
        if FAIL_ON_PENDING:
            print("\nEl job termina con error porque existen pipelines pendientes en ejecuciones_pendientes.json")
            sys.exit(1)
        else:
            print("\nFAIL_ON_PENDING=false — El job continua exitosamente a pesar de los pendientes.")
    else:
        print("\n====================================\n✅ TODOS LOS PIPELINES PASARON\n====================================")


if __name__ == "__main__":
    main()

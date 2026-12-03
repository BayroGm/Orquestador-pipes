#!/usr/bin/env python3
"""
Pipeline GIR - job generado dinamicamente "<grupo>-<proyecto>" (uno por proyecto).

Recibe estas variables:
  GIR_ID          -> identifica la campaña (carpeta en datos_orquestador)
  ID_GROUP        -> group_id al que pertenece el job (ej: "G01")
  GIR_PROJECT_ID  -> (OPCIONAL) project_id del proyecto que le toca a ESTE job

Dos modos:

  1) SIN GIR_PROJECT_ID  (modo grupo, comportamiento original)
     Por cada proyecto del grupo borra/crea la rama GIR y termina.
     NO espera ningun pipeline.

  2) CON GIR_PROJECT_ID  (modo proyecto, un job por proyecto)
     a. Anota el id del ultimo pipeline de la rama (linea base).
     b. Borra y recrea la rama GIR del proyecto.
     c. La automatizacion de GIR genera varios pipelines en esa rama (el de la
        rama nueva, el que se cancela al hacer el commit, el del merge, el
        final). Se esperan hasta GIR_PIPELINES_ESPERADOS (4); si pasan
        GIR_NUEVO_PIPELINE_ESPERA segundos (5 min) sin que aparezca uno nuevo,
        se toma el ultimo.
     d. Se sigue SOLO el ultimo pipeline hasta que termina. Los anteriores
        (cancelados o fallidos) no cuentan como resultado.
     e. Guarda el resultado en ejecuciones-pendientes.json.
     f. Termina en verde si el ultimo pipeline fue SUCCESS y en rojo si no.
     g. RETRY del job: si el job se vuelve a ejecutar dentro del MISMO pipeline
        (boton Retry), NO recrea la rama ni reinicia nada. Solo actualiza el
        estado: busca si hay un pipeline mas reciente que el registrado y toma
        ese; si no hay, toma el registrado. Si esta pendiente o corriendo, lo
        sigue hasta que termine; si ya termino en success, solo actualiza el
        estado; si termino en failed, el job se queda en fail. No hace ningun
        commit en el repo del orquestador (solo actualiza
        ejecuciones-pendientes.json en datos_orquestador, como siempre).
        Se sabe que es un retry porque el JSON guarda el CI_PIPELINE_ID de la
        ejecucion en "run". Un pipeline nuevo (nuevo "comenzar-ejecucion") trae
        otro CI_PIPELINE_ID y ejecuta el flujo completo.

Concurrencia (modo proyecto): los jobs de varios proyectos escriben el mismo
ejecuciones-pendientes.json. En vez de serializarlos con resource_group (que
dejaria un proyecto a la vez porque cada job espera su pipeline), cada escritura
lee el archivo fresco, aplica SOLO el cambio de su proyecto y hace commit con
last_commit_id; si otro job escribio antes, GitLab rechaza el commit y se
reintenta.

Solo libreria estandar.
"""

import base64
import json
import os
import random
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone


CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()

GIR_ID = os.getenv("GIR_ID", "").strip()
ID_GROUP = os.getenv("ID_GROUP", "").strip()
GIR_PROJECT_ID = os.getenv("GIR_PROJECT_ID", "").strip()

# Identifican la ejecucion actual: un retry del job conserva CI_PIPELINE_ID.
CI_PIPELINE_ID = os.getenv("CI_PIPELINE_ID", "").strip()
CI_JOB_ID = os.getenv("CI_JOB_ID", "").strip()

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

# Modo proyecto: espera de pipelines
PIPELINE_TIMEOUT = int(os.getenv("GIR_PIPELINE_TIMEOUT", "7200"))      # s maximos para que termine el ultimo pipeline
CHECK_INTERVAL = int(os.getenv("GIR_CHECK_INTERVAL", "15"))
MAX_POLL_ERRORS = int(os.getenv("GIR_MAX_POLL_ERRORS", "20"))
SAVE_RETRIES = int(os.getenv("GIR_SAVE_RETRIES", "20"))

# La automatizacion de GIR genera varios pipelines en la rama.
PIPELINES_ESPERADOS = int(os.getenv("GIR_PIPELINES_ESPERADOS", "4"))
# Segundos que se espera un pipeline NUEVO, contados desde que aparecio el
# ultimo. Si en ese lapso no aparece ninguno, se toma el ultimo.
NUEVO_PIPELINE_ESPERA = int(os.getenv("GIR_NUEVO_PIPELINE_ESPERA", "300"))
DISCOVERY_INTERVAL = int(os.getenv("GIR_DISCOVERY_INTERVAL", "10"))

FAILED_PIPELINE_STATES = ("failed", "canceled", "cancelled", "skipped")
RETRYABLE_PIPELINE_STATES = ("failed", "canceled", "cancelled")
RETRY_CONFIRM_TIMEOUT = int(os.getenv("GIR_RETRY_CONFIRM_TIMEOUT", "60"))


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def log_block(title, lines):
    print(f"\n=== {title} ===")
    for line in lines:
        print(f"  - {line}")
    print()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def api_request(method, url, payload=None, expect_json=True, max_retries=3, fail_on_network_error=True):
    data_bytes = None
    headers = {"PRIVATE-TOKEN": ACCESS_TOKEN}
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last_error = None
    for attempt in range(1, max_retries + 1):
        request = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, context=SSL_CONTEXT, timeout=20) as response:
                status = response.status
                raw = response.read().decode("utf-8")
                body = json.loads(raw) if (expect_json and raw) else raw
                return status, body
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8") if e.fp else ""
            if e.code in (429, 502, 503, 504) and attempt < max_retries:
                time.sleep(1.5 * attempt)
                last_error = f"HTTP {e.code}: {raw[:300]}"
                continue
            try:
                body = json.loads(raw) if (expect_json and raw) else raw
            except ValueError:
                body = raw
            return e.code, body
        except (urllib.error.URLError, OSError) as e:
            last_error = str(e)
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
                continue
            if not fail_on_network_error:
                return 0, None
            fail(f"Fallo de red al llamar {method} {url}: {last_error}")

    if not fail_on_network_error:
        return 0, None
    fail(f"No se pudo completar la solicitud tras {max_retries} intentos: {last_error}")


# ─────────────────────────────────────────
# API: archivos / commits / ramas
# ─────────────────────────────────────────

def get_file(project_id, file_path, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_path = urllib.parse.quote(file_path, safe="")
    params = urllib.parse.urlencode({"ref": ref})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/files/{encoded_path}/raw?{params}"
    status, body = api_request("GET", url, expect_json=False)
    if status == 404:
        return None
    if status != 200:
        fail(f"Error leyendo '{file_path}' en proyecto {project_id}@{ref}: HTTP {status} - {body}")
    return body


def get_file_meta(project_id, file_path, ref):
    """Archivo + last_commit_id (para escribir con control de concurrencia)."""
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_path = urllib.parse.quote(file_path, safe="")
    params = urllib.parse.urlencode({"ref": ref})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/files/{encoded_path}?{params}"
    status, body = api_request("GET", url)
    if status == 404:
        return None
    if status != 200 or not isinstance(body, dict):
        fail(f"Error leyendo metadata de '{file_path}' en proyecto {project_id}@{ref}: HTTP {status} - {body}")
    return body


def create_commit(project_id, branch, commit_message, actions):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/commits"
    payload = {"branch": branch, "commit_message": commit_message, "actions": actions}
    status, body = api_request("POST", url, payload=payload)
    if status == 201:
        return body
    if status == 400:
        return None
    fail(f"Error creando commit en proyecto {project_id}@{branch}: HTTP {status} - {body}")


def get_branch(project_id, branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_branch = urllib.parse.quote(branch, safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches/{encoded_branch}"
    status, body = api_request("GET", url)
    if status == 404:
        return None
    if status != 200:
        fail(f"Error consultando rama '{branch}' en proyecto {project_id}: HTTP {status} - {body}")
    return body


def delete_branch(project_id, branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_branch = urllib.parse.quote(branch, safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches/{encoded_branch}"
    status, body = api_request("DELETE", url, expect_json=False)
    if status not in (204, 200):
        fail(f"Error borrando rama '{branch}' en proyecto {project_id}: HTTP {status} - {body}")


def create_branch(project_id, branch, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches"
    params = urllib.parse.urlencode({"branch": branch, "ref": ref})
    status, body = api_request("POST", f"{url}?{params}")
    if status == 201:
        return body
    fail(f"Error creando rama '{branch}' (desde '{ref}') en proyecto {project_id}: HTTP {status} - {body}")


def create_mr_note(project_id, mr_iid, body_text):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/notes"
    status, body = api_request("POST", url, payload={"body": body_text})
    if status != 201:
        print(f"WARN: no se pudo publicar comentario en MR !{mr_iid}: HTTP {status} - {body}")
        return None
    return body


# ─────────────────────────────────────────
# Rama GIR de un proyecto (comun a ambos modos)
# ─────────────────────────────────────────

def process_project(project_entry):
    """Borra y recrea la rama GIR del proyecto."""
    project_id = project_entry["project_id"]
    branch_name = project_entry["gir_branch"]["name"]
    default_branch = project_entry.get("default_branch")

    if not default_branch:
        project_entry["status"] = "failed"
        project_entry["error"] = "No hay default_branch registrado para este proyecto"
        print(f"  [{project_id}] ERROR: sin default_branch registrado, se marca como failed")
        return

    existing_branch = get_branch(project_id, branch_name)
    if existing_branch is not None:
        print(f"  [{project_id}] rama '{branch_name}' ya existia -> se borra y se vuelve a crear")
        delete_branch(project_id, branch_name)
        create_branch(project_id, branch_name, default_branch)
        project_entry["gir_branch"]["existed_before"] = True
    else:
        print(f"  [{project_id}] rama '{branch_name}' no existia -> se crea desde '{default_branch}'")
        create_branch(project_id, branch_name, default_branch)
        project_entry["gir_branch"]["existed_before"] = False

    project_entry["gir_branch"]["created_by_campaign"] = True
    project_entry["error"] = None
    project_entry["updated_at"] = now_iso()


def build_group_comment(gir_id, id_group, group):
    lines = [
        f"### Grupo `{id_group}` — ramas GIR creadas ({gir_id})",
        "",
    ]
    for project in group["projects"]:
        branch_name = project["gir_branch"]["name"]
        lines.append(f"- `{project['project_id']}` {project['project_name']} -> rama `{branch_name}`")
    return "\n".join(lines)


# ─────────────────────────────────────────
# MODO 1: grupo completo (comportamiento original)
# ─────────────────────────────────────────

def run_group_mode():
    print("====================================")
    print(f"Ejecutando grupo {ID_GROUP} de {GIR_ID}")
    print("====================================")

    campaign_path = f"{GIR_DATA_DIR}/{GIR_ID}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)
    if raw_existing is None:
        fail(f"No existe '{campaign_path}' en datos_orquestador")

    execution_document = json.loads(raw_existing)

    group = next((g for g in execution_document["groups"] if g["group_id"] == ID_GROUP), None)
    if group is None:
        fail(f"No se encontro el grupo '{ID_GROUP}' dentro de '{campaign_path}'")

    for project_entry in group["projects"]:
        process_project(project_entry)

    group["status"] = "running"
    execution_document["updated_at"] = now_iso()

    commit = create_commit(
        DATOS_ORQUESTADOR_PROJECT_ID,
        DATOS_ORQUESTADOR_BRANCH,
        f"chore(gir): crear ramas del grupo {ID_GROUP} ({GIR_ID})",
        [{
            "action": "update",
            "file_path": campaign_path,
            "content": json.dumps(execution_document, indent=2, ensure_ascii=False) + "\n",
        }],
    )
    if commit is None:
        fail(f"No se pudo actualizar '{campaign_path}' en datos_orquestador")

    mr_info = execution_document.get("campaign_merge_request", {})
    if mr_info.get("iid"):
        comment = build_group_comment(GIR_ID, ID_GROUP, group)
        create_mr_note(mr_info["project_id"], mr_info["iid"], comment)

    log_block(f"Grupo {ID_GROUP} procesado", [
        f"GIR_ID: {GIR_ID}",
        f"Proyectos procesados: {len(group['projects'])}",
        f"Commit: {commit.get('id')}",
    ])


# ─────────────────────────────────────────
# MODO 2: un proyecto + monitoreo de su pipeline
# ─────────────────────────────────────────

def campaign_file_path():
    return f"{GIR_DATA_DIR}/{GIR_ID}/ejecuciones-pendientes.json"


def find_group_and_project(doc):
    group = next((g for g in doc.get("groups", []) if g.get("group_id") == ID_GROUP), None)
    if group is None:
        fail(f"No se encontro el grupo '{ID_GROUP}' en '{campaign_file_path()}'")
    entry = next((p for p in group.get("projects", []) if str(p.get("project_id")) == GIR_PROJECT_ID), None)
    if entry is None:
        fail(f"El proyecto '{GIR_PROJECT_ID}' no pertenece al grupo '{ID_GROUP}'")
    return group, entry


def update_campaign_document(mutator, commit_message):
    """
    Lee el archivo fresco, aplica mutator(doc) y hace commit con last_commit_id.
    Si otro job escribio antes, GitLab rechaza el commit y se reintenta.
    Retorna el documento guardado.
    """
    path = campaign_file_path()
    for attempt in range(1, SAVE_RETRIES + 1):
        meta = get_file_meta(DATOS_ORQUESTADOR_PROJECT_ID, path, DATOS_ORQUESTADOR_BRANCH)
        if meta is None:
            fail(f"No existe '{path}' en datos_orquestador")

        doc = json.loads(base64.b64decode(meta["content"]).decode("utf-8"))
        mutator(doc)
        doc["updated_at"] = now_iso()

        commit = create_commit(
            DATOS_ORQUESTADOR_PROJECT_ID,
            DATOS_ORQUESTADOR_BRANCH,
            commit_message,
            [{
                "action": "update",
                "file_path": path,
                "content": json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
                "last_commit_id": meta.get("last_commit_id"),
            }],
        )
        if commit is not None:
            return doc

        wait = round(random.uniform(1.0, 3.0) * attempt, 1)
        print(f"  El archivo cambio mientras se guardaba (intento {attempt}/{SAVE_RETRIES}); reintento en {wait}s")
        time.sleep(wait)

    fail(f"No se pudo guardar '{path}' tras {SAVE_RETRIES} intentos")


def latest_pipeline_id(project_id, branch):
    """Id del pipeline mas reciente de la rama (0 si no hay). Sirve de linea base."""
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({"ref": branch, "order_by": "id", "sort": "desc", "per_page": 1})
    status, body = api_request("GET", f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines?{params}")
    if status != 200 or not isinstance(body, list):
        fail(f"No se pudo consultar pipelines del proyecto {project_id}: HTTP {status} - {body}")
    return int(body[0]["id"]) if body else 0


def list_new_pipelines(project_id, branch, baseline_id):
    """Pipelines de la rama con id > baseline_id, de mas viejo a mas nuevo. None si GitLab fallo."""
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({"ref": branch, "order_by": "id", "sort": "desc", "per_page": 50})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines?{params}"
    status, body = api_request("GET", url, fail_on_network_error=False)
    if status != 200 or not isinstance(body, list):
        return None
    return sorted((p for p in body if int(p["id"]) > baseline_id), key=lambda p: int(p["id"]))


def describe(pipeline):
    return f"#{pipeline['id']} ({pipeline.get('status')}) sha={str(pipeline.get('sha', ''))[:8]} {pipeline.get('web_url', '')}"


def discover_pipelines(project_id, branch, baseline_id):
    """
    Espera los pipelines que la automatizacion genera en la rama recien creada.
    Termina cuando:
      - ya aparecieron PIPELINES_ESPERADOS, o
      - pasaron NUEVO_PIPELINE_ESPERA segundos sin que aparezca uno nuevo.
    Retorna (pipelines, momento_del_ultimo_nuevo): la lista de pipelines vistos
    (de mas viejo a mas nuevo) y la hora en que aparecio el ultimo.
    """
    known = {}
    last_change = time.time()

    while True:
        current = list_new_pipelines(project_id, branch, baseline_id)
        if current is not None:
            for pipeline in current:
                if pipeline["id"] not in known:
                    known[pipeline["id"]] = pipeline
                    last_change = time.time()
                    print(f"  Pipeline {len(known)}/{PIPELINES_ESPERADOS} detectado: {describe(pipeline)}")
                    sys.stdout.flush()

        ordered = sorted(known.values(), key=lambda p: int(p["id"]))
        if len(known) >= PIPELINES_ESPERADOS:
            return ordered, last_change
        if time.time() - last_change >= NUEVO_PIPELINE_ESPERA:
            return ordered, last_change
        time.sleep(DISCOVERY_INTERVAL)


def print_failed_jobs(project_id, pipeline_id):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{pipeline_id}/jobs?per_page=100"
    status, body = api_request("GET", url, fail_on_network_error=False)
    if status != 200 or not isinstance(body, list):
        return
    bad = [j for j in body if j.get("status") in ("failed", "canceled")]
    if bad:
        print("\nJobs fallidos del pipeline:")
        for j in bad:
            print(f"  - {j.get('name')}: {j.get('status')} ({j.get('failure_reason') or '-'}) {j.get('web_url', '')}")


def wait_for_pipeline(project_id, branch, baseline_id, pipelines, last_new_time, esperar_nuevos=True):
    """
    Sigue el ULTIMO pipeline de la rama hasta que termina.
    - Si aparece uno mas nuevo mientras espera, cambia a ese.
    - Con esperar_nuevos=True, al terminar, si aun no se han visto
      PIPELINES_ESPERADOS, espera por uno mas nuevo solo lo que falte para
      completar NUEVO_PIPELINE_ESPERA segundos DESDE QUE APARECIO EL ULTIMO.
    - Con esperar_nuevos=False (retry) devuelve el resultado en cuanto termina.
    Retorna (resultado, pipeline) con resultado en:
    success | failed | canceled | skipped | timeout | error
    """
    start = time.time()
    current = pipelines[-1]
    seen = {p["id"] for p in pipelines}
    last_status = None
    announced = False
    errors = 0

    while True:
        encoded_project = urllib.parse.quote(str(project_id), safe="")
        url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{current['id']}"
        status_code, body = api_request("GET", url, fail_on_network_error=False)

        if status_code in (401, 403, 404):
            print(f"ERROR: sin acceso al pipeline {current['id']} (HTTP {status_code})")
            return "error", current

        if status_code != 200 or not isinstance(body, dict):
            errors += 1
            print(f"WARN: no se pudo consultar el pipeline ({errors}/{MAX_POLL_ERRORS})")
            if errors >= MAX_POLL_ERRORS:
                return "error", current
        else:
            errors = 0
            current = body
            status = str(body.get("status", "")).lower()

            if status != last_status:
                note = " (esperando accion manual)" if status == "manual" else ""
                print(f"Pipeline {current['id']}: {status}{note} (elapsed={int(time.time() - start)}s)")
                last_status = status
                sys.stdout.flush()

            newer = list_new_pipelines(project_id, branch, baseline_id) or []
            for p in newer:
                if p["id"] not in seen:
                    seen.add(p["id"])
                    last_new_time = time.time()
            latest = newer[-1] if newer else None
            if latest is not None and int(latest["id"]) > int(current["id"]):
                print(f"Aparecio un pipeline mas nuevo -> se sigue {describe(latest)}")
                current, last_status, announced = latest, None, False
                continue

            terminal = status == "success" or status in FAILED_PIPELINE_STATES
            if terminal:
                result = "canceled" if status == "cancelled" else status
                if not esperar_nuevos:
                    return result, current
                if len(seen) >= PIPELINES_ESPERADOS:
                    return result, current
                remaining = NUEVO_PIPELINE_ESPERA - (time.time() - last_new_time)
                if remaining <= 0:
                    return result, current
                if not announced:
                    print(f"El pipeline {current['id']} termino en '{status}'. Se han visto {len(seen)}/{PIPELINES_ESPERADOS} "
                          f"pipelines; se espera hasta {int(remaining)}s mas por uno nuevo...")
                    sys.stdout.flush()
                    announced = True
            else:
                announced = False

        if time.time() - start >= PIPELINE_TIMEOUT:
            return "timeout", current
        time.sleep(CHECK_INTERVAL)


def build_project_note(entry, result, pipeline, actualizado=False):
    icon = "✅" if result == "success" else "❌"
    url = pipeline.get("web_url") if pipeline else ""
    link = f"[#{pipeline.get('id')}]({url})" if url else "sin pipeline"
    tag = " (actualizado)" if actualizado else ""
    return (
        f"{icon} Grupo `{ID_GROUP}` — `{entry['project_id']}` {entry.get('project_name', '')} "
        f"-> rama `{entry['gir_branch']['name']}` | pipeline {link}: **{result}**{tag}"
    )


# ── Estado de la ejecucion guardado en el JSON ──

def stamp_run(entry, baseline_id):
    """Marca en el JSON que ejecucion (pipeline/job de CI) esta trabajando este proyecto."""
    run = entry.get("run") or {}
    run.update({
        "ci_pipeline_id": CI_PIPELINE_ID,
        "ci_job_id": CI_JOB_ID,
        "baseline_pipeline_id": baseline_id,
        "updated_at": now_iso(),
    })
    entry["run"] = run
    return run


def set_failed(entry, message):
    """Marca el proyecto como failed recordando el status que tenia antes."""
    run = entry.setdefault("run", {})
    if "status_before_failure" not in run and entry.get("status") != "failed":
        run["status_before_failure"] = entry.get("status")
    entry["status"] = "failed"
    entry["error"] = message
    entry["updated_at"] = now_iso()


def clear_failed(entry):
    """Tras un exito: limpia el error y devuelve el status que tenia antes de fallar."""
    entry["error"] = None
    run = entry.get("run") or {}
    if entry.get("status") == "failed" and "status_before_failure" in run:
        previous = run.pop("status_before_failure")
        if previous is None:
            entry.pop("status", None)
        else:
            entry["status"] = previous
    entry["updated_at"] = now_iso()


def mark_failed(message, baseline_id):
    def mutator(d):
        g, e = find_group_and_project(d)
        g["status"] = "running"
        stamp_run(e, baseline_id)
        set_failed(e, message)
    update_campaign_document(mutator, f"chore(gir): {GIR_PROJECT_ID} fallo ({GIR_ID}/{ID_GROUP})")


def follow_and_save(entry, project_id, project_name, branch_name, baseline_id, pipelines, last_new_time, es_reintento):
    """Sigue el ultimo pipeline hasta que termine, guarda el resultado y publica la nota en el MR."""
    print("")
    result, final = wait_for_pipeline(
        project_id, branch_name, baseline_id, pipelines, last_new_time, esperar_nuevos=not es_reintento
    )
    pipeline = final or pipelines[-1]
    pipeline_id = pipeline["id"]
    if result in FAILED_PIPELINE_STATES or result == "canceled":
        print_failed_jobs(project_id, pipeline_id)

    listed_ids = [p["id"] for p in pipelines]

    def mark_finished(d):
        g, e = find_group_and_project(d)
        pipe = e.get("pipeline") or {}
        vistos = list(pipe.get("pipelines_vistos") or [])
        for pid in listed_ids + [pipeline_id]:
            if pid not in vistos:
                vistos.append(pid)
        pipe.update({
            "id": pipeline_id,
            "url": pipeline.get("web_url"),
            "status": result,
            "pipelines_vistos": vistos,
            "finished_at": now_iso(),
        })
        e["pipeline"] = pipe
        run = stamp_run(e, baseline_id)
        if es_reintento:
            run["retries"] = int(run.get("retries") or 0) + 1
            run["last_refresh_at"] = now_iso()
        if result == "success":
            clear_failed(e)
        else:
            set_failed(e, f"Pipeline {pipeline_id} termino con estado '{result}'")

    final_doc = update_campaign_document(
        mark_finished, f"chore(gir): {GIR_PROJECT_ID} pipeline {pipeline_id} {result} ({GIR_ID}/{ID_GROUP})"
    )

    mr_info = final_doc.get("campaign_merge_request", {})
    if mr_info.get("iid"):
        create_mr_note(mr_info["project_id"], mr_info["iid"], build_project_note(entry, result, pipeline, es_reintento))

    log_block(f"Proyecto {GIR_PROJECT_ID} ({project_name})", [
        f"GIR_ID: {GIR_ID} / grupo {ID_GROUP}",
        f"Rama: {branch_name}",
        f"Pipeline: {pipeline_id} -> {result}",
    ])
    return result


def get_pipeline(project_id, pipeline_id):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{pipeline_id}"
    status, body = api_request("GET", url, fail_on_network_error=False)
    if status != 200 or not isinstance(body, dict):
        return None
    return body


def pipeline_changed_state(project_id, pipeline_id, timeout):
    """Espera hasta `timeout` s a que el pipeline salga de failed/canceled. Retorna el pipeline o None."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        current = get_pipeline(project_id, pipeline_id)
        if current and str(current.get("status", "")).lower() not in RETRYABLE_PIPELINE_STATES:
            return current
        time.sleep(3)
    return None


def retry_jobs_individually(project_id, pipeline_id):
    """Fallback: reintenta uno por uno los jobs failed/canceled del pipeline. Retorna cuantos reintento."""
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{pipeline_id}/jobs?per_page=100"
    status, jobs = api_request("GET", url, fail_on_network_error=False)
    if status != 200 or not isinstance(jobs, list):
        print(f"WARN: no se pudieron listar los jobs del pipeline #{pipeline_id} (HTTP {status})")
        return 0

    print(f"Jobs del pipeline #{pipeline_id}: {len(jobs)}")
    for j in jobs:
        print(f"   - {j.get('name')}: {j.get('status')}")

    retried = 0
    for j in jobs:
        if j.get("status") in ("failed", "canceled"):
            code, body = api_request(
                "POST", f"{CI_API_V4_URL}/projects/{encoded_project}/jobs/{j['id']}/retry",
                fail_on_network_error=False,
            )
            if code in (200, 201):
                retried += 1
                print(f"   Retry job '{j.get('name')}' OK")
            else:
                print(f"   WARN: retry job '{j.get('name')}' fallo: HTTP {code} - {body}")
    return retried


def retry_pipeline(project_id, pipeline):
    pipeline_id = pipeline["id"]
    fresh = get_pipeline(project_id, pipeline_id) or pipeline
    state = str(fresh.get("status", "")).lower()

    if state not in RETRYABLE_PIPELINE_STATES:
        print(f"El pipeline #{pipeline_id} esta en '{state}': no necesita Retry.")
        return fresh

    print(f"El pipeline #{pipeline_id} esta en '{state}' -> se le da Retry por API")
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{pipeline_id}/retry"
    code, body = api_request("POST", url)
    print(f"Respuesta del retry del pipeline: HTTP {code}")

    if code in (200, 201):
        changed = pipeline_changed_state(project_id, pipeline_id, RETRY_CONFIRM_TIMEOUT)
        if changed:
            print(f"Pipeline #{pipeline_id}: {changed.get('status')}")
            return changed
        print("El retry del pipeline no cambio su estado; se intenta job por job...")

    if retry_jobs_individually(project_id, pipeline_id) > 0:
        changed = pipeline_changed_state(project_id, pipeline_id, RETRY_CONFIRM_TIMEOUT)
        if changed:
            print(f"Pipeline #{pipeline_id}: {changed.get('status')}")
            return changed

    print(f"WARN: GitLab no reactivo el pipeline #{pipeline_id}. No hay jobs reintentables; "
          "hay que lanzar un pipeline nuevo en la rama.")
    return get_pipeline(project_id, pipeline_id) or fresh

def run_refresh_mode(entry, run_info):
    """
    RETRY del job: no toca la rama. Busca un pipeline mas reciente que el
    registrado; si lo hay toma ese, si no se queda con el registrado. Lo sigue
    hasta que termine y guarda el resultado.
    Retorna False si no se puede refrescar (la rama ya no existe) para que se
    ejecute el flujo completo; True si ya termino (sale con exit 1 si fallo).
    """
    project_id = entry["project_id"]
    project_name = entry.get("project_name", str(project_id))
    branch_name = entry["gir_branch"]["name"]
    baseline_id = int(run_info.get("baseline_pipeline_id") or 0)

    print("")
    print(">>> REINTENTO del job (mismo pipeline de CI): no se recrea la rama; solo se actualiza el estado.")

    if get_branch(project_id, branch_name) is None:
        print(f"La rama '{branch_name}' ya no existe en el proyecto {project_id}; se ejecuta el flujo completo.")
        return False

    listed = list_new_pipelines(project_id, branch_name, baseline_id)
    if listed is None:
        fail(f"No se pudo consultar los pipelines de '{branch_name}' (GitLab no respondio). Reintenta el job.")

    recorded = entry.get("pipeline") or {}
    recorded_id = int(recorded.get("id") or 0)
    print(f"Pipeline registrado en el JSON : {('#' + str(recorded_id) + ' (' + str(recorded.get('status')) + ')') if recorded_id else 'ninguno'}")

    if listed:
        current = listed[-1]
        print(f"Pipeline mas reciente en la rama: {describe(current)}")
        if recorded_id and int(current["id"]) > recorded_id:
            print(f"Hay un pipeline mas reciente -> se toma #{current['id']}")
        elif recorded_id and int(current["id"]) == recorded_id:
            print(f"No hay uno mas reciente -> se mantiene #{recorded_id}")
        pipelines = listed
    elif recorded_id:
        encoded_project = urllib.parse.quote(str(project_id), safe="")
        status, body = api_request("GET", f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{recorded_id}")
        if status != 200 or not isinstance(body, dict):
            fail(f"No se pudo consultar el pipeline registrado #{recorded_id}: HTTP {status} - {body}")
        print(f"No hay pipelines mas recientes -> se mantiene #{recorded_id}")
        pipelines = [body]
    else:
        message = (
            f"No hay ningun pipeline registrado ni nuevo en '{branch_name}' "
            "(revisa workflow:rules del proyecto)"
        )
        print(f"ERROR: {message}")
        mark_failed(message, baseline_id)
        sys.exit(1)

    # Si el ultimo pipeline quedo failed/canceled, se le da Retry (mismo pipeline)
    pipelines = pipelines[:-1] + [retry_pipeline(project_id, pipelines[-1])]

    result = follow_and_save(entry, project_id, project_name, branch_name, baseline_id, pipelines, 0, True)
    if result != "success":
        sys.exit(1)
    return True


def run_project_mode():
    print("====================================")
    print(f"Ejecutando proyecto {GIR_PROJECT_ID} del grupo {ID_GROUP} de {GIR_ID}")
    print("====================================")

    raw = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_file_path(), DATOS_ORQUESTADOR_BRANCH)
    if raw is None:
        fail(f"No existe '{campaign_file_path()}' en datos_orquestador")

    doc = json.loads(raw)
    _group, entry = find_group_and_project(doc)

    project_id = entry["project_id"]
    project_name = entry.get("project_name", str(project_id))
    branch_name = entry["gir_branch"]["name"]

    # ── 0. Retry del job dentro del mismo pipeline de CI ──
    run_info = entry.get("run") or {}
    es_reintento = bool(CI_PIPELINE_ID) and str(run_info.get("ci_pipeline_id") or "") == CI_PIPELINE_ID
    if es_reintento and run_refresh_mode(entry, run_info):
        return

    # ── 1. Rama GIR ──
    baseline_id = latest_pipeline_id(project_id, branch_name)
    print(f"Pipeline previo mas reciente en '{branch_name}': {baseline_id or 'ninguno'}")

    try:
        process_project(entry)
    except SystemExit:
        mark_failed("No se pudo crear la rama GIR (ver log del job)", baseline_id)
        raise

    if entry.get("status") == "failed":
        error_text = entry.get("error") or "Error preparando el proyecto"
        mark_failed(error_text, baseline_id)
        fail(error_text)

    branch_info = dict(entry["gir_branch"])

    # ── 2. Pipelines que genera la automatizacion en la rama ──
    print(f"\nEsperando pipelines de '{branch_name}' "
          f"(hasta {PIPELINES_ESPERADOS}; maximo {NUEVO_PIPELINE_ESPERA}s sin que aparezca uno nuevo)...")
    pipelines, last_new_time = discover_pipelines(project_id, branch_name, baseline_id)

    if not pipelines:
        message = (
            f"GitLab no creo ningun pipeline para la rama '{branch_name}' "
            f"en {NUEVO_PIPELINE_ESPERA}s (revisa workflow:rules del proyecto)"
        )
        print(f"ERROR: {message}")
        mark_failed(message, baseline_id)
        sys.exit(1)

    if len(pipelines) < PIPELINES_ESPERADOS:
        print(f"AVISO: solo se detectaron {len(pipelines)} de {PIPELINES_ESPERADOS} pipelines esperados; "
              f"se toma el ultimo.")

    pipeline = pipelines[-1]
    pipeline_id = pipeline["id"]
    seen_ids = [p["id"] for p in pipelines]
    print(f"\nSe toma el ULTIMO pipeline: {describe(pipeline)}")

    def mark_running(d):
        g, e = find_group_and_project(d)
        g["status"] = "running"
        e["gir_branch"].update(branch_info)
        e["error"] = None
        e["updated_at"] = now_iso()
        e["pipeline"] = {
            "id": pipeline_id,
            "url": pipeline.get("web_url"),
            "status": "running",
            "pipelines_vistos": seen_ids,
            "started_at": now_iso(),
            "finished_at": None,
        }
        run = stamp_run(e, baseline_id)
        run["retries"] = 0
        run.pop("last_refresh_at", None)

    update_campaign_document(mark_running, f"chore(gir): {GIR_PROJECT_ID} pipeline {pipeline_id} ({GIR_ID}/{ID_GROUP})")

    # ── 3-4. Esperar el ultimo pipeline y guardar el resultado ──
    result = follow_and_save(entry, project_id, project_name, branch_name, baseline_id, pipelines, last_new_time, False)
    if result != "success":
        sys.exit(1)


def main():
    # Salida sin buffer: el log de GitLab muestra cada linea al momento
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    for name, value in (
        ("CI_API_V4_URL", CI_API_V4_URL), ("ACCESS_TOKEN", ACCESS_TOKEN),
        ("CI_PROJECT_ID", CI_PROJECT_ID),
        ("DATOS_ORQUESTADOR_PROJECT_ID", DATOS_ORQUESTADOR_PROJECT_ID),
        ("GIR_ID", GIR_ID), ("ID_GROUP", ID_GROUP),
    ):
        if not value:
            fail(f"{name} esta vacio")

    if GIR_PROJECT_ID:
        run_project_mode()
    else:
        run_group_mode()


if __name__ == "__main__":
    main()

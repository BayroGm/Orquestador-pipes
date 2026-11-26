#!/usr/bin/env python3
"""
Pipeline GIR - job generado dinamicamente "grupo-<id>" / "<proyecto>".

Recibe estas variables:
  GIR_ID          -> identifica la campaña (carpeta en datos_orquestador)
  ID_GROUP        -> group_id al que pertenece el job (ej: "G01")
  GIR_PROJECT_ID  -> (OPCIONAL) project_id del proyecto que le toca a ESTE job

Dos modos:

  1) SIN GIR_PROJECT_ID  (modo grupo, comportamiento original)
     Por cada proyecto del grupo borra/crea la rama GIR y termina.
     NO espera ningun pipeline.

  2) CON GIR_PROJECT_ID  (modo proyecto, un job por proyecto)
     a. Borra y recrea la rama GIR del proyecto (igual que el modo grupo).
     b. Localiza el pipeline que GitLab crea por esa rama nueva.
     c. Espera a que ese pipeline termine (el MISMO job es el monitor).
     d. Guarda el resultado en ejecuciones-pendientes.json.
     e. Termina en verde si el pipeline fue SUCCESS y en rojo si no.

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

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

# Modo proyecto: espera del pipeline
PIPELINE_APPEAR_TIMEOUT = int(os.getenv("GIR_PIPELINE_APPEAR_TIMEOUT", "300"))   # s para que GitLab cree el pipeline
PIPELINE_TIMEOUT = int(os.getenv("GIR_PIPELINE_TIMEOUT", "7200"))                # s para que el pipeline termine
CHECK_INTERVAL = int(os.getenv("GIR_CHECK_INTERVAL", "15"))
MAX_POLL_ERRORS = int(os.getenv("GIR_MAX_POLL_ERRORS", "20"))
SAVE_RETRIES = int(os.getenv("GIR_SAVE_RETRIES", "20"))

FAILED_PIPELINE_STATES = ("failed", "canceled", "cancelled", "skipped")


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
    """
    Borra y recrea la rama GIR del proyecto.
    Retorna el sha del commit de la rama nueva ("" si no se pudo saber).
    """
    project_id = project_entry["project_id"]
    branch_name = project_entry["gir_branch"]["name"]
    default_branch = project_entry.get("default_branch")

    if not default_branch:
        project_entry["status"] = "failed"
        project_entry["error"] = "No hay default_branch registrado para este proyecto"
        print(f"  [{project_id}] ERROR: sin default_branch registrado, se marca como failed")
        return ""

    sha = ""
    existing_branch = get_branch(project_id, branch_name)
    if existing_branch is not None:
        print(f"  [{project_id}] rama '{branch_name}' ya existia -> se borra y se vuelve a crear")
        delete_branch(project_id, branch_name)
        created = create_branch(project_id, branch_name, default_branch)
        project_entry["gir_branch"]["existed_before"] = True
    else:
        print(f"  [{project_id}] rama '{branch_name}' no existia -> se crea desde '{default_branch}'")
        created = create_branch(project_id, branch_name, default_branch)
        project_entry["gir_branch"]["existed_before"] = False

    if isinstance(created, dict):
        sha = str((created.get("commit") or {}).get("id") or "")

    project_entry["gir_branch"]["created_by_campaign"] = True
    project_entry["error"] = None
    project_entry["updated_at"] = now_iso()
    return sha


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


def find_new_pipeline(project_id, branch, baseline_id, sha):
    """
    Espera al pipeline que GitLab crea por la rama recien creada.
    Solo cuenta pipelines con id mayor a la linea base (la rama se recrea desde
    el mismo commit, asi que el sha por si solo no distingue corridas).
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({"ref": branch, "order_by": "id", "sort": "desc", "per_page": 20})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines?{params}"

    deadline = time.time() + PIPELINE_APPEAR_TIMEOUT
    while True:
        status, body = api_request("GET", url, fail_on_network_error=False)
        if status == 200 and isinstance(body, list):
            candidates = [p for p in body if int(p["id"]) > baseline_id]
            if sha:
                candidates = [p for p in candidates if not p.get("sha") or p.get("sha") == sha]
            if candidates:
                return min(candidates, key=lambda p: int(p["id"]))
        if time.time() >= deadline:
            return None
        time.sleep(5)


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


def wait_for_pipeline(project_id, pipeline_id):
    """
    Espera a que el pipeline termine.
    Retorna (resultado, pipeline) con resultado en:
    success | failed | canceled | skipped | timeout | error
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{pipeline_id}"

    start = time.time()
    last_status = None
    errors = 0
    pipeline = {}

    while True:
        status_code, body = api_request("GET", url, fail_on_network_error=False)

        if status_code in (401, 403, 404):
            print(f"ERROR: sin acceso al pipeline {pipeline_id} (HTTP {status_code})")
            return "error", pipeline

        if status_code != 200 or not isinstance(body, dict):
            errors += 1
            print(f"WARN: no se pudo consultar el pipeline ({errors}/{MAX_POLL_ERRORS})")
            if errors >= MAX_POLL_ERRORS:
                return "error", pipeline
        else:
            errors = 0
            pipeline = body
            current = str(body.get("status", "")).lower()

            if current != last_status:
                elapsed = int(time.time() - start)
                note = " (esperando accion manual)" if current == "manual" else ""
                print(f"Pipeline {pipeline_id}: {current}{note} (elapsed={elapsed}s)")
                last_status = current
                sys.stdout.flush()

            if current == "success":
                return "success", pipeline
            if current in FAILED_PIPELINE_STATES:
                return ("canceled" if current == "cancelled" else current), pipeline

        if time.time() - start >= PIPELINE_TIMEOUT:
            return "timeout", pipeline
        time.sleep(CHECK_INTERVAL)


def build_project_note(entry, result, pipeline):
    icon = "✅" if result == "success" else "❌"
    url = pipeline.get("web_url") if pipeline else ""
    link = f"[#{pipeline.get('id')}]({url})" if url else "sin pipeline"
    return (
        f"{icon} Grupo `{ID_GROUP}` — `{entry['project_id']}` {entry.get('project_name', '')} "
        f"-> rama `{entry['gir_branch']['name']}` | pipeline {link}: **{result}**"
    )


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

    def mark_failed(message):
        def mutator(d):
            g, e = find_group_and_project(d)
            g["status"] = "running"
            e["status"] = "failed"
            e["error"] = message
            e["updated_at"] = now_iso()
        update_campaign_document(mutator, f"chore(gir): {GIR_PROJECT_ID} fallo ({GIR_ID}/{ID_GROUP})")

    # ── 1. Rama GIR ──
    baseline_id = latest_pipeline_id(project_id, branch_name)
    print(f"Pipeline previo mas reciente en '{branch_name}': {baseline_id or 'ninguno'}")

    try:
        sha = process_project(entry)
    except SystemExit:
        mark_failed("No se pudo crear la rama GIR (ver log del job)")
        raise

    if entry.get("status") == "failed":
        branch_info = dict(entry["gir_branch"])
        error_text = entry.get("error") or "Error preparando el proyecto"
        mark_failed(error_text)
        fail(error_text)

    branch_info = dict(entry["gir_branch"])

    # ── 2. Pipeline que genero la rama ──
    print(f"\nEsperando el pipeline de '{branch_name}' (max {PIPELINE_APPEAR_TIMEOUT}s)...")
    pipeline = find_new_pipeline(project_id, branch_name, baseline_id, sha)

    if pipeline is None:
        message = (
            f"GitLab no creo ningun pipeline para la rama '{branch_name}' "
            f"en {PIPELINE_APPEAR_TIMEOUT}s (revisa workflow:rules del proyecto)"
        )
        print(f"ERROR: {message}")
        mark_failed(message)
        sys.exit(1)

    pipeline_id = pipeline["id"]
    print(f"Pipeline encontrado: id={pipeline_id} url={pipeline.get('web_url')}")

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
            "started_at": now_iso(),
            "finished_at": None,
        }

    update_campaign_document(mark_running, f"chore(gir): {GIR_PROJECT_ID} pipeline {pipeline_id} ({GIR_ID}/{ID_GROUP})")

    # ── 3. Esperar el pipeline ──
    print("")
    result, final = wait_for_pipeline(project_id, pipeline_id)
    if result in FAILED_PIPELINE_STATES or result == "canceled":
        print_failed_jobs(project_id, pipeline_id)

    # ── 4. Guardar resultado ──
    def mark_finished(d):
        g, e = find_group_and_project(d)
        pipe = e.get("pipeline") or {}
        pipe.update({
            "id": pipeline_id,
            "url": final.get("web_url") or pipeline.get("web_url"),
            "status": result,
            "finished_at": now_iso(),
        })
        e["pipeline"] = pipe
        e["updated_at"] = now_iso()
        if result == "success":
            e["error"] = None
        else:
            e["status"] = "failed"
            e["error"] = f"Pipeline {pipeline_id} termino con estado '{result}'"

    final_doc = update_campaign_document(
        mark_finished, f"chore(gir): {GIR_PROJECT_ID} pipeline {pipeline_id} {result} ({GIR_ID}/{ID_GROUP})"
    )

    mr_info = final_doc.get("campaign_merge_request", {})
    if mr_info.get("iid"):
        create_mr_note(mr_info["project_id"], mr_info["iid"], build_project_note(entry, result, final or pipeline))

    log_block(f"Proyecto {GIR_PROJECT_ID} ({project_name})", [
        f"GIR_ID: {GIR_ID} / grupo {ID_GROUP}",
        f"Rama: {branch_name}",
        f"Pipeline: {pipeline_id} -> {result}",
    ])

    if result != "success":
        sys.exit(1)


def main():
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

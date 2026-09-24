#!/usr/bin/env python3
"""
Pipeline GIR - job "ejecutar-grupos-gir" (reconciliacion / seguimiento).

La aprobacion de la campania es el MERGE real del MR de campaña:

    source_branch : golden-image-refresh        (developer edita gir.json)
    target_branch : golden-image-refresh-aux     (rama 100% automatica)

Este job se dispara:

  1. AUTOMATICAMENTE, justo despues de que alguien aprueba y mergea el
     MR (el merge hace push a golden-image-refresh-aux ->
     CI_PIPELINE_SOURCE == "push"). IMPORTANTE: un push a esa rama NO
     es por si solo evidencia suficiente de que hubo un merge real
     aprobado (podria ser cualquier otro push accidental). Por eso,
     cuando el pipeline viene de un "push", este script primero
     VERIFICA que el commit actual (CI_COMMIT_SHA) coincida exactamente
     con el merge_commit_sha del MR de campaña mas reciente ya
     fusionado. Si no coincide, no se hace nada (no es el merge de
     aprobacion) y el job termina limpio (exit 0).

  2. MANUALMENTE en corridas posteriores (CI_PIPELINE_SOURCE == "web"),
     para seguir el avance/reconciliar el estado de los MRs individuales
     de cada proyecto, sin necesidad de que haya un nuevo merge cada vez.
     En este caso NO se exige la verificacion de merge_commit_sha (un
     humano decidio explicitamente correrlo).

Que hace, por cada proyecto de cada grupo, en una sola pasada (sin loops
bloqueantes):

  status == "pending":
      - Verifica si existe la rama "golden-image-refresh" en el proyecto.
          NO existe -> la crea a partir de su default_branch.
          SI existe -> la reutiliza.
      - Verifica si ya hay un pipeline reciente en esa rama que siga
        activo (running/pending). Si hay, no duplica. Si no, dispara uno.
      status pasa a "gir_running".

  status == "gir_running":
      - Consulta el estado actual del pipeline GIR registrado.
      - Busca si ya existe un Merge Request con source_branch=
        "golden-image-refresh" en ese proyecto (el MR individual que el
        propio pipeline GIR de esa app genera hacia su rama principal).
          Encontrado y "opened"  -> status "waiting_approval".
          Encontrado y "merged"  -> status "merged".
          Encontrado y "closed"  -> status "failed".
          No encontrado todavia  -> se queda en "gir_running".
      - Si el pipeline GIR fallo o se cancelo -> status "failed".

  status == "waiting_approval":
      - Vuelve a consultar ese mismo MR individual.

  status == "failed":
      - Si retry_count < GIR_MAX_RETRIES: se reinicia a "pending" y se
        reintenta EN ESTA MISMA pasada.

  status == "merged":
      - No se toca.

Al final: se recalcula el status de cada grupo/campania, se persiste
ejecuciones-pendientes.json en un solo commit, y se publica un
comentario de resumen en el MR de campania.

Solo libreria estandar (sin requests/pytest).
"""

import json
import os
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

# Direccion oficial del MR de campania (ver gir_preparar_grupos.py):
#   source = golden-image-refresh      (developer edita gir.json)
#   target = golden-image-refresh-aux  (rama automatica, dispara ejecucion)
CAMPAIGN_SOURCE_BRANCH = os.getenv("CAMPAIGN_SOURCE_BRANCH", "golden-image-refresh").strip()
CAMPAIGN_TARGET_BRANCH = os.getenv("CAMPAIGN_TARGET_BRANCH", "golden-image-refresh-aux").strip()
GIR_BRANCH_NAME = os.getenv("GIR_BRANCH_NAME", "golden-image-refresh").strip()

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

GIR_ID_OVERRIDE = os.getenv("GIR_ID_OVERRIDE", "").strip()

GIR_MAX_RETRIES = int(os.getenv("GIR_MAX_RETRIES", "2").strip() or "2")

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def log_block(title, lines):
    print(f"\n=== {title} ===")
    for line in lines:
        print(f"  - {line}")
    print()


def api_request(method, url, payload=None, expect_json=True, max_retries=3):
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
            body = json.loads(raw) if (expect_json and raw) else raw
            return e.code, body
        except urllib.error.URLError as e:
            last_error = str(e)
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
                continue
            fail(f"Fallo de red al llamar {method} {url}: {last_error}")

    fail(f"No se pudo completar la solicitud tras {max_retries} intentos: {last_error}")


def get_project(project_id):
    encoded = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded}"
    status, body = api_request("GET", url)
    if status == 404:
        return None
    if status != 200:
        fail(f"Error consultando proyecto {project_id}: HTTP {status} - {body}")
    return body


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


def find_latest_merged_merge_request(project_id, source_branch, target_branch):
    """
    Busca el MR de campaña MAS RECIENTE ya fusionado para ese par
    source/target.
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({
        "state": "merged", "source_branch": source_branch, "target_branch": target_branch,
        "per_page": 1, "order_by": "updated_at", "sort": "desc",
    })
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests?{params}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"Error buscando MR fusionado ({source_branch} -> {target_branch}) en {project_id}: HTTP {status} - {body}")
    if isinstance(body, list) and len(body) > 0:
        return body[0]
    return None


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


def create_branch(project_id, branch, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches"
    params = urllib.parse.urlencode({"branch": branch, "ref": ref})
    status, body = api_request("POST", f"{url}?{params}")
    if status == 201:
        return body
    fail(f"Error creando rama '{branch}' (desde '{ref}') en proyecto {project_id}: HTTP {status} - {body}")


def list_pipelines(project_id, ref, per_page=1, sha=None):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = {"order_by": "id", "sort": "desc", "per_page": per_page}
    if ref:
        params["ref"] = ref
    if sha:
        params["sha"] = sha
    query = urllib.parse.urlencode(params)
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines?{query}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"Error listando pipelines de proyecto {project_id}: HTTP {status} - {body}")
    return body if isinstance(body, list) else []


def trigger_pipeline(project_id, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipeline"
    status, body = api_request("POST", url, payload={"ref": ref})
    if status == 201:
        return body
    fail(f"Error disparando pipeline en proyecto {project_id}@{ref}: HTTP {status} - {body}")


def create_mr_note(project_id, mr_iid, body_text):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/notes"
    status, body = api_request("POST", url, payload={"body": body_text})
    if status != 201:
        fail(f"Error publicando comentario en MR !{mr_iid}: HTTP {status} - {body}")
    return body


ACTIVE_PIPELINE_STATUSES = {"created", "waiting_for_resource", "preparing", "pending", "running"}
TERMINAL_FAILED_PIPELINE_STATUSES = {"failed", "canceled", "skipped"}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def process_pending(project_entry):
    project_id = project_entry["project_id"]
    branch_name = project_entry["gir_branch"]["name"]

    branch = get_branch(project_id, branch_name)
    if branch is None:
        project_data = get_project(project_id)
        if project_data is None:
            project_entry["status"] = "failed"
            project_entry["error"] = f"El proyecto {project_id} ya no existe o no hay acceso"
            return
        default_branch = project_data.get("default_branch")
        create_branch(project_id, branch_name, default_branch)
        project_entry["gir_branch"]["existed_before"] = False
        project_entry["gir_branch"]["created_by_campaign"] = True
        print(f"  [{project_id}] rama '{branch_name}' creada desde '{default_branch}'")
    else:
        project_entry["gir_branch"]["existed_before"] = True
        project_entry["gir_branch"]["created_by_campaign"] = False
        print(f"  [{project_id}] rama '{branch_name}' ya existia, se reutiliza")

    recent = list_pipelines(project_id, branch_name, per_page=1)
    active = recent[0] if recent and recent[0].get("status") in ACTIVE_PIPELINE_STATUSES else None

    if active:
        pipeline = active
        print(f"  [{project_id}] ya hay un pipeline activo ({pipeline['id']}), no se duplica")
    else:
        pipeline = trigger_pipeline(project_id, branch_name)
        print(f"  [{project_id}] pipeline disparado: {pipeline['id']}")

    project_entry["gir_pipeline"]["pipeline_id"] = pipeline["id"]
    project_entry["gir_pipeline"]["pipeline_url"] = pipeline.get("web_url")
    project_entry["gir_pipeline"]["status"] = pipeline.get("status")
    project_entry["gir_pipeline"]["attempt"] += 1
    project_entry["status"] = "gir_running"
    project_entry["error"] = None


def process_gir_running(project_entry):
    project_id = project_entry["project_id"]
    branch_name = project_entry["gir_branch"]["name"]
    pipeline_id = project_entry["gir_pipeline"]["pipeline_id"]

    if pipeline_id:
        encoded_project = urllib.parse.quote(str(project_id), safe="")
        url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines/{pipeline_id}"
        status_code, pipeline = api_request("GET", url)
        if status_code == 200:
            project_entry["gir_pipeline"]["status"] = pipeline.get("status")

    pipeline_status = project_entry["gir_pipeline"]["status"]

    # Buscamos el MR SIN filtrar por target (puede ir a cualquier rama
    # segun default_branch original del proyecto), pero SI filtrando
    # por source_branch=golden-image-refresh, sin importar el estado.
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({
        "source_branch": branch_name, "per_page": 1,
        "order_by": "created_at", "sort": "desc",
    })
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests?{params}"
    status_code, body = api_request("GET", url)
    mr = body[0] if status_code == 200 and isinstance(body, list) and body else None

    if mr:
        project_entry["merge_request"]["iid"] = mr["iid"]
        project_entry["merge_request"]["reference"] = f"{project_id}!{mr['iid']}"
        project_entry["merge_request"]["url"] = mr["web_url"]
        project_entry["merge_request"]["state"] = mr.get("state")
        project_entry["merge_request"]["merge_commit_sha"] = mr.get("merge_commit_sha")

        if mr.get("state") == "merged":
            project_entry["status"] = "merged"
            merge_sha = mr.get("merge_commit_sha")
            if merge_sha:
                main_pipelines = list_pipelines(project_id, ref=None, per_page=1, sha=merge_sha)
                if main_pipelines:
                    project_entry["main_pipeline"]["pipeline_id"] = main_pipelines[0]["id"]
                    project_entry["main_pipeline"]["pipeline_url"] = main_pipelines[0].get("web_url")
                    project_entry["main_pipeline"]["status"] = main_pipelines[0].get("status")
            print(f"  [{project_id}] MR !{mr['iid']} ya fue mergeado")
            return
        elif mr.get("state") == "closed":
            project_entry["status"] = "failed"
            project_entry["error"] = f"MR !{mr['iid']} fue cerrado sin merge"
            print(f"  [{project_id}] MR !{mr['iid']} cerrado sin merge")
            return
        else:
            project_entry["status"] = "waiting_approval"
            print(f"  [{project_id}] MR !{mr['iid']} abierto, esperando aprobacion")
            return

    if pipeline_status in TERMINAL_FAILED_PIPELINE_STATUSES:
        project_entry["status"] = "failed"
        project_entry["error"] = f"Pipeline GIR {pipeline_id} termino en estado '{pipeline_status}'"
        print(f"  [{project_id}] pipeline GIR fallo ({pipeline_status})")
        return

    print(f"  [{project_id}] pipeline GIR sigue en '{pipeline_status}', aun sin MR individual")


def process_waiting_approval(project_entry):
    project_id = project_entry["project_id"]
    mr_iid = project_entry["merge_request"]["iid"]
    if not mr_iid:
        project_entry["status"] = "gir_running"
        return

    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}"
    status_code, mr = api_request("GET", url)
    if status_code != 200:
        print(f"  [{project_id}] no se pudo consultar MR !{mr_iid}: HTTP {status_code}")
        return

    project_entry["merge_request"]["state"] = mr.get("state")
    project_entry["merge_request"]["merge_commit_sha"] = mr.get("merge_commit_sha")

    if mr.get("state") == "merged":
        project_entry["status"] = "merged"
        merge_sha = mr.get("merge_commit_sha")
        if merge_sha:
            main_pipelines = list_pipelines(project_id, ref=None, per_page=1, sha=merge_sha)
            if main_pipelines:
                project_entry["main_pipeline"]["pipeline_id"] = main_pipelines[0]["id"]
                project_entry["main_pipeline"]["pipeline_url"] = main_pipelines[0].get("web_url")
                project_entry["main_pipeline"]["status"] = main_pipelines[0].get("status")
        print(f"  [{project_id}] MR !{mr_iid} ya fue mergeado")
    elif mr.get("state") == "closed":
        project_entry["status"] = "failed"
        project_entry["error"] = f"MR !{mr_iid} fue cerrado sin merge"
        print(f"  [{project_id}] MR !{mr_iid} cerrado sin merge")
    else:
        print(f"  [{project_id}] MR !{mr_iid} sigue abierto")


def process_failed(project_entry):
    project_id = project_entry["project_id"]
    if project_entry["retry_count"] < GIR_MAX_RETRIES:
        project_entry["retry_count"] += 1
        project_entry["status"] = "pending"
        project_entry["error"] = None
        print(f"  [{project_id}] reintentando (intento {project_entry['retry_count']}/{GIR_MAX_RETRIES})")
        process_pending(project_entry)
    else:
        print(f"  [{project_id}] alcanzo el maximo de reintentos ({GIR_MAX_RETRIES}), requiere intervencion manual")


def process_project(project_entry):
    project_entry["updated_at"] = now_iso()
    status = project_entry["status"]

    if status == "pending":
        process_pending(project_entry)
    elif status == "gir_running":
        process_gir_running(project_entry)
    elif status == "waiting_approval":
        process_waiting_approval(project_entry)
    elif status == "failed":
        process_failed(project_entry)
    elif status == "merged":
        pass
    else:
        print(f"  [{project_entry['project_id']}] status desconocido '{status}', se deja igual")


def compute_group_status(group):
    statuses = [p["status"] for p in group["projects"]]
    if all(s == "merged" for s in statuses):
        return "success"
    if any(s == "failed" for s in statuses) and all(s in ("failed", "merged") for s in statuses):
        return "partial_success" if any(s == "merged" for s in statuses) else "failed"
    if any(s in ("pending", "gir_running", "waiting_approval") for s in statuses):
        return "running"
    return "pending"


def compute_campaign_status(groups):
    statuses = [g["status"] for g in groups]
    if all(s == "success" for s in statuses):
        return "success"
    if all(s in ("success", "failed", "partial_success") for s in statuses):
        return "partial_success" if any(s in ("success", "partial_success") for s in statuses) else "failed"
    return "running"


def build_summary_comment(execution_document):
    counts = {}
    for group in execution_document["groups"]:
        for project in group["projects"]:
            counts[project["status"]] = counts.get(project["status"], 0) + 1

    lines = [
        f"### Ejecución GIR `{execution_document['gir_id']}` — actualización de estado",
        "",
    ]
    for status, count in sorted(counts.items()):
        lines.append(f"- **{status}**: {count}")
    lines.append("")
    lines.append(f"Estado general de la campaña: **{execution_document['status']}**")
    return "\n".join(lines)


def resolve_gir_id_and_mr():
    if GIR_ID_OVERRIDE:
        mr_iid = GIR_ID_OVERRIDE.replace("GIR-MR", "")
        encoded_project = urllib.parse.quote(str(CI_PROJECT_ID), safe="")
        url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}"
        status_code, mr = api_request("GET", url)
        if status_code != 200:
            fail(f"GIR_ID_OVERRIDE apunta a un MR que no se pudo consultar: HTTP {status_code} - {mr}")
        return GIR_ID_OVERRIDE, mr

    mr = find_latest_merged_merge_request(CI_PROJECT_ID, CAMPAIGN_SOURCE_BRANCH, CAMPAIGN_TARGET_BRANCH)
    if mr is None:
        print(f"No hay ningun MR fusionado ({CAMPAIGN_SOURCE_BRANCH} -> {CAMPAIGN_TARGET_BRANCH}) todavia. Nada que ejecutar.")
        sys.exit(0)

    pipeline_source = os.getenv("CI_PIPELINE_SOURCE", "").strip()
    if pipeline_source == "push":
        # Un push a la rama automatica NO es por si solo evidencia de
        # que hubo un merge real aprobado. Verificamos que el commit
        # actual sea EXACTAMENTE el merge_commit_sha de este MR.
        current_sha = os.getenv("CI_COMMIT_SHA", "").strip()
        merge_sha = mr.get("merge_commit_sha")
        if not current_sha or not merge_sha or current_sha != merge_sha:
            print(
                f"Este push (sha={current_sha or '?'}) NO corresponde al "
                f"merge_commit_sha del MR de campaña !{mr['iid']} "
                f"(merge_commit_sha={merge_sha or '?'}). No es el merge de "
                "aprobacion de la campaña; no se hace nada."
            )
            sys.exit(0)
        print(f"Verificado: este push SI corresponde al merge del MR de campaña !{mr['iid']}")

    return f"GIR-MR{mr['iid']}", mr


def main():
    if not CI_API_V4_URL:
        fail("CI_API_V4_URL esta vacio")
    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN esta vacio")
    if not CI_PROJECT_ID:
        fail("CI_PROJECT_ID esta vacio")
    if not DATOS_ORQUESTADOR_PROJECT_ID:
        fail("DATOS_ORQUESTADOR_PROJECT_ID esta vacio")

    print("====================================")
    print("Ejecutando grupos de campaña GIR")
    print("====================================")

    gir_id, mr = resolve_gir_id_and_mr()
    print(f"GIR_ID: {gir_id}  (MR !{mr['iid']})")

    campaign_path = f"{GIR_DATA_DIR}/{gir_id}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)
    if raw_existing is None:
        fail(f"No existe '{campaign_path}' en datos_orquestador. Corre primero gir_preparar_grupos.py")

    execution_document = json.loads(raw_existing)

    for group in execution_document["groups"]:
        print(f"\n-- Grupo {group['group_id']} --")
        for project_entry in group["projects"]:
            process_project(project_entry)
        group["status"] = compute_group_status(group)

    execution_document["status"] = compute_campaign_status(execution_document["groups"])
    execution_document["updated_at"] = now_iso()

    commit = create_commit(
        DATOS_ORQUESTADOR_PROJECT_ID,
        DATOS_ORQUESTADOR_BRANCH,
        f"chore(gir): actualizar estado de {gir_id}",
        [{
            "action": "update",
            "file_path": campaign_path,
            "content": json.dumps(execution_document, indent=2, ensure_ascii=False) + "\n",
        }],
    )
    if commit is None:
        fail(f"No se pudo actualizar '{campaign_path}' en datos_orquestador")

    comment = build_summary_comment(execution_document)
    create_mr_note(CI_PROJECT_ID, mr["iid"], comment)

    log_block("Ejecución actualizada", [
        f"GIR_ID: {gir_id}",
        f"Estado de campaña: {execution_document['status']}",
        f"Commit: {commit.get('id')}",
        f"Comentario publicado en MR !{mr['iid']}",
    ])


if __name__ == "__main__":
    main()

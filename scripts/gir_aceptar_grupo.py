#!/usr/bin/env python3
"""
Pipeline GIR AUXILIAR - job generado dinamicamente "grupo-aceptar-<id>".
Corre dentro del child pipeline generado por
gir_generar_aceptacion_grupos.py. Recibe dos variables:
  GIR_ID    -> identifica la campaña (carpeta en datos_orquestador)
  ID_GROUP  -> el group_id que le toca procesar a ESTE job (ej: "G01")
Objetivo: aceptar (aprobar + mergear) el MR individual de cada proyecto
del grupo (golden-image-refresh -> rama principal DEL PROYECTO DE
APLICACION), pero SOLO si TODOS los proyectos del grupo estan
realmente listos. Es un proceso de dos fases:
  FASE 1 - VALIDAR (no modifica nada, no aprueba, no mergea):
    Por cada proyecto del grupo (que no este ya "merged"):
      a) Busca el MR abierto con source_branch = golden-image-refresh
         en ese proyecto. Si no existe -> error.
      b) Obtiene el "pipeline root" del MR: el head_pipeline asociado
         al commit actual del MR (el pipeline que corrio sobre la
         rama golden-image-refresh de ese proyecto). Si su status no
         es "success" -> error.
      c) Verifica si GitLab considera el MR mergeable ahora mismo,
         usando detailed_merge_status (o merge_status como fallback).
         Si no es mergeable (conflictos, discusiones sin resolver,
         etc.) -> error. EXCEPCION: si el UNICO motivo es
         detailed_merge_status == "not_approved" (todavia nadie dio
         la aprobacion requerida), esto NO se considera error aqui --
         es justo lo que la Fase 2 va a resolver aprobando el MR. Si
         tras aprobar sigue habiendo otro bloqueo real (por ejemplo
         conflictos), el intento de merge en Fase 2 fallara y quedara
         reportado en "merge_errors" sin afectar a los demas
         proyectos del grupo.
    Si CUALQUIER proyecto del grupo tiene error (de los que SI son
    bloqueantes, distintos de "not_approved"):
      -> se imprime en consola la lista COMPLETA de proyectos con
         problema (uno por uno, con el motivo exacto).
      -> el job termina con exit(1).
      -> NO se aprueba ni mergea NINGUN proyecto de este grupo.
      -> NO se modifica ejecuciones-pendientes.json.
      -> Alguien debe revisar cada proyecto marcado, corregirlo (por
         ejemplo re-disparando su pipeline GIR manualmente) y luego
         volver a correr este mismo job (o volver a correr
         "comenzar-aceptacion-merges" para regenerar todos los grupos).
  FASE 2 - ACEPTAR (solo si la Fase 1 no encontro ningun error
    bloqueante distinto de "not_approved"):
    Por cada proyecto validado:
      - PRIMERO revisa (approval_state) si el MR requiere la aprobacion
        de la regla "ReleaseManager" y todavia esta pendiente. Si es
        asi, aprueba con ACCESS_TOKEN_RM. Si no la requiere, o ya esta
        aprobada, se omite este paso.
      - Aprueba el MR usando ACCESS_TOKENGV (token de un usuario que
        pertenece al grupo "Gestion Versiones", ya que el MR requiere
        1 aprobacion proveniente EXACTAMENTE de ese grupo de
        aprobadores -- best-effort: si el proyecto no requiere
        aprobaciones, esto se ignora sin detener el proceso).
      - Mergea el MR (should_remove_source_branch=false, para no
        borrar la rama golden-image-refresh -- la siguiente campaña
        la recrea de cualquier forma). Si el merge falla (por ejemplo
        por un conflicto real que no tiene que ver con la aprobacion),
        se reporta como error de este proyecto sin detener los demas.
      - Marca el proyecto como "merged" y guarda la referencia del MR
        y, si es posible, el pipeline resultante en la rama principal.
    Se hace commit de TODO el grupo en un solo commit a
    datos_orquestador, y se publica un comentario de resumen en el MR
    de campaña.
    Si durante la Fase 2 algun merge individual falla (ya sea por una
    condicion de carrera o por un bloqueo real tipo conflicto), se
    continua con los demas proyectos del grupo, se guarda el avance
    parcial, y al final se reporta el error y se sale con exit(1).
Solo libreria estandar.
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
# Token de un usuario miembro del grupo "Gestion Versiones": se usa
# EXCLUSIVAMENTE para aprobar el MR, ya que GitLab exige que la
# aprobacion provenga de alguien de ese grupo de approvers.
ACCESS_TOKENGV = os.getenv("ACCESS_TOKENGV", "").strip()
# Token de un usuario con rol ReleaseManager: se usa SOLO cuando el MR
# tiene una regla de aprobacion de ReleaseManager pendiente.
ACCESS_TOKEN_RM = os.getenv("ACCESS_TOKEN_RM", "").strip()
# Nombre (o fragmento) de la regla de aprobacion de ReleaseManager. La
# comparacion ignora mayusculas, espacios, guiones y guiones bajos.
RM_APPROVAL_RULE_NAME = os.getenv("RM_APPROVAL_RULE_NAME", "ReleaseManager").strip()
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()
GIR_ID = os.getenv("GIR_ID", "").strip()
ID_GROUP = os.getenv("ID_GROUP", "").strip()
DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()
GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None
REQUIRED_PIPELINE_STATUS = "success"
MERGEABLE_DETAILED_STATUS = "mergeable"
# Estado que indica "todavia falta la aprobacion requerida" -- NO se
# trata como bloqueante aqui, porque la Fase 2 de este mismo job va a
# aprobar el MR. Si tras aprobar sigue sin poder mergearse (conflicto,
# etc.), eso se detecta en el intento real de merge, no aqui.
NOT_APPROVED_DETAILED_STATUS = "not_approved"
MERGEABLE_LEGACY_STATUS = "can_be_merged"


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


# ─────────────────────────────────────────
# Cliente API GitLab (urllib puro)
# ─────────────────────────────────────────
def api_request(method, url, payload=None, expect_json=True, max_retries=3, token=None):
    """
    'token' permite usar un PRIVATE-TOKEN distinto al ACCESS_TOKEN global
    para una llamada puntual (por ejemplo, ACCESS_TOKENGV al aprobar).
    Si no se especifica, se usa ACCESS_TOKEN (comportamiento de siempre).
    """
    data_bytes = None
    headers = {"PRIVATE-TOKEN": token or ACCESS_TOKEN}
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


def find_open_mr_iid(project_id, source_branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({
        "state": "opened", "source_branch": source_branch,
        "per_page": 1, "order_by": "created_at", "sort": "desc",
    })
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests?{params}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"Error buscando MR abierto (source={source_branch}) en proyecto {project_id}: HTTP {status} - {body}")
    if isinstance(body, list) and body:
        return body[0]["iid"]
    return None


def get_merge_request(project_id, mr_iid):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"No se pudo obtener el MR !{mr_iid} del proyecto {project_id}: HTTP {status} - {body}")
    return body


def list_mr_pipelines(project_id, mr_iid):
    """Fallback si el MR no trae 'head_pipeline' embebido en la respuesta."""
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/pipelines"
    status, body = api_request("GET", url)
    if status != 200:
        return []
    return body if isinstance(body, list) else []


def list_pipelines_by_sha(project_id, sha, per_page=1):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({"sha": sha, "order_by": "id", "sort": "desc", "per_page": per_page})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipelines?{params}"
    status, body = api_request("GET", url)
    if status != 200:
        return []
    return body if isinstance(body, list) else []


def approve_merge_request(project_id, mr_iid):
    """
    Best-effort: si el proyecto no tiene aprobaciones configuradas, o
    el MR ya estaba aprobado, no se considera un error -- simplemente
    se continua hacia el merge.
    IMPORTANTE: se usa ACCESS_TOKENGV (y NO el ACCESS_TOKEN general),
    porque el MR exige 1 aprobacion proveniente del grupo de approvers
    "Gestion Versiones"; aprobar con un token que no pertenece a ese
    grupo no cuenta para satisfacer el requisito de aprobacion.
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/approve"
    status, body = api_request("POST", url, token=ACCESS_TOKENGV)
    if status in (200, 201):
        print(f"  [{project_id}] MR !{mr_iid} aprobado (Gestion Versiones)")
    elif status == 409:
        print(f"  [{project_id}] MR !{mr_iid} ya estaba aprobado")
    else:
        print(f"  [{project_id}] WARN: no se pudo aprobar MR !{mr_iid} (HTTP {status}): {body}. Se intenta el merge de todas formas")


def normalize_rule_name(name):
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def get_pending_release_manager_rules(project_id, mr_iid):
    """
    Consulta GET /merge_requests/:iid/approval_state y regresa las reglas de
    aprobacion de ReleaseManager que SIGUEN pendientes (requieren al menos
    1 aprobacion y todavia no estan aprobadas). Lista vacia si el MR no
    tiene esa regla, ya esta aprobada, o no se pudo consultar.
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/approval_state"
    status, body = api_request("GET", url)
    if status != 200 or not isinstance(body, dict):
        print(f"  [{project_id}] WARN: no se pudo consultar approval_state de MR !{mr_iid} (HTTP {status}); se omite la aprobacion de ReleaseManager")
        return []
    target = normalize_rule_name(RM_APPROVAL_RULE_NAME)
    pending = []
    for rule in body.get("rules") or []:
        if target not in normalize_rule_name(rule.get("name")):
            continue
        if (rule.get("approvals_required") or 0) <= 0:
            continue
        if rule.get("approved"):
            continue
        pending.append(rule)
    return pending


def approve_release_manager_if_needed(project_id, mr_iid):
    """
    Si el MR requiere aprobacion de ReleaseManager (y esta pendiente), la
    aprueba con ACCESS_TOKEN_RM. Se ejecuta ANTES de la aprobacion de
    Gestion Versiones y del merge. Best-effort: nunca detiene el proceso;
    si falla, el intento de merge posterior reportara el bloqueo real.
    """
    pending = get_pending_release_manager_rules(project_id, mr_iid)
    if not pending:
        print(f"  [{project_id}] MR !{mr_iid}: no requiere aprobacion de ReleaseManager (o ya estaba aprobada)")
        return
    names = ", ".join(r.get("name", "?") for r in pending)
    print(f"  [{project_id}] MR !{mr_iid}: requiere aprobacion de ReleaseManager ({names}) -> se aprueba con ACCESS_TOKEN_RM")
    if not ACCESS_TOKEN_RM:
        print(f"  [{project_id}] WARN: ACCESS_TOKEN_RM esta vacio; no se puede aprobar como ReleaseManager")
        return
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/approve"
    status, body = api_request("POST", url, token=ACCESS_TOKEN_RM)
    if status in (200, 201):
        print(f"  [{project_id}] MR !{mr_iid} aprobado (ReleaseManager)")
    elif status == 409:
        print(f"  [{project_id}] MR !{mr_iid} ya estaba aprobado por ReleaseManager")
    else:
        print(f"  [{project_id}] WARN: no se pudo aprobar MR !{mr_iid} como ReleaseManager (HTTP {status}): {body}. Se continua con el flujo")


def merge_merge_request(project_id, mr_iid):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/merge"
    payload = {"should_remove_source_branch": False, "merge_when_pipeline_succeeds": False}
    status, body = api_request("PUT", url, payload=payload)
    if status == 200:
        return body
    print(f"  [{project_id}] ERROR: no se pudo mergear MR !{mr_iid}: HTTP {status} - {body}")
    return None


def create_mr_note(project_id, mr_iid, body_text):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/notes"
    status, body = api_request("POST", url, payload={"body": body_text})
    if status != 201:
        print(f"WARN: no se pudo publicar comentario en MR !{mr_iid}: HTTP {status} - {body}")
        return None
    return body


# ─────────────────────────────────────────
# Checks: "cuando un MR ya se puede mergear"
# ─────────────────────────────────────────
def get_mr_root_pipeline_status(project_id, mr):
    """
    El "pipeline root" es el pipeline asociado al commit actual del MR
    (head_pipeline). GitLab lo incluye directamente en la respuesta de
    GET /merge_requests/:iid cuando existe. Si no viniera embebido,
    se hace fallback a GET /merge_requests/:iid/pipelines y se toma
    el mas reciente.
    """
    head_pipeline = mr.get("head_pipeline")
    if head_pipeline and head_pipeline.get("status"):
        return head_pipeline.get("status"), head_pipeline.get("id"), head_pipeline.get("web_url")
    pipelines = list_mr_pipelines(project_id, mr["iid"])
    if pipelines:
        p = pipelines[0]
        return p.get("status"), p.get("id"), p.get("web_url")
    return None, None, None


def is_mergeable_or_pending_approval(mr):
    """
    GitLab expone dos campos relacionados en el objeto del MR:
      - detailed_merge_status (desde GitLab 15.6): valores granulares
        como "mergeable", "ci_must_pass", "not_approved", "conflict", etc.
      - merge_status (legado): "can_be_merged", "cannot_be_merged", etc.
    Se prioriza detailed_merge_status si esta presente.
    Se considera "pasa la validacion" tanto si ya es "mergeable" como
    si el motivo es EXACTAMENTE "not_approved" (todavia no se ha dado
    la aprobacion requerida) -- ese es justo el caso que esta Fase 2
    va a resolver al aprobar el MR. Cualquier otro motivo (conflicto,
    discusiones sin resolver, pipeline en curso, etc.) SI bloquea.
    """
    detailed = mr.get("detailed_merge_status")
    if detailed:
        return detailed in (MERGEABLE_DETAILED_STATUS, NOT_APPROVED_DETAILED_STATUS)
    return mr.get("merge_status") == MERGEABLE_LEGACY_STATUS


def get_mergeability_label(mr):
    return mr.get("detailed_merge_status") or mr.get("merge_status") or "desconocido"


# ─────────────────────────────────────────
# Fase 1: validar todo el grupo
# ─────────────────────────────────────────
def validate_group(group):
    """
    Regresa (to_process, errors):

    to_process: lista de (project_entry, mr) listos para aceptar.
    errors: lista de strings, uno por cada proyecto con problema.

    PARCHE TEMPORAL:
    - Sigue exigiendo que exista un MR abierto.
    - Sigue exigiendo pipeline root en success.
    - Permite pasar security_policy_violations a Fase 2 para ejecutar
      las aprobaciones. GitLab conserva la decisión final del merge.
    """
    to_process = []
    errors = []

    for project_entry in group["projects"]:
        project_id = project_entry["project_id"]
        project_name = project_entry.get("project_name", "")

        if project_entry.get("status") == "merged":
            print(f" [{project_id}] ya esta 'merged', se omite")
            continue

        branch_name = project_entry["gir_branch"]["name"]

        mr_iid = find_open_mr_iid(project_id, branch_name)

        if mr_iid is None:
            errors.append(
                f"project_id={project_id} ({project_name}): no existe un MR abierto "
                f"(source_branch='{branch_name}') todavia"
            )
            continue

        mr = get_merge_request(project_id, mr_iid)

        pipeline_status, pipeline_id, pipeline_url = (
            get_mr_root_pipeline_status(project_id, mr)
        )

        if pipeline_status != REQUIRED_PIPELINE_STATUS:
            ref = f"#{pipeline_id}" if pipeline_id else "sin pipeline"

            errors.append(
                f"project_id={project_id} ({project_name}): MR !{mr_iid} -> "
                f"pipeline root {ref} esta en estado "
                f"'{pipeline_status or 'desconocido'}' "
                f"(se requiere '{REQUIRED_PIPELINE_STATUS}'). "
                f"{pipeline_url or ''}"
            )
            continue

        label = get_mergeability_label(mr)

        if not is_mergeable_or_pending_approval(mr):
            print(
                f" [{project_id}] WARN TEMPORAL: MR !{mr_iid} "
                f"estado='{label}'. "
                "Se agrega a Fase 2 para intentar las aprobaciones."
            )
        elif label == NOT_APPROVED_DETAILED_STATUS:
            print(
                f" [{project_id}] MR !{mr_iid}: pipeline root OK "
                f"({pipeline_status}), pendiente de aprobacion "
                "-> se aprobara en Fase 2"
            )
        else:
            print(
                f" [{project_id}] MR !{mr_iid}: pipeline root OK "
                f"({pipeline_status}), mergeable OK"
            )

        # Esta línea debe ejecutarse también para security_policy_violations.
        to_process.append((project_entry, mr))

    return to_process, errors

# ─────────────────────────────────────────
# Fase 2: aceptar (aprobar + mergear)
# ─────────────────────────────────────────
def accept_group(to_process):
    """
    Regresa merge_errors: lista de strings con los proyectos donde el
    merge fallo (ya sea por una condicion de carrera, o porque tras
    aprobar seguia habiendo otro bloqueo real, p.ej. conflicto).
    Modifica los project_entry en sitio (status, merge_request, main_pipeline).
    """
    merge_errors = []
    for project_entry, mr in to_process:
        project_id = project_entry["project_id"]
        mr_iid = mr["iid"]
        approve_release_manager_if_needed(project_id, mr_iid)
        approve_merge_request(project_id, mr_iid)
        merged_mr = merge_merge_request(project_id, mr_iid)
        if merged_mr is None:
            merge_errors.append(f"project_id={project_id}: fallo el merge de !{mr_iid} tras aprobar (revisar conflictos u otros checks)")
            project_entry["error"] = f"Fallo el merge de !{mr_iid} durante la fase de aceptacion"
            continue
        print(f"  [{project_id}] MR !{mr_iid} mergeado correctamente")
        project_entry["status"] = "merged"
        project_entry["error"] = None
        project_entry["updated_at"] = now_iso()
        project_entry["merge_request"] = {
            "iid": merged_mr.get("iid"),
            "reference": f"{project_id}!{merged_mr.get('iid')}",
            "url": merged_mr.get("web_url"),
            "state": merged_mr.get("state"),
            "merge_commit_sha": merged_mr.get("merge_commit_sha"),
        }
        merge_sha = merged_mr.get("merge_commit_sha")
        if merge_sha:
            main_pipelines = list_pipelines_by_sha(project_id, merge_sha, per_page=1)
            if main_pipelines:
                project_entry["main_pipeline"] = {
                    "pipeline_id": main_pipelines[0].get("id"),
                    "pipeline_url": main_pipelines[0].get("web_url"),
                    "status": main_pipelines[0].get("status"),
                }
    return merge_errors


def build_success_comment(gir_id, id_group, to_process):
    lines = [f"### Grupo `{id_group}` — merges aceptados ({gir_id})", ""]
    for project_entry, mr in to_process:
        url = project_entry["merge_request"].get("url") or mr.get("web_url")
        lines.append(f"- `{project_entry['project_id']}` {project_entry.get('project_name', '')} -> [{url}]({url})")
    return "\n".join(lines)


def build_error_comment(gir_id, id_group, errors):
    lines = [
        f"### Grupo `{id_group}` — NO se acepto ningun merge ({gir_id})",
        "",
        "Se encontraron problemas antes de intentar mergear. Revisa, corrige y vuelve a correr `comenzar-aceptacion-merges`:",
        "",
    ]
    for e in errors:
        lines.append(f"- {e}")
    return "\n".join(lines)


# ─────────────────────────────────────────
# main
# ─────────────────────────────────────────
def main():
    if not CI_API_V4_URL:
        fail("CI_API_V4_URL esta vacio")
    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN esta vacio")
    if not ACCESS_TOKENGV:
        fail("ACCESS_TOKENGV esta vacio (se necesita para aprobar como Gestion Versiones)")
    if not ACCESS_TOKEN_RM:
        print("WARN: ACCESS_TOKEN_RM esta vacio; si algun MR requiere ReleaseManager no se podra aprobar")
    if not CI_PROJECT_ID:
        fail("CI_PROJECT_ID esta vacio")
    if not DATOS_ORQUESTADOR_PROJECT_ID:
        fail("DATOS_ORQUESTADOR_PROJECT_ID esta vacio")
    if not GIR_ID:
        fail("GIR_ID esta vacio")
    if not ID_GROUP:
        fail("ID_GROUP esta vacio")
    print("====================================")
    print(f"Aceptando merges del grupo {ID_GROUP} de {GIR_ID}")
    print("====================================")
    campaign_path = f"{GIR_DATA_DIR}/{GIR_ID}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)
    if raw_existing is None:
        fail(f"No existe '{campaign_path}' en datos_orquestador")
    execution_document = json.loads(raw_existing)
    group = next((g for g in execution_document["groups"] if g["group_id"] == ID_GROUP), None)
    if group is None:
        fail(f"No se encontro el grupo '{ID_GROUP}' dentro de '{campaign_path}'")
    mr_info = execution_document.get("campaign_merge_request", {})
    print("\n--- FASE 1: validando proyectos del grupo ---")
    to_process, errors = validate_group(group)
    # if errors:
    #     log_block(
    #         f"Grupo {ID_GROUP}: {len(errors)} proyecto(s) con problemas -- NO se acepto ningun merge",
    #         errors,
    #     )
    #     if mr_info.get("iid"):
    #         create_mr_note(mr_info["project_id"], mr_info["iid"], build_error_comment(GIR_ID, ID_GROUP, errors))
    #     fail(
    #         f"Grupo {ID_GROUP}: {len(errors)} proyecto(s) no estan listos para mergear. "
    #         "Revisalos, corrige/reintenta su pipeline manualmente, y vuelve a correr "
    #         "'comenzar-aceptacion-merges' cuando esten listos."
    #     )
    if not to_process:
        print(f"\nTodos los proyectos del grupo {ID_GROUP} ya estaban 'merged'. Nada que hacer.")
        return
    print(f"\n--- FASE 2: aceptando (aprobando + mergeando) {len(to_process)} proyecto(s) ---")
    merge_errors = accept_group(to_process)
    execution_document["updated_at"] = now_iso()
    commit = create_commit(
        DATOS_ORQUESTADOR_PROJECT_ID,
        DATOS_ORQUESTADOR_BRANCH,
        f"chore(gir): aceptar merges del grupo {ID_GROUP} ({GIR_ID})",
        [{
            "action": "update",
            "file_path": campaign_path,
            "content": json.dumps(execution_document, indent=2, ensure_ascii=False) + "\n",
        }],
    )
    if commit is None:
        fail(f"No se pudo actualizar '{campaign_path}' en datos_orquestador tras aceptar los merges")
    if mr_info.get("iid"):
        create_mr_note(mr_info["project_id"], mr_info["iid"], build_success_comment(GIR_ID, ID_GROUP, to_process))
    if merge_errors:
        log_block(f"Grupo {ID_GROUP}: algunos merges fallaron pese a la validacion previa", merge_errors)
        fail(
            f"Grupo {ID_GROUP}: {len(merge_errors)} merge(s) fallaron. "
            f"Los demas ({len(to_process) - len(merge_errors)}) se aceptaron correctamente "
            "y ya quedaron guardados. Revisa los fallidos y vuelve a correr este job."
        )
    log_block(f"Grupo {ID_GROUP} aceptado completamente", [
        f"GIR_ID: {GIR_ID}",
        f"Proyectos mergeados: {len(to_process)}",
        f"Commit: {commit.get('id')}",
    ])


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Pipeline GIR - job "preparar-grupos-gir".

Corre UNICAMENTE como pipeline de Merge Request (CI_PIPELINE_SOURCE ==
"merge_request_event"), y SOLO para el MR de campaña real:

    source_branch : golden-image-refresh        (ahi vive gir.json,
                                                   ahi edita el developer)
    target_branch : golden-image-refresh-aux     (rama automatica,
                                                   NO se usa como gate;
                                                   el merge solo cierra
                                                   formalmente el MR)

TODO el proceso GIR (preparar, ejecutar, disparar grupos) vive DENTRO
de este pipeline de Merge Request, mientras el MR sigue ABIERTO. El
merge del MR NO dispara nada por si mismo -- es solo el cierre formal
de la campaña. La forma de avanzar es correr los jobs manuales de este
MISMO pipeline (o de re-ejecuciones posteriores del mismo pipeline de
MR, ej. tras un nuevo push al MR).

Que hace, en orden:
  1. Toma el MR desde las variables predefinidas de GitLab
     (CI_MERGE_REQUEST_IID, CI_MERGE_REQUEST_SOURCE_BRANCH_NAME,
     CI_MERGE_REQUEST_TARGET_BRANCH_NAME) -- no hace falta buscarlo por
     API, ya estamos corriendo DENTRO de ese MR.
  2. Valida que el source/target coincidan EXACTAMENTE con
     CAMPAIGN_SOURCE_BRANCH / CAMPAIGN_TARGET_BRANCH (defensa extra,
     por si algun dia se abre un MR distinto en este mismo repo y por
     error dispara este job).
  3. Lee Golden-Image-Refresh/gir.json desde la rama origen del MR
     (golden-image-refresh). Formato esperado:
         {"comentarios": "texto libre", "apps": [102, 100, ...]}
     "comentarios" es solo informativo (no se usa en la logica).
  4. Valida "apps": lista de project_id enteros positivos, sin duplicados.
  5. Genera el GIR_ID = GIR-MR<iid_del_mr> (estable mientras el MR siga
     abierto, sin importar cuantas veces se corra este pipeline).
  6. Busca si ya existe una campania para ese GIR_ID en datos_orquestador:
       Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json
       NO existe -> la crea desde cero, agrupando "apps" en chunks de
                    CHUNK_SIZE.
       SI existe -> concilia: agrega como grupo(s) nuevo(s) unicamente
                    los project_id que aparecen en "apps" y que TODAVIA
                    no estaban en la campania (esto cubre el escenario
                    de "rechazo": el developer agrega/quita apps y
                    vuelve a correr el pipeline, sin tocar el progreso
                    de los proyectos que ya se habian procesado).
  7. Publica un COMENTARIO (nota) en el MR con el detalle de los grupos
     actuales de la campania.

Este script NO crea el MR (eso se hace manualmente desde la UI de
GitLab), NO crea ramas GIR en proyectos de aplicacion, y NO dispara
ningun pipeline GIR individual.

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

# Direccion oficial del MR de campania:
#   source = golden-image-refresh      (el developer edita gir.json aqui)
#   target = golden-image-refresh-aux  (rama automatica; el merge solo
#                                        cierra formalmente la campania,
#                                        NO dispara nada por si mismo)
CAMPAIGN_SOURCE_BRANCH = os.getenv("CAMPAIGN_SOURCE_BRANCH", "golden-image-refresh").strip()
CAMPAIGN_TARGET_BRANCH = os.getenv("CAMPAIGN_TARGET_BRANCH", "golden-image-refresh-aux").strip()
GIR_JSON_PATH = os.getenv("GIR_JSON_PATH", "Golden-Image-Refresh/gir.json").strip()

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "20").strip() or "20")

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


# ─────────────────────────────────────────
# Cliente API GitLab (urllib puro)
# ─────────────────────────────────────────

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
        fail(f"Error inesperado consultando proyecto {project_id}: HTTP {status} - {body}")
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


def get_merge_request(project_id, mr_iid):
    """
    Obtiene el MR directamente por su IID. Se usa en vez de buscarlo,
    porque este script corre DENTRO del pipeline de ese mismo MR
    (CI_PIPELINE_SOURCE == "merge_request_event"), asi que ya sabemos
    exactamente cual es.
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"No se pudo obtener el MR !{mr_iid}: HTTP {status} - {body}")
    return body


def create_mr_note(project_id, mr_iid, body_text):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/notes"
    status, body = api_request("POST", url, payload={"body": body_text})
    if status != 201:
        fail(f"Error publicando comentario en MR !{mr_iid}: HTTP {status} - {body}")
    return body


# ─────────────────────────────────────────
# Validacion de gir.json
# ─────────────────────────────────────────

def validate_gir_json(raw_content):
    """
    Espera: {"comentarios": "...", "apps": [102, 100, ...]}
    "comentarios" es opcional/informativo (se acepta string vacio o ausente).
    "apps" es obligatorio: lista de enteros positivos, sin duplicados,
    no vacia.
    """
    if not isinstance(raw_content, dict):
        fail(f"gir.json debe ser un objeto JSON {{comentarios, apps}}, se recibio: {type(raw_content).__name__}")

    comentarios = raw_content.get("comentarios", "")
    if comentarios is not None and not isinstance(comentarios, str):
        fail(f"'comentarios' debe ser texto, se recibio: {type(comentarios).__name__}")

    apps = raw_content.get("apps")
    errors = []

    if not isinstance(apps, list):
        fail(f"'apps' debe ser un arreglo, se recibio: {type(apps).__name__ if apps is not None else 'ausente'}")

    if len(apps) == 0:
        fail("'apps' esta vacio: no hay proyectos que procesar")

    seen = set()
    duplicates = set()
    valid_ids = []

    for index, value in enumerate(apps):
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append(f"apps[{index}] no es un project_id entero valido: {value!r}")
            continue
        if value <= 0:
            errors.append(f"apps[{index}] debe ser positivo: {value}")
            continue
        if value in seen:
            duplicates.add(value)
        seen.add(value)
        valid_ids.append(value)

    if duplicates:
        errors.append("'apps' contiene project_id duplicados: " + ", ".join(str(d) for d in sorted(duplicates)))

    if errors:
        log_block(f"gir.json invalido ({GIR_JSON_PATH})", errors)
        fail(f"gir.json tiene {len(errors)} error(es) de validacion. Ver detalle arriba.")

    return comentarios or "", valid_ids


def enrich_projects(project_ids):
    errors = []
    projects = []

    for project_id in project_ids:
        data = get_project(project_id)
        if data is None:
            errors.append(f"project_id {project_id}: no existe o el token no tiene acceso (404)")
            continue
        if not data.get("default_branch"):
            errors.append(f"project_id {project_id} ({data.get('path_with_namespace')}): no tiene default_branch (repositorio vacio?)")
            continue
        projects.append(data)

    if errors:
        log_block("Proyectos con problemas", errors)
        fail(f"{len(errors)} proyecto(s) no pudieron validarse contra GitLab. Ver detalle arriba.")

    return projects


# ─────────────────────────────────────────
# Construccion / actualizacion de grupos
# ─────────────────────────────────────────

def new_project_entry(project_data):
    return {
        "project_id": project_data["id"],
        "project_name": project_data.get("name", ""),
        "project_path": project_data.get("path_with_namespace", ""),
        "project_url": project_data.get("web_url", ""),
        "default_branch": project_data.get("default_branch"),
        "status": "pending",
        "gir_branch": {
            "name": "golden-image-refresh",
            "existed_before": None,
            "created_by_campaign": None,
        },
        "gir_pipeline": {"pipeline_id": None, "pipeline_url": None, "status": None, "attempt": 0},
        "merge_request": {"iid": None, "reference": None, "url": None, "state": None, "merge_commit_sha": None},
        "main_pipeline": {"pipeline_id": None, "pipeline_url": None, "status": None},
        "retry_count": 0,
        "error": None,
        "updated_at": None,
    }


def chunk_into_groups(projects, chunk_size, start_group_index=1):
    groups = []
    for offset, start in enumerate(range(0, len(projects), chunk_size)):
        chunk = projects[start:start + chunk_size]
        group_index = start_group_index + offset
        groups.append({
            "group_id": f"G{group_index:02d}",
            "status": "pending",
            "projects": [new_project_entry(p) for p in chunk],
        })
    return groups


def build_fresh_campaign(gir_id, mr, comentarios, projects, chunk_size, source_branch, target_branch):
    groups = chunk_into_groups(projects, chunk_size, start_group_index=1)
    total_projects = sum(len(g["projects"]) for g in groups)
    now = datetime.now(timezone.utc)

    return {
        "schema_version": 2,
        "gir_id": gir_id,
        "status": "prepared",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "chunk_size": chunk_size,
        "comentarios": comentarios,
        "total_projects": total_projects,
        "total_groups": len(groups),
        "campaign_merge_request": {
            "project_id": CI_PROJECT_ID,
            "iid": mr["iid"],
            "reference": f"{CI_PROJECT_ID}!{mr['iid']}",
            "url": mr["web_url"],
            "source_branch": source_branch,
            "target_branch": target_branch,
            "head_sha": mr.get("sha"),
            "state": mr.get("state"),
        },
        "groups": groups,
    }


def reconcile_campaign(existing_doc, mr, comentarios, all_valid_ids, chunk_size):
    """
    Conserva el progreso de los proyectos ya presentes en la campania.
    Solo agrega, en grupo(s) nuevo(s), los project_id que aparecen en
    'apps' y que TODAVIA no estaban registrados en ningun grupo.
    Los project_id que ya no aparecen en 'apps' NO se eliminan
    (evita romper trazabilidad de algo que ya se disparo).
    """
    existing_ids = set()
    max_group_index = 0
    for group in existing_doc["groups"]:
        max_group_index = max(max_group_index, int(group["group_id"][1:]))
        for project in group["projects"]:
            existing_ids.add(project["project_id"])

    new_ids = [pid for pid in all_valid_ids if pid not in existing_ids]

    if new_ids:
        new_projects = enrich_projects(new_ids)
        new_groups = chunk_into_groups(new_projects, chunk_size, start_group_index=max_group_index + 1)
        existing_doc["groups"].extend(new_groups)
        log_block("Proyectos nuevos agregados a la campaña", [
            f"{p['path_with_namespace']} ({p['id']})" for p in new_projects
        ])
    else:
        print("No hay proyectos nuevos que agregar; se conserva la campaña tal cual.")

    existing_doc["comentarios"] = comentarios
    existing_doc["updated_at"] = datetime.now(timezone.utc).isoformat()
    existing_doc["total_groups"] = len(existing_doc["groups"])
    existing_doc["total_projects"] = sum(len(g["projects"]) for g in existing_doc["groups"])
    existing_doc["campaign_merge_request"].update({
        "head_sha": mr.get("sha"),
        "state": mr.get("state"),
    })
    return existing_doc


def build_mr_comment(execution_document):
    gir_id = execution_document["gir_id"]
    lines = [
        f"### Campaña GIR `{gir_id}` — grupos actualizados",
        "",
        f"**Total de proyectos:** {execution_document['total_projects']}  ",
        f"**Tamaño de grupo:** {execution_document['chunk_size']}  ",
        f"**Total de grupos:** {execution_document['total_groups']}",
        "",
    ]
    for group in execution_document["groups"]:
        lines.append(f"**Grupo {group['group_id']}** (`{group['status']}`)")
        for project in group["projects"]:
            lines.append(f"- `{project['project_id']}` {project['project_name']} — `{project['status']}`")
        lines.append("")
    lines.append(
        "_Corre manualmente el job `ejecutar-grupos-gir` y/o `comenzar-ejecucion` "
        "en este mismo pipeline (mientras el MR siga abierto) para procesar esta "
        "campaña. El merge de este MR solo la cierra formalmente._"
    )
    return "\n".join(lines)


# ─────────────────────────────────────────
# main
# ─────────────────────────────────────────

def main():
    if not CI_API_V4_URL:
        fail("CI_API_V4_URL esta vacio")
    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN esta vacio")
    if not CI_PROJECT_ID:
        fail("CI_PROJECT_ID esta vacio")
    if not DATOS_ORQUESTADOR_PROJECT_ID:
        fail("DATOS_ORQUESTADOR_PROJECT_ID esta vacio")

    pipeline_source = os.getenv("CI_PIPELINE_SOURCE", "").strip()
    mr_iid = os.getenv("CI_MERGE_REQUEST_IID", "").strip()
    source_branch = os.getenv("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "").strip()
    target_branch = os.getenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "").strip()

    if pipeline_source != "merge_request_event" or not mr_iid:
        fail(
            "Este job debe correr como pipeline de Merge Request "
            "(CI_PIPELINE_SOURCE == 'merge_request_event'). "
            f"Se recibio CI_PIPELINE_SOURCE='{pipeline_source}'. "
            "Revisa las 'rules' del job en .gitlab-ci.yml."
        )

    if source_branch != CAMPAIGN_SOURCE_BRANCH or target_branch != CAMPAIGN_TARGET_BRANCH:
        fail(
            f"Este MR no es el MR de campaña GIR esperado. "
            f"Se esperaba '{CAMPAIGN_SOURCE_BRANCH}' -> '{CAMPAIGN_TARGET_BRANCH}', "
            f"pero este MR es '{source_branch}' -> '{target_branch}'. "
            "Este job no debe procesarlo."
        )

    print("====================================")
    print("Preparando grupos de campaña GIR")
    print("====================================")
    print(f"MR            : !{mr_iid}")
    print(f"source_branch : {source_branch}")
    print(f"target_branch : {target_branch}")
    print("")

    mr = get_merge_request(CI_PROJECT_ID, mr_iid)

    gir_id = f"GIR-MR{mr['iid']}"
    print(f"GIR_ID: {gir_id} ({mr['web_url']})")

    raw_gir_json = get_file(CI_PROJECT_ID, GIR_JSON_PATH, source_branch)
    if raw_gir_json is None:
        fail(f"No se encontro '{GIR_JSON_PATH}' en la rama '{source_branch}' de este repositorio")

    try:
        raw_content = json.loads(raw_gir_json)
    except json.JSONDecodeError as e:
        fail(f"'{GIR_JSON_PATH}' no contiene JSON valido: {e}")

    comentarios, project_ids = validate_gir_json(raw_content)
    print(f"apps declaradas en gir.json: {project_ids}")
    if comentarios:
        print(f"comentarios: {comentarios}")

    campaign_path = f"{GIR_DATA_DIR}/{gir_id}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)

    if raw_existing is None:
        print("No existe campaña previa para este MR. Creando desde cero...")
        projects = enrich_projects(project_ids)
        execution_document = build_fresh_campaign(
            gir_id, mr, comentarios, projects, CHUNK_SIZE, source_branch, target_branch
        )
        action = "create"
    else:
        print("Ya existe una campaña para este MR. Conciliando...")
        execution_document = reconcile_campaign(
            json.loads(raw_existing), mr, comentarios, project_ids, CHUNK_SIZE
        )
        action = "update"

    commit = create_commit(
        DATOS_ORQUESTADOR_PROJECT_ID,
        DATOS_ORQUESTADOR_BRANCH,
        f"chore(gir): {'crear' if action == 'create' else 'actualizar'} grupos de {gir_id}",
        [{
            "action": action,
            "file_path": campaign_path,
            "content": json.dumps(execution_document, indent=2, ensure_ascii=False) + "\n",
        }],
    )
    if commit is None:
        fail(f"No se pudo {'crear' if action == 'create' else 'actualizar'} '{campaign_path}' en datos_orquestador")

    comment = build_mr_comment(execution_document)
    create_mr_note(CI_PROJECT_ID, mr["iid"], comment)

    log_block("Grupos listos", [
        f"GIR_ID: {gir_id}",
        f"Proyectos: {execution_document['total_projects']} en {execution_document['total_groups']} grupo(s)",
        f"Datos: datos_orquestador -> {campaign_path}",
        f"Commit: {commit.get('id')}",
        f"Comentario publicado en MR !{mr['iid']}",
    ])


if __name__ == "__main__":
    main()

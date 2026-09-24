#!/usr/bin/env python3
"""
Etapa PREPARE del pipeline masivo Golden Image Refresh (GIR).

Que hace, en orden:
  1. Lee Golden-Image-Refresh/gir.json desde datos_orquestador (API GitLab).
  2. Valida que sea una lista de project_id enteros validos (sin red).
  3. Consulta cada project_id contra la API de GitLab (nombre, path, url,
     default_branch) para descartar IDs inexistentes o sin acceso.
  4. Genera el GIR_ID de la campania: GIR-YYYYMMDD-HHMMSS-P<pipeline_id>
  5. Agrupa los proyectos en chunks (ejecuciones-pendientes.json).
  6. Persiste en un solo commit, dentro de datos_orquestador:
       Golden-Image-Refresh/<GIR_ID>/gir.json
       Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json
  7. Escribe/actualiza .gir/campaign-pointer.json en la rama
     golden-image-refresh-aux de este mismo repo. Ese push dispara
     automaticamente el pipeline GIR auxiliar (etapa 2, modo PREPARE_MR).

No usa librerias externas (solo stdlib), para no depender de pip install
ni de un indice interno de paquetes.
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


# ─────────────────────────────────────────
# Variables de entorno
# ─────────────────────────────────────────

CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()
CI_PIPELINE_ID = os.getenv("CI_PIPELINE_ID", "").strip()
CI_PIPELINE_URL = os.getenv("CI_PIPELINE_URL", "").strip()

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_JSON_PATH = os.getenv("GIR_JSON_PATH", "Golden-Image-Refresh/gir.json").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

AUX_BRANCH = os.getenv("AUX_BRANCH", "golden-image-refresh-aux").strip()
AUX_POINTER_PATH = os.getenv("AUX_POINTER_PATH", ".gir/campaign-pointer.json").strip()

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
# Cliente API GitLab (urllib puro, sin requests)
# ─────────────────────────────────────────

def api_request(method, url, payload=None, expect_json=True, max_retries=3):
    """
    Ejecuta una llamada HTTP contra la API de GitLab con reintentos simples
    ante errores transitorios (429/502/503/504). Regresa (status_code, body).
    `body` es un dict si expect_json=True y la respuesta fue 2xx, en caso
    contrario es el texto crudo de la respuesta (o del error).
    """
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
    """Obtiene metadata de un proyecto. Regresa None si no existe (404)."""
    encoded = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded}"
    status, body = api_request("GET", url)
    if status == 404:
        return None
    if status != 200:
        fail(f"Error inesperado consultando proyecto {project_id}: HTTP {status} - {body}")
    return body


def get_file(project_id, file_path, ref):
    """Obtiene el contenido RAW de un archivo. Regresa None si no existe (404)."""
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
    """
    Crea un commit con una o varias acciones de archivo via la Commits API.
    Regresa el dict del commit creado, o None si GitLab lo rechazo porque
    algun archivo con action=create ya existe (colision).
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/commits"
    payload = {"branch": branch, "commit_message": commit_message, "actions": actions}
    status, body = api_request("POST", url, payload=payload)
    if status == 201:
        return body
    if status == 400:
        return None
    fail(f"Error creando commit en proyecto {project_id}@{branch}: HTTP {status} - {body}")


# ─────────────────────────────────────────
# Validacion de gir.json (sin red)
# ─────────────────────────────────────────

def validate_project_ids(raw_content):
    """
    Valida Golden-Image-Refresh/gir.json:
      - debe ser una lista no vacia
      - cada elemento debe ser un entero positivo (project_id)
      - no se permiten duplicados
    Regresa la lista de project_ids. Si hay errores, los imprime TODOS
    juntos y termina el job (fail).
    """
    errors = []

    if not isinstance(raw_content, list):
        fail(f"gir.json debe ser un arreglo JSON, se recibio: {type(raw_content).__name__}")

    if len(raw_content) == 0:
        fail("gir.json esta vacio: no hay proyectos que procesar")

    seen = set()
    duplicates = set()
    valid_ids = []

    for index, value in enumerate(raw_content):
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append(f"Elemento en posicion {index} no es un project_id entero valido: {value!r}")
            continue
        if value <= 0:
            errors.append(f"Elemento en posicion {index} debe ser positivo: {value}")
            continue
        if value in seen:
            duplicates.add(value)
        seen.add(value)
        valid_ids.append(value)

    if duplicates:
        errors.append("gir.json contiene project_id duplicados: " + ", ".join(str(d) for d in sorted(duplicates)))

    if errors:
        log_block(f"gir.json invalido ({GIR_JSON_PATH})", errors)
        fail(f"gir.json tiene {len(errors)} error(es) de validacion. Ver detalle arriba.")

    return valid_ids


def enrich_projects(project_ids):
    """
    Consulta cada project_id contra la API de GitLab. Si alguno no existe,
    no hay acceso, o no tiene default_branch, se acumula el error y al
    final se falla el job reportando TODOS los proyectos con problema.
    """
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
# GIR_ID, agrupamiento y documento de ejecucion
# ─────────────────────────────────────────

def generate_gir_id(root_pipeline_id, now=None):
    """Formato: GIR-YYYYMMDD-HHMMSS-P<root_pipeline_id>"""
    now = now or datetime.now(timezone.utc)
    return f"GIR-{now.strftime('%Y%m%d-%H%M%S')}-P{root_pipeline_id}"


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


def build_groups(projects, chunk_size):
    if chunk_size <= 0:
        fail(f"CHUNK_SIZE debe ser mayor a 0, se recibio: {chunk_size}")

    groups = []
    for group_index, start in enumerate(range(0, len(projects), chunk_size), start=1):
        chunk = projects[start:start + chunk_size]
        groups.append({
            "group_id": f"G{group_index:02d}",
            "status": "pending",
            "projects": [new_project_entry(p) for p in chunk],
        })
    return groups


def build_execution_document(gir_id, root_pipeline_id, root_pipeline_url, chunk_size, groups, created_at=None):
    created_at = created_at or datetime.now(timezone.utc)
    total_projects = sum(len(g["projects"]) for g in groups)

    return {
        "schema_version": 1,
        "gir_id": gir_id,
        "status": "prepared",
        "created_at": created_at.isoformat(),
        "chunk_size": chunk_size,
        "total_projects": total_projects,
        "total_groups": len(groups),
        "root_pipeline": {"pipeline_id": root_pipeline_id, "pipeline_url": root_pipeline_url},
        "campaign_merge_request": {
            "project_id": None,
            "iid": None,
            "reference": None,
            "url": None,
            "source_branch": AUX_BRANCH,
            "target_branch": "golden-image-refresh",
            "head_sha": None,
            "merge_commit_sha": None,
            "state": None,
        },
        "groups": groups,
    }


# ─────────────────────────────────────────
# Persistencia en datos_orquestador + disparo del pipeline auxiliar
# ─────────────────────────────────────────

def persist_campaign(gir_id, project_ids, execution_document):
    """
    Crea, en un solo commit, los dos archivos de la campania dentro de
    datos_orquestador. Si la carpeta ya existe (colision de GIR_ID),
    falla explicitamente en vez de sobrescribir.
    """
    folder = f"{GIR_DATA_DIR}/{gir_id}"
    actions = [
        {
            "action": "create",
            "file_path": f"{folder}/gir.json",
            "content": json.dumps(project_ids, indent=2, ensure_ascii=False) + "\n",
        },
        {
            "action": "create",
            "file_path": f"{folder}/ejecuciones-pendientes.json",
            "content": json.dumps(execution_document, indent=2, ensure_ascii=False) + "\n",
        },
    ]

    commit = create_commit(
        DATOS_ORQUESTADOR_PROJECT_ID,
        DATOS_ORQUESTADOR_BRANCH,
        f"chore(gir): preparar campania {gir_id}",
        actions,
    )
    if commit is None:
        fail(f"No se pudo crear la campania '{gir_id}' en datos_orquestador (la carpeta '{folder}' ya existe?)")
    return commit


def trigger_aux_pipeline(gir_id, execution_document, datos_orquestador_commit):
    """
    Escribe/actualiza .gir/campaign-pointer.json en la rama golden-image-refresh-aux
    de ESTE repositorio. Ese push dispara automaticamente el pipeline auxiliar.
    """
    pointer = {
        "gir_id": gir_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "datos_orquestador_project_id": DATOS_ORQUESTADOR_PROJECT_ID,
        "datos_orquestador_branch": DATOS_ORQUESTADOR_BRANCH,
        "data_path": f"{GIR_DATA_DIR}/{gir_id}",
        "datos_orquestador_commit_sha": datos_orquestador_commit.get("id"),
        "root_pipeline": execution_document["root_pipeline"],
        "total_projects": execution_document["total_projects"],
        "total_groups": execution_document["total_groups"],
        "chunk_size": execution_document["chunk_size"],
    }
    content = json.dumps(pointer, indent=2, ensure_ascii=False) + "\n"
    message = f"chore(gir): disparar preparacion de MR para {gir_id}"

    commit = create_commit(CI_PROJECT_ID, AUX_BRANCH, message, [
        {"action": "create", "file_path": AUX_POINTER_PATH, "content": content},
    ])
    if commit is None:
        # El pointer ya existia (de una campania anterior) -> actualizar
        commit = create_commit(CI_PROJECT_ID, AUX_BRANCH, message, [
            {"action": "update", "file_path": AUX_POINTER_PATH, "content": content},
        ])
    if commit is None:
        fail(
            f"La campania '{gir_id}' SI quedo persistida en datos_orquestador, pero no se "
            f"pudo escribir/actualizar '{AUX_POINTER_PATH}' en la rama '{AUX_BRANCH}'. "
            f"Verifica que esa rama exista en este repositorio."
        )
    return commit


# ─────────────────────────────────────────
# main
# ─────────────────────────────────────────

def main():
    if not CI_API_V4_URL:
        fail("CI_API_V4_URL esta vacio")
    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN esta vacio")
    if not DATOS_ORQUESTADOR_PROJECT_ID:
        fail("DATOS_ORQUESTADOR_PROJECT_ID esta vacio")
    if not CI_PROJECT_ID:
        fail("CI_PROJECT_ID esta vacio")
    if not CI_PIPELINE_ID:
        fail("CI_PIPELINE_ID esta vacio")

    print("====================================")
    print("Preparando campania GIR")
    print("====================================")
    print(f"datos_orquestador project_id : {DATOS_ORQUESTADOR_PROJECT_ID}")
    print(f"datos_orquestador branch     : {DATOS_ORQUESTADOR_BRANCH}")
    print(f"gir.json                     : {GIR_JSON_PATH}")
    print(f"chunk_size                   : {CHUNK_SIZE}")
    print("")

    # 1. Leer gir.json
    raw_text = get_file(DATOS_ORQUESTADOR_PROJECT_ID, GIR_JSON_PATH, DATOS_ORQUESTADOR_BRANCH)
    if raw_text is None:
        fail(f"No se encontro '{GIR_JSON_PATH}' en la rama '{DATOS_ORQUESTADOR_BRANCH}' de datos_orquestador (project_id={DATOS_ORQUESTADOR_PROJECT_ID})")

    try:
        raw_content = json.loads(raw_text)
    except json.JSONDecodeError as e:
        fail(f"'{GIR_JSON_PATH}' no contiene JSON valido: {e}")

    # 2. Validar (sin red)
    project_ids = validate_project_ids(raw_content)
    print(f"project_id validos: {project_ids}")

    # 3. Enriquecer via API
    projects = enrich_projects(project_ids)

    # 4. Generar GIR_ID
    gir_id = generate_gir_id(root_pipeline_id=CI_PIPELINE_ID)

    # 5. Agrupar en chunks
    groups = build_groups(projects, chunk_size=CHUNK_SIZE)
    execution_document = build_execution_document(
        gir_id=gir_id,
        root_pipeline_id=CI_PIPELINE_ID,
        root_pipeline_url=CI_PIPELINE_URL,
        chunk_size=CHUNK_SIZE,
        groups=groups,
    )

    # 6. Persistir en datos_orquestador
    datos_commit = persist_campaign(gir_id, project_ids, execution_document)

    # 7. Disparar pipeline auxiliar
    aux_commit = trigger_aux_pipeline(gir_id, execution_document, datos_commit)

    log_block("Campania preparada exitosamente", [
        f"GIR_ID: {gir_id}",
        f"Proyectos: {execution_document['total_projects']} en {execution_document['total_groups']} grupo(s) (chunk_size={CHUNK_SIZE})",
        f"Datos: datos_orquestador (project_id={DATOS_ORQUESTADOR_PROJECT_ID}) -> {GIR_DATA_DIR}/{gir_id}",
        f"Commit datos_orquestador: {datos_commit.get('id')}",
        f"Commit disparador ({AUX_BRANCH}): {aux_commit.get('id')}",
    ])


if __name__ == "__main__":
    main()

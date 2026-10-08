#!/usr/bin/env python3
"""
Pipeline GIR - job "preparar-grupos-gir".
Corre dentro del child pipeline "preparar" que genera gir_detectar_estado.py,
SOLO cuando NO hay un MR de campania abierto (o hay uno abierto pero todavia
sin campania en datos_orquestador).
El pipeline se lanza manualmente (Run pipeline) sobre la rama
CAMPAIGN_SOURCE_BRANCH, capturando la variable GIR_JSON con el contenido:
    {
      "folio": "123456", "chg": "CHG0012345",
      "comentarios": "texto libre",
      "id_proyectos": [102, 100, ...]
    }
El contacto directo de REVERSO ya NO se captura en GIR_JSON: se lee desde
la variable de CI/CD CONTACTO_DIRECTO (tipo Variable, no File), con el
formato:
    {"nombre": "...", "telefono": "..."}
Que hace, en orden:
  1. Busca el MR de campania ABIERTO (golden-image-refresh -> golden-image-refresh-aux)
     por API (ya no corre como pipeline de MR, no existe CI_MERGE_REQUEST_IID).
  2. Si NO existe MR:
       a) valida GIR_JSON y lee CONTACTO_DIRECTO, consulta cada proyecto en GitLab,
       b) asegura la rama origen (la crea desde la rama destino si no existe)
          y commitea ahi Golden-Image-Refresh/gir.json con el JSON capturado,
       c) CREA el MR con el template oficial (titulo + descripcion).
     Si SI existe MR (caso de recuperacion: el MR se creo pero la campania no
     llego a guardarse), usa ese MR y lee gir.json desde su rama origen.
  3. Genera el GIR_ID = GIR-MR<iid_del_mr>.
  4. Crea la campania en datos_orquestador (chunks de CHUNK_SIZE) o la concilia
     si ya existia (agrega solo project_id nuevos).
  5. Publica un COMENTARIO en el MR con el detalle de los grupos.
  6. Lanza por API un pipeline nuevo en la rama de campania (GIR_AUTO_EJECUTAR,
     por defecto true): ese pipeline detecta el MR abierto y muestra solo el
     stage ejecutar-grupos. Si falla el lanzamiento solo avisa (la campania
     ya quedo guardada).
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

CAMPAIGN_SOURCE_BRANCH = os.getenv("CAMPAIGN_SOURCE_BRANCH", "golden-image-refresh").strip()
CAMPAIGN_TARGET_BRANCH = os.getenv("CAMPAIGN_TARGET_BRANCH", "golden-image-refresh-aux").strip()
GIR_JSON_PATH = os.getenv("GIR_JSON_PATH", "Golden-Image-Refresh/gir.json").strip()

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "20").strip() or "20")
GIR_JSON = os.getenv("GIR_JSON", "").strip()
GIR_AUTO_EJECUTAR = os.getenv("GIR_AUTO_EJECUTAR", "true").strip().lower() in ("true", "1", "yes")
CONTACTO_DIRECTO = os.getenv("CONTACTO_DIRECTO", "").strip()

MR_TITLE_TEMPLATE_PREFIX = "QSAI - Programa de gestión de vulnerabilidades"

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


def _text(value):
    """Convierte str/int a texto limpio; cualquier otro tipo -> None."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return str(value).strip()


def get_contacto_directo():
    if not CONTACTO_DIRECTO:
        fail("CONTACTO_DIRECTO esta vacio")

    try:
        contacto = json.loads(CONTACTO_DIRECTO)
    except json.JSONDecodeError as e:
        fail(f"CONTACTO_DIRECTO no contiene JSON valido: {e}")

    nombre = _text(contacto.get("nombre"))
    telefono = _text(contacto.get("telefono"))

    if not nombre:
        fail("CONTACTO_DIRECTO.nombre es obligatorio")

    if not telefono:
        fail("CONTACTO_DIRECTO.telefono es obligatorio")

    return {"nombre": nombre, "telefono": telefono}


def validate_gir_json(raw_content, origin="gir.json"):
    """
    Esquema:
      {"folio": "123456", "chg": "CHG0012345", "comentarios": "...",
       "id_proyectos": [102, 100]}
    Devuelve un dict normalizado:
      folio, chg, comentarios, id_proyectos
    """
    if not isinstance(raw_content, dict):
        fail(f"{origin} debe ser un objeto JSON, se recibio: {type(raw_content).__name__}")

    errors = []

    folio = _text(raw_content.get("folio"))
    if folio and folio.upper().startswith("F-"):
        folio = folio[2:].strip()
    if not folio:
        errors.append("'folio' es obligatorio (ej: \"123456\")")

    chg = _text(raw_content.get("chg"))
    if not chg:
        errors.append("'chg' es obligatorio (ej: \"CHG0012345\")")

    comentarios = raw_content.get("comentarios", "")
    if comentarios is None:
        comentarios = ""
    if not isinstance(comentarios, str):
        errors.append(f"'comentarios' debe ser texto, se recibio: {type(comentarios).__name__}")
        comentarios = ""
    comentarios = comentarios.strip()
    if not comentarios:
        errors.append("'comentarios' es obligatorio (se usa en 'Impacto en Canales' del MR)")

    ids = raw_content.get("id_proyectos")
    valid_ids = []
    if not isinstance(ids, list):
        errors.append(f"'id_proyectos' debe ser un arreglo, se recibio: {type(ids).__name__ if ids is not None else 'ausente'}")
    elif len(ids) == 0:
        errors.append("'id_proyectos' esta vacio: no hay proyectos que procesar")
    else:
        seen = set()
        duplicates = set()
        for index, value in enumerate(ids):
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"id_proyectos[{index}] no es un project_id entero valido: {value!r}")
                continue
            if value <= 0:
                errors.append(f"id_proyectos[{index}] debe ser positivo: {value}")
                continue
            if value in seen:
                duplicates.add(value)
            seen.add(value)
            valid_ids.append(value)
        if duplicates:
            errors.append("'id_proyectos' contiene project_id duplicados: " + ", ".join(str(d) for d in sorted(duplicates)))

    if errors:
        log_block(f"{origin} invalido", errors)
        fail(f"{origin} tiene {len(errors)} error(es) de validacion. Ver detalle arriba.")

    return {
        "folio": folio,
        "chg": chg,
        "comentarios": comentarios,
        "id_proyectos": valid_ids,
    }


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
            "merge_commit_sha": mr.get("merge_commit_sha"),
            "state": mr.get("state"),
        },
        "groups": groups,
    }


def reconcile_campaign(existing_doc, mr, comentarios, all_valid_ids, chunk_size):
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
        "merge_commit_sha": mr.get("merge_commit_sha"),
        "state": mr.get("state"),
    })
    return existing_doc


# ─────────────────────────────────────────
# MR de campania: busqueda, rama origen y creacion con template
# ─────────────────────────────────────────
def find_open_campaign_mr(project_id, source_branch, target_branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({
        "state": "opened", "source_branch": source_branch, "target_branch": target_branch,
        "per_page": 1, "order_by": "created_at", "sort": "desc",
    })
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests?{params}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"Error buscando MR abierto ({source_branch} -> {target_branch}): HTTP {status} - {body}")
    if isinstance(body, list) and body:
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
    params = urllib.parse.urlencode({"branch": branch, "ref": ref})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches?{params}"
    status, body = api_request("POST", url)
    if status == 201:
        return body
    fail(f"Error creando rama '{branch}' (desde '{ref}') en proyecto {project_id}: HTTP {status} - {body}")


def build_mr_title(gir_data, year):
    return (
        f"F-{gir_data['folio']} - {MR_TITLE_TEMPLATE_PREFIX} {year} - {year + 1} | "
        f"Remediación de imágenes de contenedor | GIR-Masivo {gir_data['chg']}"
    )


def build_mr_description(gir_data, projects, year, contacto):
    lines = [
        f"F-{gir_data['folio']} - {MR_TITLE_TEMPLATE_PREFIX} {year} - {year + 1}",
        "",
        "Remediación de Vulnerabilidades en imágenes de Contenedor",
        "",
        "**Impacto en Canales**",
        "",
        gir_data["comentarios"],
        "",
    ]
    for p in projects:
        lines.append(f"- `{p['id']}` · {p.get('name', '')} ({p.get('path_with_namespace', '')})")
    lines += [
        "",
        "**Datos de contacto directo en caso de REVERSO**",
        "",
        f"{contacto['nombre']} · {contacto['telefono']}",
    ]
    return "\n".join(lines)


def ensure_source_branch_with_json(gir_data, contacto):
    """
    Deja en la rama origen (CAMPAIGN_SOURCE_BRANCH) el gir.json capturado.
    - Si la rama no existe, la crea desde CAMPAIGN_TARGET_BRANCH.
    - Si el archivo ya tiene exactamente ese contenido, no commitea.
    NOTA: 'contacto' ya NO se guarda dentro de gir.json (viene de la
    variable CONTACTO_DIRECTO), se recibe aqui solo por si en el futuro
    se decide persistirlo junto con el resto de la campaña.
    """
    if get_branch(CI_PROJECT_ID, CAMPAIGN_SOURCE_BRANCH) is None:
        print(f"La rama '{CAMPAIGN_SOURCE_BRANCH}' no existe -> se crea desde '{CAMPAIGN_TARGET_BRANCH}'")
        create_branch(CI_PROJECT_ID, CAMPAIGN_SOURCE_BRANCH, CAMPAIGN_TARGET_BRANCH)

    content = json.dumps({
        "folio": gir_data["folio"],
        "chg": gir_data["chg"],
        "comentarios": gir_data["comentarios"],
        "id_proyectos": gir_data["id_proyectos"],
    }, indent=2, ensure_ascii=False) + "\n"

    current = get_file(CI_PROJECT_ID, GIR_JSON_PATH, CAMPAIGN_SOURCE_BRANCH)
    if current is not None and current.strip() == content.strip():
        print(f"'{GIR_JSON_PATH}' ya tiene este contenido en '{CAMPAIGN_SOURCE_BRANCH}', no se commitea")
        return
    commit = create_commit(
        CI_PROJECT_ID,
        CAMPAIGN_SOURCE_BRANCH,
        f"chore(gir): gir.json folio F-{gir_data['folio']} {gir_data['chg']}",
        [{"action": "create" if current is None else "update", "file_path": GIR_JSON_PATH, "content": content}],
    )
    if commit is None:
        fail(f"No se pudo commitear '{GIR_JSON_PATH}' en la rama '{CAMPAIGN_SOURCE_BRANCH}'")
    print(f"gir.json commiteado en '{CAMPAIGN_SOURCE_BRANCH}': {commit.get('id')}")


def create_campaign_mr(gir_data, projects, contacto):
    year = datetime.now(timezone.utc).year
    encoded_project = urllib.parse.quote(str(CI_PROJECT_ID), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests"
    payload = {
        "source_branch": CAMPAIGN_SOURCE_BRANCH,
        "target_branch": CAMPAIGN_TARGET_BRANCH,
        "title": build_mr_title(gir_data, year),
        "description": build_mr_description(
            gir_data,
            projects,
            year,
            contacto,
        ),
        "remove_source_branch": False,
        "squash": False,
    }
    status, body = api_request("POST", url, payload=payload)
    if status == 201:
        return body
    fail(
        f"No se pudo crear el MR {CAMPAIGN_SOURCE_BRANCH} -> {CAMPAIGN_TARGET_BRANCH}: HTTP {status} - {body}. "
        "Si dice que no hay cambios, el gir.json capturado es identico al que ya esta en la rama destino."
    )


def trigger_execution_pipeline(project_id, ref):
    """
    Lanza (por API) un pipeline NUEVO en la rama de campania, SIN GIR_JSON.
    Ese pipeline entra por CI_PIPELINE_SOURCE == "api"; el detector ve el MR
    abierto con su campania ya guardada y muestra solo el stage ejecutar-grupos.
    No genera ciclo: en ese pipeline la campania ya existe, nunca vuelve a "preparar".
    """
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipeline"
    status, body = api_request("POST", url, payload={"ref": ref})
    if status == 201:
        return body
    print(f"WARN: no se pudo lanzar el pipeline de ejecucion en '{ref}': HTTP {status} - {body}")
    return None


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
    if GIR_AUTO_EJECUTAR:
        lines.append(
            "_Se lanzó automáticamente un nuevo pipeline en la rama de campaña: ahí aparece el stage "
            "`ejecutar-grupos` (corre manualmente `comenzar-ejecucion` para disparar los pipelines GIR de cada "
            "proyecto). El MERGE de este MR disparará el **pipeline GIR AUXILIAR** (job "
            "`comenzar-aceptacion-merges`), donde se aceptarán los MRs individuales._"
        )
    else:
        lines.append(
            "_Vuelve a correr el pipeline en la rama de campaña (sin capturar JSON): al detectar este MR "
            "abierto mostrará solo el stage `ejecutar-grupos`. El MERGE de este MR disparará el "
            "**pipeline GIR AUXILIAR** (job `comenzar-aceptacion-merges`)._"
        )
    return "\n".join(lines)


def main():
    if not CI_API_V4_URL:
        fail("CI_API_V4_URL esta vacio")
    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN esta vacio")
    if not CI_PROJECT_ID:
        fail("CI_PROJECT_ID esta vacio")
    if not DATOS_ORQUESTADOR_PROJECT_ID:
        fail("DATOS_ORQUESTADOR_PROJECT_ID esta vacio")

    source_branch = CAMPAIGN_SOURCE_BRANCH
    target_branch = CAMPAIGN_TARGET_BRANCH

    print("====================================")
    print("Preparando campaña GIR")
    print("====================================")
    print(f"source_branch : {source_branch}")
    print(f"target_branch : {target_branch}")
    print("")

    projects = None  # proyectos ya consultados en la API (si aplica)
    open_mr = find_open_campaign_mr(CI_PROJECT_ID, source_branch, target_branch)

    if open_mr is None:
        # --- Caso normal: no hay MR -> se crea con el template a partir de GIR_JSON ---
        if not GIR_JSON:
            fail("No hay MR de campaña abierto y la variable GIR_JSON esta vacia. "
                 "Corre el pipeline capturando el JSON en GIR_JSON.")
        try:
            raw_content = json.loads(GIR_JSON)
        except json.JSONDecodeError as e:
            fail(f"GIR_JSON no contiene JSON valido: {e}")
        gir_data = validate_gir_json(raw_content, "GIR_JSON")
        contacto = get_contacto_directo()
        project_ids = gir_data["id_proyectos"]
        print(f"id_proyectos declarados: {project_ids}")
        print(f"folio: F-{gir_data['folio']} | chg: {gir_data['chg']}")

        projects = enrich_projects(project_ids)
        ensure_source_branch_with_json(gir_data, contacto)
        mr = create_campaign_mr(gir_data, projects, contacto)
        print(f"MR de campaña creado: !{mr['iid']} ({mr['web_url']})")
    else:
        # --- Recuperacion: el MR ya existe pero la campaña no se guardo ---
        mr = get_merge_request(CI_PROJECT_ID, open_mr["iid"])
        print(f"Ya existe el MR de campaña !{mr['iid']} ({mr['web_url']}); se reutiliza")
        raw_gir_json = get_file(CI_PROJECT_ID, GIR_JSON_PATH, source_branch)
        if raw_gir_json is None:
            fail(f"No se encontro '{GIR_JSON_PATH}' en la rama '{source_branch}' de este repositorio")
        try:
            raw_content = json.loads(raw_gir_json)
        except json.JSONDecodeError as e:
            fail(f"'{GIR_JSON_PATH}' no contiene JSON valido: {e}")
        gir_data = validate_gir_json(raw_content, GIR_JSON_PATH)
        project_ids = gir_data["id_proyectos"]
        print(f"id_proyectos declarados: {project_ids}")

    comentarios = gir_data["comentarios"]
    gir_id = f"GIR-MR{mr['iid']}"
    print(f"GIR_ID: {gir_id}")

    campaign_path = f"{GIR_DATA_DIR}/{gir_id}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)

    if raw_existing is None:
        print("No existe campaña previa para este MR. Creando desde cero...")
        if projects is None:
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

    # La campaña ya quedo guardada: lanzar el pipeline que muestra "ejecutar-grupos"
    next_pipeline = None
    if GIR_AUTO_EJECUTAR:
        next_pipeline = trigger_execution_pipeline(CI_PROJECT_ID, source_branch)

    if not GIR_AUTO_EJECUTAR:
        next_line = "Lanzamiento automatico desactivado (GIR_AUTO_EJECUTAR=false): corre Run pipeline a mano"
    elif next_pipeline:
        next_line = f"Pipeline de ejecucion lanzado: {next_pipeline.get('web_url')}"
    else:
        next_line = "Pipeline de ejecucion: NO se pudo lanzar, corre Run pipeline a mano"

    log_block("Grupos listos", [
        f"GIR_ID: {gir_id}",
        f"MR: {mr['web_url']}",
        f"Proyectos: {execution_document['total_projects']} en {execution_document['total_groups']} grupo(s)",
        f"Datos: datos_orquestador -> {campaign_path}",
        f"Commit: {commit.get('id')}",
        f"Comentario publicado en MR !{mr['iid']}",
        next_line,
    ])


if __name__ == "__main__":
    main()

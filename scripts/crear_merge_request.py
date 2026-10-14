#!/usr/bin/env python3
"""
crear_merge_request.py

Job final del pipeline de una rama (create-merge). Cuando el pipeline termina
bien, deja listo el paso a la siguiente rama:

    dev -> qa      qa -> main

Pasos:
  1. Valida el input (folio, chg, comentarios, id_proyectos).
  2. Solo en dev: escribe/actualiza orch_input.json (commit con [skip ci]).
     Ese archivo viaja por los merges hasta main y garantiza que el MR dev -> qa
     siempre tenga cambios. En qa y main el pipeline lee el input de ese archivo
     y NO se reescribe (si qa lo modificara chocaria con el siguiente merge de dev).
  3. Crea el MR rama -> siguiente rama (o actualiza el que ya este abierto):
       titulo      : F-{folio}- QSAI | -Masivo {chg}
       descripcion : comentarios, aplicaciones agrupadas en bloques de CHUNK_SIZE
                     y datos de contacto directo para REVERSO (CONTACTO_DIRECTO).

El MR NO se mergea solo: el merge es el control que habilita la siguiente rama.

Variables:
  ACCESS_TOKEN       token con permiso de push en la rama y de crear MRs
  CI_PROJECT_ID, CI_API_V4_URL, CI_COMMIT_BRANCH, CI_PIPELINE_ID (de GitLab CI)
  ORCH_INPUT         (solo dev) JSON de entrada
  CHUNK_SIZE         aplicaciones por grupo en la descripcion (default 10)
  CONTACTO_DIRECTO   JSON con el contacto para REVERSO, ej:
                     {"nombre": "Luis Bayro Garibay Rodriguez", "telefono": "8112345678"}
                     (tambien acepta una lista de esos objetos)
  ORCH_INPUT_FILE    nombre del archivo del input (default orch_input.json)
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from validar_input import parse_input_full


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()
CI_COMMIT_BRANCH = os.getenv("CI_COMMIT_BRANCH", "").strip()
CI_PIPELINE_ID = os.getenv("CI_PIPELINE_ID", "local").strip()

INPUT_FILE = os.getenv("ORCH_INPUT_FILE", "orch_input.json").strip() or "orch_input.json"

# Flujo de promocion: rama actual -> rama destino del MR
NEXT_BRANCH = {"dev": "qa", "qa": "main"}

# Unica rama donde se escribe orch_input.json (donde se captura el input)
INPUT_ORIGIN_BRANCH = "dev"

NOMBRE_KEYS = ("nombre", "name", "contacto", "nombre_completo")
TELEFONO_KEYS = ("telefono", "tel", "celular", "movil", "phone")


def get_chunk_size():
    raw = os.getenv("CHUNK_SIZE", "10").strip()
    try:
        value = int(raw)
    except ValueError:
        print(f"WARN: CHUNK_SIZE invalido ({raw!r}). Se usa 10")
        return 10
    if value <= 0:
        print(f"WARN: CHUNK_SIZE debe ser mayor a 0 ({value}). Se usa 10")
        return 10
    return value


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def api(method, path, params=None, payload=None, allow_error=False):
    url = f"{CI_API_V4_URL}/{path.lstrip('/')}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    headers = {"PRIVATE-TOKEN": ACCESS_TOKEN}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(url, data=body, headers=headers, method=method)

    try:
        with urllib.request.urlopen(
            request, context=ssl._create_unverified_context(), timeout=60
        ) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    except urllib.error.HTTPError as exc:
        raw_error = exc.read().decode("utf-8", errors="replace")
        if allow_error:
            return {"_error": True, "status_code": exc.code, "raw": raw_error}
        fail(f"HTTP {exc.code} {method} {url}: {raw_error}")

    except urllib.error.URLError as exc:
        if allow_error:
            return {"_error": True, "status_code": 0, "raw": str(exc)}
        fail(f"Error de conexion {method} {url}: {exc}")

    except json.JSONDecodeError:
        if allow_error:
            return {"_error": True, "status_code": 0, "raw": "json_decode_error"}
        fail(f"GitLab no regreso JSON valido en {method} {url}")


def project_ref(project_id):
    return urllib.parse.quote(str(project_id).strip(), safe="")


def chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def app_line(project_id):
    info = api("GET", f"projects/{project_ref(project_id)}", allow_error=True)
    if isinstance(info, dict) and not info.get("_error") and info.get("id"):
        name = info.get("name") or info.get("path") or ""
        path = info.get("path_with_namespace") or ""
        return f"{project_id} · {name} ({path})"
    print(f"WARN: no se pudo leer el proyecto {project_id}")
    return f"{project_id} · (sin acceso o no existe)"


def first_value(item, keys):
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def load_contactos():
    """Lee CONTACTO_DIRECTO y devuelve lineas 'Nombre · Telefono'."""
    raw = os.getenv("CONTACTO_DIRECTO", "").strip()
    if not raw:
        print("WARN: la variable CONTACTO_DIRECTO esta vacia")
        return []

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        print(f"WARN: CONTACTO_DIRECTO no es JSON valido: {error}")
        return []

    items = data if isinstance(data, list) else [data]
    lines = []

    for item in items:
        if isinstance(item, str) and item.strip():
            lines.append(item.strip())
        elif isinstance(item, dict):
            nombre = first_value(item, NOMBRE_KEYS)
            telefono = first_value(item, TELEFONO_KEYS)
            if nombre or telefono:
                lines.append(" · ".join(part for part in (nombre, telefono) if part))
            else:
                # Formato {"Nombre": "telefono"}
                for key, value in item.items():
                    lines.append(f"{key} · {value}")

    return lines


def build_title(data):
    return f"F-{data['folio']}- QSAI | -Masivo {data['chg']}"


def build_description(data):
    ids = data["id_proyectos"]
    size = get_chunk_size()
    grupos = list(chunks(ids, size))
    total = len(grupos)

    lines = []
    if data["comentarios"]:
        lines.append(data["comentarios"])
        lines.append("")

    for index, grupo in enumerate(grupos, start=1):
        lines.append(f"**Grupo {index} de {total}** ({len(grupo)} aplicaciones)")
        for project_id in grupo:
            lines.append(app_line(project_id))
        lines.append("")

    lines.append("Datos de contacto directo en caso de REVERSO")
    contactos = load_contactos()
    if contactos:
        lines.extend(contactos)
    else:
        lines.append("(sin datos de contacto: define la variable CONTACTO_DIRECTO)")

    return "\n".join(lines) + "\n"


def write_input_file(branch, data):
    """
    Escribe orch_input.json en la rama actual con un commit [skip ci].
    Incluye el ID del pipeline y la fecha para que el archivo siempre cambie
    y el MR a la siguiente rama tenga diferencias.
    """
    payload = {
        "folio": data["folio"],
        "chg": data["chg"],
        "comentarios": data["comentarios"],
        "id_proyectos": data["id_proyectos"],
        "orquestador_pipeline_id": CI_PIPELINE_ID,
        "origen_rama": branch,
        "fecha": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    content = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    existing = api(
        "GET",
        f"projects/{project_ref(CI_PROJECT_ID)}/repository/files/{urllib.parse.quote(INPUT_FILE, safe='')}",
        params={"ref": branch},
        allow_error=True,
    )
    action = "create" if existing.get("_error") else "update"

    print(f"Escribiendo {INPUT_FILE} en {branch} (accion={action})")
    api(
        "POST",
        f"projects/{project_ref(CI_PROJECT_ID)}/repository/commits",
        payload={
            "branch": branch,
            "commit_message": (
                f"orch_input: folio {data['folio']} {data['chg']} "
                f"pipeline={CI_PIPELINE_ID} [skip ci]"
            ),
            "actions": [{"action": action, "file_path": INPUT_FILE, "content": content}],
        },
    )


def find_open_mr(source, target):
    result = api(
        "GET",
        f"projects/{project_ref(CI_PROJECT_ID)}/merge_requests",
        params={"state": "opened", "source_branch": source, "target_branch": target},
        allow_error=True,
    )
    if isinstance(result, list) and result:
        return result[0]
    return None


def has_changes(source, target):
    """True si source tiene commits o diferencias que target no tiene."""
    result = api(
        "GET",
        f"projects/{project_ref(CI_PROJECT_ID)}/repository/compare",
        params={"from": target, "to": source},
        allow_error=True,
    )
    if isinstance(result, dict) and not result.get("_error"):
        return bool(result.get("commits") or result.get("diffs"))
    return True


def main():
    if not ACCESS_TOKEN:
        fail("Falta ACCESS_TOKEN")
    if not CI_API_V4_URL:
        fail("Falta CI_API_V4_URL")
    if not CI_PROJECT_ID:
        fail("Falta CI_PROJECT_ID")
    if not CI_COMMIT_BRANCH:
        fail("Falta CI_COMMIT_BRANCH")

    target = NEXT_BRANCH.get(CI_COMMIT_BRANCH)
    if not target:
        print(f"La rama {CI_COMMIT_BRANCH} no tiene siguiente rama en el flujo. No se crea MR.")
        return

    data = parse_input_full()
    title = build_title(data)

    print("====================================")
    print("Crear merge request")
    print("====================================")
    print(f"Origen       : {CI_COMMIT_BRANCH}")
    print(f"Destino      : {target}")
    print(f"Titulo       : {title}")
    print(f"Proyectos    : {len(data['id_proyectos'])}")
    print(f"CHUNK_SIZE   : {get_chunk_size()}")

    branch_info = api(
        "GET",
        f"projects/{project_ref(CI_PROJECT_ID)}/repository/branches/{urllib.parse.quote(target, safe='')}",
        allow_error=True,
    )
    if branch_info.get("_error"):
        fail(f"La rama destino {target} no existe en el proyecto")

    description = build_description(data)

    if CI_COMMIT_BRANCH == INPUT_ORIGIN_BRANCH:
        write_input_file(CI_COMMIT_BRANCH, data)
    else:
        print(f"{INPUT_FILE} se conserva tal como llego por merge (no se reescribe en {CI_COMMIT_BRANCH})")

    existing = find_open_mr(CI_COMMIT_BRANCH, target)

    if not existing and not has_changes(CI_COMMIT_BRANCH, target):
        print(f"{CI_COMMIT_BRANCH} no tiene cambios respecto a {target}. No hay nada que mergear.")
        return

    if existing:
        iid = existing.get("iid")
        print(f"Ya existe el MR !{iid}. Se actualiza titulo y descripcion.")
        mr = api(
            "PUT",
            f"projects/{project_ref(CI_PROJECT_ID)}/merge_requests/{iid}",
            payload={"title": title, "description": description},
        )
    else:
        mr = api(
            "POST",
            f"projects/{project_ref(CI_PROJECT_ID)}/merge_requests",
            payload={
                "source_branch": CI_COMMIT_BRANCH,
                "target_branch": target,
                "title": title,
                "description": description,
                # La rama origen (dev/qa) nunca se borra al hacer merge
                "remove_source_branch": False,
                "squash": False,
            },
        )

    print("")
    print("====================================")
    print("Resumen")
    print("====================================")
    print(f"MR      : !{mr.get('iid')}")
    print(f"URL     : {mr.get('web_url')}")
    print(f"{CI_COMMIT_BRANCH} -> {target} (pendiente de merge)")


if __name__ == "__main__":
    main()

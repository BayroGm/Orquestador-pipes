#!/usr/bin/env python3
"""
build_datos_por_ids.py

Reemplaza a find_leaf_projects.py + build_datos_ejecucion.py cuando el
orquestador se corre con un input JSON (ORCH_INPUT):

    {"id_proyectos": [7146, 7150]}

En vez de recorrer todo el grupo, resuelve SOLO esos proyectos directo en
GitLab y los inserta/actualiza en datos_ejecucion.json (repo datos_orquestador).
Los demas proyectos que ya existan en el archivo no se tocan.

Para cada ID:
  1. GET /projects/:id
  2. Busca CONFIG_CICD en este orden:
       a) variable CONFIG_CICD del proyecto
       b) variable CONFIG_CICD del grupo del proyecto, subiendo por los grupos padre
       c) archivo config-cicds/<grupo|proyecto>/CONFIG_CICD.json en datos_orquestador
  3. Arma las entradas prev_enviroments / main (sala_a / sala_b) con la misma
     logica de build_datos_ejecucion.py.

Si algun ID no se puede resolver, el job falla y no se hace commit.
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

import build_datos_ejecucion as b
from validar_input import parse_input

CONFIG_VAR_NAME = os.getenv("GROUP_VARIABLE_NAME", "CONFIG_CICD").strip() or "CONFIG_CICD"


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def api_get_optional(path):
    """GET que devuelve None en 403/404 (sin permiso o no existe)."""
    url = b.build_url(path)
    request = urllib.request.Request(
        url, headers={"PRIVATE-TOKEN": b.ACCESS_TOKEN}, method="GET"
    )
    try:
        with urllib.request.urlopen(
            request, context=ssl._create_unverified_context()
        ) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):
            return None
        body = error.read().decode("utf-8", errors="replace")
        fail(f"HTTP {error.code} consultando {url}: {body}")
    except urllib.error.URLError as error:
        fail(f"Error de conexion consultando {url}: {error}")
    except json.JSONDecodeError:
        fail(f"GitLab no regreso JSON valido en {url}")


def parse_config_value(raw, origen):
    raw = (raw or "").strip()
    if not raw:
        print(f"  [CONFIG VACIA] {origen}")
        return None
    try:
        config = json.loads(raw)
    except json.JSONDecodeError as error:
        print(f"  [CONFIG JSON INVALIDO] {origen}: {error}")
        return None
    cd = config.get("cd") if isinstance(config, dict) else None
    if not isinstance(cd, list):
        print(f"  [CONFIG SIN 'cd' LISTA] {origen}")
        return None
    return cd


def config_from_project_variable(project_id):
    var = api_get_optional(
        f"projects/{b.encode_gitlab_id(project_id)}/variables/"
        f"{urllib.parse.quote(CONFIG_VAR_NAME, safe='')}"
    )
    if not isinstance(var, dict):
        return None, ""
    origen = f"variable de proyecto {project_id}"
    return parse_config_value(var.get("value"), origen), origen


def config_from_group_chain(project):
    """Sube por el arbol de grupos hasta encontrar CONFIG_CICD."""
    namespace = project.get("namespace") or {}
    if namespace.get("kind") != "group":
        return None, ""

    group_id = namespace.get("id")
    visited = set()

    while group_id and group_id not in visited:
        visited.add(group_id)
        group = api_get_optional(f"groups/{b.encode_gitlab_id(group_id)}")
        if not isinstance(group, dict):
            break

        var = api_get_optional(
            f"groups/{b.encode_gitlab_id(group_id)}/variables/"
            f"{urllib.parse.quote(CONFIG_VAR_NAME, safe='')}"
        )
        if isinstance(var, dict):
            origen = f"variable de grupo {group.get('full_path')} ({group_id})"
            cd = parse_config_value(var.get("value"), origen)
            if cd is not None:
                return cd, origen

        group_id = group.get("parent_id")

    return None, ""


def config_from_repo_files(project):
    """Compatibilidad: config-cicds/<nombre>/CONFIG_CICD.json en datos_orquestador."""
    namespace = project.get("namespace") or {}
    candidatos = [
        ("proyecto", b.load_config_cicd_for_project(project)),
        ("grupo", b.load_config_cicd_for_group({"name": namespace.get("name", "")})),
    ]
    for tipo, config in candidatos:
        if isinstance(config, dict) and isinstance(config.get("cd"), list):
            return config["cd"], f"archivo config-cicds ({tipo})"
    return None, ""


def resolve_cd_entries(project):
    project_id = project.get("id")

    cd, origen = config_from_project_variable(project_id)
    if cd is not None:
        return cd, origen

    cd, origen = config_from_group_chain(project)
    if cd is not None:
        return cd, origen

    return config_from_repo_files(project)


def remove_project_everywhere(datos, project_id):
    pid = str(project_id)

    def keep(item):
        return b.safe_string(item.get("id")) != pid

    datos["prev_enviroments"] = [
        p for p in datos.get("prev_enviroments", []) if keep(p)
    ]
    main = datos.setdefault("main", {})
    for key in ("projects", "sala_a", "sala_b"):
        main[key] = [p for p in main.get(key, []) if keep(p)]


def load_or_create_datos():
    path = os.path.join(
        b.CLONE_DIR, b.DATOS_EJECUCION_DIR, b.DATOS_EJECUCION_FILE
    )
    datos = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as file:
                datos = json.load(file)
        except json.JSONDecodeError:
            print("WARN: datos_ejecucion.json existente no es JSON valido. Se recrea.")
            datos = {}

    if not isinstance(datos, dict):
        datos = {}

    datos.setdefault("metadata", {})
    datos.setdefault("prev_enviroments", [])
    datos.setdefault("main", {})
    for key in ("projects", "sala_a", "sala_b"):
        datos["main"].setdefault(key, [])

    return datos, path


def main():
    if not b.ACCESS_TOKEN:
        fail("Falta ACCESS_TOKEN")
    if not b.CI_API_V4_URL:
        fail("Falta CI_API_V4_URL")
    if not b.DATA_PROJECT_ID:
        fail("Falta DATA_PROJECT_ID")

    ids = parse_input()

    print("====================================")
    print("Construyendo datos_ejecucion por id_proyectos")
    print("====================================")
    print(f"IDs solicitados: {ids}")

    b.clone_datos_orquestador()
    datos, datos_path = load_or_create_datos()

    sin_proyecto = []
    sin_config = []
    resueltos = []

    for project_id in ids:
        print("")
        print(f"--- Proyecto {project_id} ---")

        project = api_get_optional(f"projects/{b.encode_gitlab_id(project_id)}")
        if not isinstance(project, dict) or not project.get("id"):
            print("  No existe o el ACCESS_TOKEN no tiene acceso")
            sin_proyecto.append(project_id)
            continue

        print(f"  Nombre: {project.get('name')}")
        print(f"  Path  : {project.get('path_with_namespace')}")

        cd_entries, origen = resolve_cd_entries(project)
        if cd_entries is None:
            print(f"  Sin {CONFIG_VAR_NAME} (proyecto, grupos padre ni config-cicds)")
            sin_config.append(project_id)
            continue

        print(f"  {CONFIG_VAR_NAME} tomado de: {origen}")

        remove_project_everywhere(datos, project_id)

        added = b.add_project_to_datos(
            project,
            cd_entries,
            datos["prev_enviroments"],
            datos["main"]["projects"],
            datos["main"]["sala_a"],
            datos["main"]["sala_b"],
            set(),
        )
        if added:
            resueltos.append(project_id)

    if sin_proyecto or sin_config:
        print("")
        print("====================================")
        print("NO SE PUDIERON RESOLVER TODOS LOS IDs")
        print("====================================")
        if sin_proyecto:
            print(f"No existen / sin acceso     : {sin_proyecto}")
        if sin_config:
            print(f"Sin {CONFIG_VAR_NAME}          : {sin_config}")
        fail("Corrige los IDs o define CONFIG_CICD y vuelve a correr. No se hizo commit.")

    meta = datos["metadata"]
    meta["data_project_id"] = b.DATA_PROJECT_ID
    meta["ultima_resolucion_por_ids"] = resueltos
    meta["proyectos_en_archivo"] = len(datos["main"]["projects"])

    os.makedirs(os.path.dirname(datos_path), exist_ok=True)
    with open(datos_path, "w", encoding="utf-8") as file:
        json.dump(datos, file, indent=2, ensure_ascii=False)
        file.write("\n")

    print("")
    print("====================================")
    print("Resumen")
    print("====================================")
    print(f"Proyectos resueltos : {len(resueltos)} -> {resueltos}")
    print(f"prev_enviroments    : {len(datos['prev_enviroments'])}")
    print(f"main.sala_a         : {len(datos['main']['sala_a'])}")
    print(f"main.sala_b         : {len(datos['main']['sala_b'])}")

    b.commit_and_push_datos_ejecucion()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3

import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
import urllib.error
from collections import deque


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
GROUP_ID_SEARCH = os.getenv("GROUP_ID_SEARCH", "").strip()

CHILD_JOB_IMAGE = os.getenv(
    "CHILD_JOB_IMAGE",
    "quay.ocp.banorte.com/base/helm:git"
).strip()

CONFIG_CICD_DIR = os.getenv(
    "CONFIG_CICD_DIR",
    "config_cicd"
).strip()

OUTPUT_CHILD_PIPELINE = os.getenv(
    "OUTPUT_CHILD_PIPELINE",
    "child-pipeline.yml"
).strip()

OUTPUT_PROJECTS_TXT = os.getenv(
    "OUTPUT_PROJECTS_TXT",
    "leaf_projects.txt"
).strip()

OUTPUT_PROJECTS_JSON = os.getenv(
    "OUTPUT_PROJECTS_JSON",
    "leaf_projects.json"
).strip()

GROUP_VARIABLE_NAME = os.getenv(
    "GROUP_VARIABLE_NAME",
    "CONFIG_CICD"
).strip()


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def validate_env():
    if not ACCESS_TOKEN:
        fail("Falta la variable ACCESS_TOKEN")

    if not CI_API_V4_URL:
        fail("Falta la variable CI_API_V4_URL")

    if not GROUP_ID_SEARCH:
        fail("Falta la variable GROUP_ID_SEARCH")


def encode_gitlab_id(value):
    value = str(value).strip()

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


def gitlab_get(path, params=None, allow_404=False):
    url = build_url(path, params)

    headers = {
        "PRIVATE-TOKEN": ACCESS_TOKEN
    }

    request = urllib.request.Request(
        url,
        headers=headers,
        method="GET"
    )

    ssl_context = ssl._create_unverified_context()

    try:
        with urllib.request.urlopen(request, context=ssl_context) as response:
            body = response.read().decode("utf-8")
            return json.loads(body)

    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")

        if allow_404 and error.code == 404:
            return None

        print("ERROR HTTP consultando GitLab")
        print(f"URL: {url}")
        print(f"Status: {error.code}")
        print(body)
        sys.exit(1)

    except urllib.error.URLError as error:
        print("ERROR de conexion consultando GitLab")
        print(f"URL: {url}")
        print(str(error))
        sys.exit(1)

    except json.JSONDecodeError:
        print("ERROR: GitLab no regreso JSON valido")
        print(f"URL: {url}")
        sys.exit(1)

    except Exception as error:
        print("ERROR inesperado consultando GitLab")
        print(f"URL: {url}")
        print(str(error))
        sys.exit(1)


def gitlab_get_all_pages(path, extra_params=None):
    if extra_params is None:
        extra_params = {}

    page = 1
    all_items = []

    while True:
        params = dict(extra_params)
        params["per_page"] = 100
        params["page"] = page

        data = gitlab_get(path, params)

        if not isinstance(data, list):
            print("ERROR: La respuesta de GitLab no fue una lista")
            print(json.dumps(data, indent=2, ensure_ascii=False))
            sys.exit(1)

        if len(data) == 0:
            break

        all_items.extend(data)
        page += 1

    return all_items


def safe_string(value):
    if value is None:
        return ""

    return str(value).replace("\n", " ").replace("\r", " ").strip()


def safe_folder_name(value):
    value = safe_string(value).lower()
    value = re.sub(r"[^a-z0-9._-]+", "-", value)
    value = value.strip("-")

    if not value:
        value = "grupo"

    return value[:120]


def escape_single_quotes(value):
    return safe_string(value).replace("'", "'\"'\"'")


def get_group(group_id_or_path):
    encoded = encode_gitlab_id(group_id_or_path)
    return gitlab_get(f"groups/{encoded}")


def get_subgroups(group_id):
    encoded = encode_gitlab_id(group_id)

    return gitlab_get_all_pages(
        f"groups/{encoded}/subgroups",
        {
            "all_available": "true"
        }
    )


def get_direct_projects(group_id):
    encoded = encode_gitlab_id(group_id)

    return gitlab_get_all_pages(
        f"groups/{encoded}/projects",
        {
            "include_subgroups": "false",
            "simple": "false"
        }
    )


def get_group_variable(group_id, variable_name):
    encoded_group_id = encode_gitlab_id(group_id)
    encoded_variable = urllib.parse.quote(variable_name, safe="")

    return gitlab_get(
        f"groups/{encoded_group_id}/variables/{encoded_variable}",
        allow_404=True
    )


def save_config_cicd_if_needed(leaf_group):
    group_id = safe_string(leaf_group.get("id"))
    group_name = safe_string(leaf_group.get("name"))
    group_path = safe_string(leaf_group.get("full_path"))

    folder_name = safe_folder_name(group_name)
    target_dir = os.path.join(CONFIG_CICD_DIR, folder_name)
    target_file = os.path.join(target_dir, f"{GROUP_VARIABLE_NAME}.json")

    os.makedirs(target_dir, exist_ok=True)

    if os.path.exists(target_file):
        print(f"CONFIG_CICD ya existe, no se vuelve a escribir: {target_file}")
        return {
            "exists": True,
            "created": False,
            "found": True,
            "valid_json": True,
            "path": target_file,
            "message": "Ya existia localmente"
        }

    print(f"Buscando variable {GROUP_VARIABLE_NAME} en grupo hoja: {group_path}")

    variable = get_group_variable(group_id, GROUP_VARIABLE_NAME)

    if variable is None:
        print(f"No existe variable {GROUP_VARIABLE_NAME} en grupo: {group_path}")
        return {
            "exists": False,
            "created": False,
            "found": False,
            "valid_json": False,
            "path": target_file,
            "message": "Variable no encontrada"
        }

    raw_value = variable.get("value", "")

    if raw_value is None or str(raw_value).strip() == "":
        print(f"La variable {GROUP_VARIABLE_NAME} esta vacia en grupo: {group_path}")
        return {
            "exists": False,
            "created": False,
            "found": True,
            "valid_json": False,
            "path": target_file,
            "message": "Variable vacia"
        }

    try:
        parsed_json = json.loads(raw_value)
    except json.JSONDecodeError as error:
        print(f"ERROR: La variable {GROUP_VARIABLE_NAME} no es JSON valido en grupo: {group_path}")
        print(f"Detalle: {str(error)}")

        invalid_file = os.path.join(target_dir, f"{GROUP_VARIABLE_NAME}.invalid.txt")

        with open(invalid_file, "w", encoding="utf-8") as file:
            file.write(str(raw_value))

        return {
            "exists": False,
            "created": False,
            "found": True,
            "valid_json": False,
            "path": invalid_file,
            "message": "JSON invalido, se guardo como .invalid.txt"
        }

    with open(target_file, "w", encoding="utf-8") as file:
        json.dump(parsed_json, file, indent=2, ensure_ascii=False)

    print(f"CONFIG_CICD guardado correctamente en: {target_file}")

    return {
        "exists": False,
        "created": True,
        "found": True,
        "valid_json": True,
        "path": target_file,
        "message": "Archivo creado"
    }


def normalize_project(project, leaf_group, config_status):
    return {
        "project_id": safe_string(project.get("id")),
        "project_name": safe_string(project.get("name")),
        "project_path": safe_string(project.get("path_with_namespace")),
        "project_web_url": safe_string(project.get("web_url")),
        "leaf_group_id": safe_string(leaf_group.get("id")),
        "leaf_group_name": safe_string(leaf_group.get("name")),
        "leaf_group_path": safe_string(leaf_group.get("full_path")),
        "config_cicd_found": config_status.get("found", False),
        "config_cicd_created": config_status.get("created", False),
        "config_cicd_exists": config_status.get("exists", False),
        "config_cicd_valid_json": config_status.get("valid_json", False),
        "config_cicd_path": config_status.get("path", ""),
        "config_cicd_message": config_status.get("message", ""),
    }


def find_leaf_projects(root_group):
    queue = deque()
    visited_groups = set()
    leaf_projects = []
    leaf_groups = []

    queue.append({
        "id": safe_string(root_group.get("id")),
        "name": safe_string(root_group.get("name")),
        "full_path": safe_string(root_group.get("full_path")),
    })

    while queue:
        current_group = queue.popleft()

        group_id = safe_string(current_group.get("id"))
        group_name = safe_string(current_group.get("name"))
        group_path = safe_string(current_group.get("full_path"))

        if not group_id:
            continue

        if group_id in visited_groups:
            continue

        visited_groups.add(group_id)

        print("")
        print("====================================")
        print("Revisando grupo")
        print(f"ID: {group_id}")
        print(f"Nombre: {group_name}")
        print(f"Path: {group_path}")
        print("====================================")

        subgroups = get_subgroups(group_id)

        if subgroups:
            print(f"Este grupo tiene {len(subgroups)} subgrupo(s). Bajando al siguiente nivel...")

            for subgroup in subgroups:
                subgroup_id = safe_string(subgroup.get("id"))
                subgroup_name = safe_string(subgroup.get("name"))
                subgroup_path = safe_string(subgroup.get("full_path"))

                print(f"Subgrupo encontrado: {subgroup_path}")

                queue.append({
                    "id": subgroup_id,
                    "name": subgroup_name,
                    "full_path": subgroup_path,
                })

            continue

        print("Grupo hoja detectado")
        print(f"Grupo hoja: {group_path}")

        leaf_groups.append(current_group)

        config_status = save_config_cicd_if_needed(current_group)

        projects = get_direct_projects(group_id)

        if not projects:
            print(f"El grupo hoja no tiene proyectos directos: {group_path}")
            continue

        print(f"Proyectos directos encontrados en ultimo nivel: {len(projects)}")

        for project in projects:
            item = normalize_project(project, current_group, config_status)
            leaf_projects.append(item)

            print("Proyecto de ultimo nivel:")
            print(f"ID: {item['project_id']}")
            print(f"Nombre: {item['project_name']}")
            print(f"Path: {item['project_path']}")
            print(f"Grupo hoja: {item['leaf_group_path']}")
            print(f"CONFIG_CICD: {item['config_cicd_message']}")

    return {
        "visited_groups_count": len(visited_groups),
        "leaf_groups_count": len(leaf_groups),
        "leaf_projects": leaf_projects,
    }


def write_leaf_projects_txt(projects):
    with open(OUTPUT_PROJECTS_TXT, "w", encoding="utf-8") as file:
        if not projects:
            file.write("No se encontraron proyectos en grupos hoja.\n")
            return

        for project in projects:
            file.write(
                f"{project['project_id']} | "
                f"{project['project_name']} | "
                f"{project['project_path']} | "
                f"leaf_group={project['leaf_group_path']} | "
                f"config_cicd={project['config_cicd_path']} | "
                f"config_status={project['config_cicd_message']}\n"
            )


def write_leaf_projects_json(projects):
    with open(OUTPUT_PROJECTS_JSON, "w", encoding="utf-8") as file:
        json.dump(projects, file, indent=2, ensure_ascii=False)


def write_child_pipeline_print_only(projects):
    with open(OUTPUT_CHILD_PIPELINE, "w", encoding="utf-8") as file:
        file.write("stages:\n")
        file.write("  - test\n")
        file.write("\n")

        file.write("print-leaf-projects:\n")
        file.write("  stage: test\n")
        file.write("  image:\n")
        file.write(f"    name: {CHILD_JOB_IMAGE}\n")
        file.write("  script:\n")
        file.write("    - echo 'Proyectos encontrados solo en grupos de ultimo nivel:'\n")
        file.write("    - echo 'Formato: ID | Nombre | Path | Grupo hoja | CONFIG_CICD'\n")
        file.write("    - echo '===================================='\n")

        if not projects:
            file.write("    - echo 'No se encontraron proyectos en grupos hoja.'\n")
            return

        for project in projects:
            line = (
                f"{project['project_id']} | "
                f"{project['project_name']} | "
                f"{project['project_path']} | "
                f"leaf_group={project['leaf_group_path']} | "
                f"config_cicd={project['config_cicd_path']} | "
                f"config_status={project['config_cicd_message']}"
            )

            escaped_line = escape_single_quotes(line)
            file.write(f"    - echo '{escaped_line}'\n")


def main():
    validate_env()

    print("====================================")
    print("Buscando proyectos en grupos hoja")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"GROUP_ID_SEARCH={GROUP_ID_SEARCH}")
    print(f"CHILD_JOB_IMAGE={CHILD_JOB_IMAGE}")
    print(f"CONFIG_CICD_DIR={CONFIG_CICD_DIR}")
    print(f"GROUP_VARIABLE_NAME={GROUP_VARIABLE_NAME}")

    root_group = get_group(GROUP_ID_SEARCH)

    root_group_id = safe_string(root_group.get("id"))
    root_group_name = safe_string(root_group.get("name"))
    root_group_path = safe_string(root_group.get("full_path"))

    print("")
    print("Grupo raiz detectado")
    print(f"ID: {root_group_id}")
    print(f"Nombre: {root_group_name}")
    print(f"Path: {root_group_path}")

    result = find_leaf_projects(root_group)
    projects = result["leaf_projects"]

    print("")
    print("====================================")
    print("Resumen final")
    print("====================================")
    print(f"Grupos revisados: {result['visited_groups_count']}")
    print(f"Grupos hoja encontrados: {result['leaf_groups_count']}")
    print(f"Proyectos encontrados en grupos hoja: {len(projects)}")

    write_leaf_projects_txt(projects)
    write_leaf_projects_json(projects)
    write_child_pipeline_print_only(projects)

    print("")
    print("Archivos generados:")
    print(f"- {OUTPUT_PROJECTS_TXT}")
    print(f"- {OUTPUT_PROJECTS_JSON}")
    print(f"- {OUTPUT_CHILD_PIPELINE}")
    print(f"- {CONFIG_CICD_DIR}/")

    print("")
    print("Contenido de leaf_projects.txt:")
    print("====================================")
    with open(OUTPUT_PROJECTS_TXT, "r", encoding="utf-8") as file:
        print(file.read())

    print("Contenido de child-pipeline.yml:")
    print("====================================")
    with open(OUTPUT_CHILD_PIPELINE, "r", encoding="utf-8") as file:
        print(file.read())


if __name__ == "__main__":
    main()
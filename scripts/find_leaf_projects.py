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
    """
    GitLab acepta ID numerico o full_path.
    Si viene path con diagonales, se debe codificar.
    Ejemplo:
      desarrollo/desarrollo-y-servicios/ap0162-mca
    Queda:
      desarrollo%2Fdesarrollo-y-servicios%2Fap0162-mca
    """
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


def gitlab_get(path, params=None):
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


def normalize_project(project, leaf_group):
    return {
        "project_id": safe_string(project.get("id")),
        "project_name": safe_string(project.get("name")),
        "project_path": safe_string(project.get("path_with_namespace")),
        "project_web_url": safe_string(project.get("web_url")),
        "leaf_group_id": safe_string(leaf_group.get("id")),
        "leaf_group_name": safe_string(leaf_group.get("name")),
        "leaf_group_path": safe_string(leaf_group.get("full_path")),
    }


def sanitize_job_name(value):
    value = safe_string(value).lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = value.strip("-")

    if not value:
        value = "project"

    return value[:90]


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

        projects = get_direct_projects(group_id)

        if not projects:
            print(f"El grupo hoja no tiene proyectos directos: {group_path}")
            continue

        print(f"Proyectos directos encontrados: {len(projects)}")

        for project in projects:
            item = normalize_project(project, current_group)
            leaf_projects.append(item)

            print("Proyecto hoja:")
            print(f"ID: {item['project_id']}")
            print(f"Nombre: {item['project_name']}")
            print(f"Path: {item['project_path']}")
            print(f"Grupo hoja: {item['leaf_group_path']}")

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
                f"leaf_group={project['leaf_group_path']}\n"
            )


def write_leaf_projects_json(projects):
    with open(OUTPUT_PROJECTS_JSON, "w", encoding="utf-8") as file:
        json.dump(projects, file, indent=2, ensure_ascii=False)


def write_child_pipeline_print_only(projects):
    """
    Child pipeline simple:
    Solo imprime los proyectos encontrados.
    """
    with open(OUTPUT_CHILD_PIPELINE, "w", encoding="utf-8") as file:
        file.write("stages:\n")
        file.write("  - test\n")
        file.write("\n")
        file.write("print-leaf-projects:\n")
        file.write("  stage: test\n")
        file.write("  image:\n")
        file.write(f"    name: {CHILD_JOB_IMAGE}\n")
        file.write("  script:\n")
        file.write("    - |\n")
        file.write("      echo \"Proyectos encontrados en grupos hoja:\"\n")
        file.write("      echo \"Formato: ID | Nombre | Path | Grupo hoja\"\n")
        file.write("      echo \"====================================\"\n")
        file.write("      cat <<'PROJECTS'\n")

        if not projects:
            file.write("      No se encontraron proyectos en grupos hoja.\n")
        else:
            for project in projects:
                file.write(
                    "      "
                    f"{project['project_id']} | "
                    f"{project['project_name']} | "
                    f"{project['project_path']} | "
                    f"leaf_group={project['leaf_group_path']}\n"
                )

        file.write("PROJECTS\n")


def write_child_pipeline_job_per_project(projects):
    """
    Si despues quieres un job por proyecto, puedes cambiar en main:
      write_child_pipeline_print_only(projects)
    por:
      write_child_pipeline_job_per_project(projects)

    Por ahora lo dejo listo, pero no se usa por defecto.
    """
    with open(OUTPUT_CHILD_PIPELINE, "w", encoding="utf-8") as file:
        file.write("stages:\n")
        file.write("  - process\n")
        file.write("\n")

        if not projects:
            file.write("no-projects-found:\n")
            file.write("  stage: process\n")
            file.write("  image:\n")
            file.write(f"    name: {CHILD_JOB_IMAGE}\n")
            file.write("  script:\n")
            file.write("    - echo \"No se encontraron proyectos en grupos hoja.\"\n")
            return

        used_job_names = set()

        for project in projects:
            base_name = sanitize_job_name(project["project_name"])
            job_name = f"process-{project['project_id']}-{base_name}"

            if job_name in used_job_names:
                job_name = f"{job_name}-{len(used_job_names)}"

            used_job_names.add(job_name)

            file.write(f"{job_name}:\n")
            file.write("  stage: process\n")
            file.write("  image:\n")
            file.write(f"    name: {CHILD_JOB_IMAGE}\n")
            file.write("  variables:\n")
            file.write(f"    PROJECT_ID: \"{project['project_id']}\"\n")
            file.write(f"    PROJECT_NAME: \"{project['project_name']}\"\n")
            file.write(f"    PROJECT_PATH: \"{project['project_path']}\"\n")
            file.write(f"    LEAF_GROUP_PATH: \"{project['leaf_group_path']}\"\n")
            file.write("  script:\n")
            file.write("    - echo \"Procesando proyecto ${PROJECT_NAME}\"\n")
            file.write("    - echo \"ID ${PROJECT_ID}\"\n")
            file.write("    - echo \"PATH ${PROJECT_PATH}\"\n")
            file.write("    - echo \"GRUPO HOJA ${LEAF_GROUP_PATH}\"\n")
            file.write("\n")


def main():
    validate_env()

    print("====================================")
    print("Buscando proyectos en grupos hoja")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"GROUP_ID_SEARCH={GROUP_ID_SEARCH}")
    print(f"CHILD_JOB_IMAGE={CHILD_JOB_IMAGE}")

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

    # Por defecto solo imprime los proyectos en el child pipeline.
    write_child_pipeline_print_only(projects)

    # Si quieres que el child pipeline cree un job por proyecto,
    # reemplaza la linea anterior por esta:
    # write_child_pipeline_job_per_project(projects)

    print("")
    print("Archivos generados:")
    print(f"- {OUTPUT_PROJECTS_TXT}")
    print(f"- {OUTPUT_PROJECTS_JSON}")
    print(f"- {OUTPUT_CHILD_PIPELINE}")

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
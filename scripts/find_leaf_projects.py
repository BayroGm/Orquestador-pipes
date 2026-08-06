#!/usr/bin/env python3

import json
import os
import re
import ssl
import sys
import shutil
import subprocess
import urllib.parse
import urllib.request
import urllib.error
from collections import deque


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
GROUP_ID_SEARCH = os.getenv("GROUP_ID_SEARCH", "").strip()

GROUP_VARIABLE_NAME = os.getenv("GROUP_VARIABLE_NAME", "CONFIG_CICD").strip()
CONFIG_CICD_DIR = os.getenv("CONFIG_CICD_DIR", "config-cicds").strip()

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

GENERATED_DIR = os.getenv("GENERATED_DIR", "_generated_config_cicds").strip()
CLONE_DIR = os.getenv("CLONE_DIR", "_datos_orquestador").strip()


def log(message):
    print(message)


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

    if not DATA_PROJECT_ID:
        fail("Falta la variable DATA_PROJECT_ID")

    if not DATA_PROJECT_BRANCH:
        fail("Falta la variable DATA_PROJECT_BRANCH")

    if not GROUP_VARIABLE_NAME:
        fail("Falta la variable GROUP_VARIABLE_NAME")

    if not CONFIG_CICD_DIR:
        fail("Falta la variable CONFIG_CICD_DIR")


def safe_string(value):
    if value is None:
        return ""

    return str(value).replace("\n", " ").replace("\r", " ").strip()


def sanitize_folder_name(value):
    value = safe_string(value).lower()
    value = re.sub(r"[^a-z0-9._-]+", "-", value)
    value = value.strip("-")

    if not value:
        value = "grupo"

    return value[:120]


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

    request = urllib.request.Request(
        url,
        headers={
            "PRIVATE-TOKEN": ACCESS_TOKEN
        },
        method="GET"
    )

    try:
        with urllib.request.urlopen(
            request,
            context=ssl._create_unverified_context()
        ) as response:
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


def get_group(group_id_or_path):
    encoded_group = encode_gitlab_id(group_id_or_path)
    return gitlab_get(f"groups/{encoded_group}")


def get_subgroups(group_id):
    encoded_group = encode_gitlab_id(group_id)

    return gitlab_get_all_pages(
        f"groups/{encoded_group}/subgroups",
        {
            "all_available": "true"
        }
    )


def get_group_variable(group_id, variable_name):
    encoded_group = encode_gitlab_id(group_id)
    encoded_variable = urllib.parse.quote(variable_name, safe="")

    return gitlab_get(
        f"groups/{encoded_group}/variables/{encoded_variable}",
        allow_404=True
    )


def get_project(project_id):
    encoded_project = encode_gitlab_id(project_id)
    return gitlab_get(f"projects/{encoded_project}")


def find_leaf_groups(root_group):
    queue = deque()
    visited = set()
    leaf_groups = []

    queue.append({
        "id": safe_string(root_group.get("id")),
        "name": safe_string(root_group.get("name")),
        "full_path": safe_string(root_group.get("full_path"))
    })

    while queue:
        group = queue.popleft()

        group_id = safe_string(group.get("id"))
        group_name = safe_string(group.get("name"))
        group_path = safe_string(group.get("full_path"))

        if not group_id:
            continue

        if group_id in visited:
            continue

        visited.add(group_id)

        print("")
        print("====================================")
        print("Revisando grupo")
        print(f"ID: {group_id}")
        print(f"Nombre: {group_name}")
        print(f"Path: {group_path}")
        print("====================================")

        subgroups = get_subgroups(group_id)

        if subgroups:
            print(f"Este grupo tiene {len(subgroups)} subgrupo(s). Bajando al siguiente nivel.")

            for subgroup in subgroups:
                queue.append({
                    "id": safe_string(subgroup.get("id")),
                    "name": safe_string(subgroup.get("name")),
                    "full_path": safe_string(subgroup.get("full_path"))
                })

            continue

        print(f"Grupo hoja detectado: {group_path}")
        leaf_groups.append(group)

    return leaf_groups, visited


def validate_and_parse_json(raw_value, group_path):
    if raw_value is None or str(raw_value).strip() == "":
        print(f"Variable {GROUP_VARIABLE_NAME} vacia en grupo: {group_path}")
        return None

    try:
        return json.loads(raw_value)
    except json.JSONDecodeError as error:
        print(f"Variable {GROUP_VARIABLE_NAME} no es JSON valido en grupo: {group_path}")
        print(f"Detalle: {str(error)}")
        return None


def prepare_generated_dir():
    if os.path.exists(GENERATED_DIR):
        shutil.rmtree(GENERATED_DIR)

    os.makedirs(GENERATED_DIR, exist_ok=True)


def export_group_config(group, used_folders):
    group_id = safe_string(group.get("id"))
    group_name = safe_string(group.get("name"))
    group_path = safe_string(group.get("full_path"))

    print("")
    print("Buscando variable de grupo")
    print(f"Grupo: {group_name}")
    print(f"Path: {group_path}")

    variable = get_group_variable(group_id, GROUP_VARIABLE_NAME)

    if variable is None:
        print(f"No existe {GROUP_VARIABLE_NAME} en: {group_path}")
        return False

    parsed_json = validate_and_parse_json(
        variable.get("value", ""),
        group_path
    )

    if parsed_json is None:
        return False

    folder_name = sanitize_folder_name(group_name)

    if folder_name in used_folders:
        folder_name = f"{folder_name}-{group_id}"

    used_folders.add(folder_name)

    target_dir = os.path.join(GENERATED_DIR, folder_name)
    target_file = os.path.join(target_dir, f"{GROUP_VARIABLE_NAME}.json")

    os.makedirs(target_dir, exist_ok=True)

    content = json.dumps(
        parsed_json,
        indent=2,
        ensure_ascii=False,
        sort_keys=True
    ) + "\n"

    with open(target_file, "w", encoding="utf-8") as file:
        file.write(content)

    print(f"Exportado: {target_file}")
    return True


def run_command(command, cwd=None, allow_error=False):
    result = subprocess.run(
        command,
        cwd=cwd,
        text=True,
        capture_output=True
    )

    if result.stdout:
        print(result.stdout.strip())

    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())

        if not allow_error:
            raise RuntimeError("Error ejecutando comando: " + " ".join(command))

    return result


def build_authenticated_repo_url(http_url_to_repo):
    if not http_url_to_repo:
        fail("El proyecto destino no regreso http_url_to_repo")

    parsed = urllib.parse.urlsplit(http_url_to_repo)

    token = urllib.parse.quote(ACCESS_TOKEN, safe="")

    netloc = f"oauth2:{token}@{parsed.netloc}"

    return urllib.parse.urlunsplit(
        (
            parsed.scheme,
            netloc,
            parsed.path,
            parsed.query,
            parsed.fragment
        )
    )


def clone_data_project():
    project = get_project(DATA_PROJECT_ID)

    project_name = safe_string(project.get("name"))
    project_path = safe_string(project.get("path_with_namespace"))
    http_url_to_repo = safe_string(project.get("http_url_to_repo"))

    print("")
    print("====================================")
    print("Proyecto destino")
    print("====================================")
    print(f"ID: {DATA_PROJECT_ID}")
    print(f"Nombre: {project_name}")
    print(f"Path: {project_path}")
    print(f"Rama destino: {DATA_PROJECT_BRANCH}")

    if os.path.exists(CLONE_DIR):
        shutil.rmtree(CLONE_DIR)

    repo_url = build_authenticated_repo_url(http_url_to_repo)

    run_command(
        [
            "git",
            "-c",
            "http.sslVerify=false",
            "clone",
            "--branch",
            DATA_PROJECT_BRANCH,
            "--single-branch",
            repo_url,
            CLONE_DIR
        ]
    )


def replace_config_folder_in_data_project():
    if not os.path.isdir(GENERATED_DIR):
        fail(f"No existe directorio generado: {GENERATED_DIR}")

    target_config_dir = os.path.join(CLONE_DIR, CONFIG_CICD_DIR)

    if os.path.exists(target_config_dir):
        print(f"Eliminando carpeta anterior: {target_config_dir}")
        shutil.rmtree(target_config_dir)

    print(f"Copiando nueva carpeta {GENERATED_DIR} hacia {target_config_dir}")
    shutil.copytree(GENERATED_DIR, target_config_dir)


def commit_and_push_data_project():
    print("")
    print("====================================")
    print("Validando cambios en datos_orquestador")
    print("====================================")

    run_command(["git", "config", "user.name", GIT_USER_NAME], cwd=CLONE_DIR)
    run_command(["git", "config", "user.email", GIT_USER_EMAIL], cwd=CLONE_DIR)
    run_command(["git", "config", "http.sslVerify", "false"], cwd=CLONE_DIR)

    run_command(["git", "add", CONFIG_CICD_DIR], cwd=CLONE_DIR)

    status = run_command(
        ["git", "status", "--porcelain", "--", CONFIG_CICD_DIR],
        cwd=CLONE_DIR
    )

    if not status.stdout.strip():
        print("No hay cambios en config-cicds. No se genera commit.")
        return False

    print("Cambios detectados:")
    print(status.stdout.strip())

    commit_message = f"Actualiza {GROUP_VARIABLE_NAME} de grupos hoja [skip ci]"

    run_command(
        [
            "git",
            "commit",
            "-m",
            commit_message
        ],
        cwd=CLONE_DIR
    )

    run_command(
        [
            "git",
            "push",
            "origin",
            f"HEAD:{DATA_PROJECT_BRANCH}"
        ],
        cwd=CLONE_DIR
    )

    print("Commit enviado correctamente a datos_orquestador.")
    return True


def main():
    validate_env()

    print("====================================")
    print("Sincronizando CONFIG_CICD hacia datos_orquestador")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"GROUP_ID_SEARCH={GROUP_ID_SEARCH}")
    print(f"GROUP_VARIABLE_NAME={GROUP_VARIABLE_NAME}")
    print(f"CONFIG_CICD_DIR={CONFIG_CICD_DIR}")
    print(f"DATA_PROJECT_ID={DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH={DATA_PROJECT_BRANCH}")

    root_group = get_group(GROUP_ID_SEARCH)

    print("")
    print("Grupo raiz detectado")
    print(f"ID: {safe_string(root_group.get('id'))}")
    print(f"Nombre: {safe_string(root_group.get('name'))}")
    print(f"Path: {safe_string(root_group.get('full_path'))}")
    root_projects = get_direct_projects(GROUP_ID_SEARCH)
    print("")
    print("====================================")
    print("PROYECTOS DIRECTOS DEL GRUPO RAIZ")
    print("====================================")
    print(f"Total: {len(root_projects)}")

    for project in root_projects:
        print( f"- {project['name']} " f"({project['id']})")


    print("")
    print("Grupo raiz detectado")
    print(f"ID: {safe_string(root_group.get('id'))}")
    print(f"Nombre: {safe_string(root_group.get('name'))}")
    print(f"Path: {safe_string(root_group.get('full_path'))}")

    leaf_groups, visited_groups = find_leaf_groups(root_group)

    print("")
    print("====================================")
    print("Resumen de grupos")
    print("====================================")
    print(f"Grupos revisados: {len(visited_groups)}")
    print(f"Grupos hoja encontrados: {len(leaf_groups)}")

    prepare_generated_dir()

    exported_count = 0
    used_folders = set()

    for group in leaf_groups:
        if export_group_config(group, used_folders):
            exported_count += 1
    print("")
    print("====================================")
    print("EXPORTANDO CONFIG_CICD DE PROYECTOS")
    print("====================================")

    for project in root_projects:
        export_project_config(project)

    print("")
    print("====================================")
    print("Resumen de exportacion")
    print("====================================")
    print(f"CONFIG_CICD exportados: {exported_count}")
    print(f"Directorio temporal generado: {GENERATED_DIR}")

    if exported_count == 0:
        fail(
            "No se exporto ningun CONFIG_CICD. "
            "No se actualizara datos_orquestador para evitar borrar informacion."
        )

    clone_data_project()
    replace_config_folder_in_data_project()
    commit_and_push_data_project()



def get_direct_projects(group_id):
    return gitlab_get_all_pages(
        f"groups/{encode_gitlab_id(group_id)}/projects",
        {
            "include_subgroups": "false"
        }
    )
def get_project_variable(project_id, variable_name):

    response = gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}/variables/{urllib.parse.quote(variable_name, safe='')}",
        allow_error=True
    )

    if not response or response.get("_error"):
        return None

    return response

def export_project_config(project):

    project_id = project["id"]
    project_name = safe_string(project["name"])
    project_path = safe_string(project["path_with_namespace"])

    print("")
    print("====================================")
    print("Buscando variable de proyecto")
    print(f"Proyecto: {project_name}")
    print(f"Path: {project_path}")

    variable = get_project_variable(
        project_id,
        GROUP_VARIABLE_NAME
    )

    if not variable:
        print(
            f"No existe {GROUP_VARIABLE_NAME} en proyecto: {project_path}"
        )
        return False

    output_dir = os.path.join(
        GENERATED_DIR,
        project_name
    )

    os.makedirs(output_dir, exist_ok=True)

    output_file = os.path.join(
        output_dir,
        "CONFIG_CICD.json"
    )

    with open(
        output_file,
        "w",
        encoding="utf-8"
    ) as file:
        file.write(
            safe_string(variable.get("value"))
        )

    print(f"Exportado: {output_file}")

    return True

if __name__ == "__main__":
    main()
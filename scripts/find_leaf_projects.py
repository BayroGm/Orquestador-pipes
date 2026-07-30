#!/usr/bin/env python3

import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
import urllib.error
import subprocess
from collections import deque


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
GROUP_ID_SEARCH = os.getenv("GROUP_ID_SEARCH", "").strip()

GROUP_VARIABLE_NAME = os.getenv("GROUP_VARIABLE_NAME", "CONFIG_CICD").strip()
CONFIG_CICD_DIR = os.getenv("CONFIG_CICD_DIR", "config-cicds").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CI_SERVER_HOST = os.getenv("CI_SERVER_HOST", "").strip()
CI_PROJECT_PATH = os.getenv("CI_PROJECT_PATH", "").strip()
CI_COMMIT_REF_NAME = os.getenv("CI_COMMIT_REF_NAME", "").strip()

DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() == "true"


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

    if not CONFIG_CICD_DIR:
        fail("Falta la variable CONFIG_CICD_DIR")

    if not GROUP_VARIABLE_NAME:
        fail("Falta la variable GROUP_VARIABLE_NAME")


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
    encoded_variable_name = urllib.parse.quote(variable_name, safe="")

    return gitlab_get(
        f"groups/{encoded_group_id}/variables/{encoded_variable_name}",
        allow_404=True
    )


def run_command(command, allow_error=False):
    result = subprocess.run(
        command,
        text=True,
        capture_output=True
    )

    if result.stdout:
        print(result.stdout.strip())

    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())

        if not allow_error:
            raise RuntimeError(
                "Error ejecutando comando: " + " ".join(command)
            )

    return result


def find_leaf_groups(root_group):
    queue = deque()
    visited_groups = set()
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
            print(f"Este grupo tiene {len(subgroups)} subgrupo(s). Bajando al siguiente nivel.")

            for subgroup in subgroups:
                subgroup_id = safe_string(subgroup.get("id"))
                subgroup_name = safe_string(subgroup.get("name"))
                subgroup_path = safe_string(subgroup.get("full_path"))

                print(f"Subgrupo detectado: {subgroup_path}")

                queue.append({
                    "id": subgroup_id,
                    "name": subgroup_name,
                    "full_path": subgroup_path,
                })

            continue

        print("Grupo hoja detectado")
        print(f"Grupo hoja: {group_path}")

        leaf_groups.append(current_group)

    return leaf_groups, visited_groups


def validate_json_value(raw_value, group_path):
    if raw_value is None or str(raw_value).strip() == "":
        print(f"La variable {GROUP_VARIABLE_NAME} esta vacia en grupo: {group_path}")
        return None, "Variable vacia"

    try:
        parsed_json = json.loads(raw_value)
        return parsed_json, "JSON valido"

    except json.JSONDecodeError as error:
        print(f"ERROR: La variable {GROUP_VARIABLE_NAME} no es JSON valido en grupo: {group_path}")
        print(f"Detalle: {str(error)}")
        return None, "JSON invalido"


def build_config_path_for_group(group):
    group_name = safe_string(group.get("name"))
    folder_name = safe_folder_name(group_name)

    group_dir = os.path.join(CONFIG_CICD_DIR, folder_name)
    config_file = os.path.join(group_dir, f"{GROUP_VARIABLE_NAME}.json")

    return group_dir, config_file


def save_group_config_if_needed(group):
    group_id = safe_string(group.get("id"))
    group_name = safe_string(group.get("name"))
    group_path = safe_string(group.get("full_path"))

    group_dir, config_file = build_config_path_for_group(group)

    print("")
    print("Buscando CONFIG_CICD")
    print(f"Grupo: {group_name}")
    print(f"Path: {group_path}")

    variable = get_group_variable(group_id, GROUP_VARIABLE_NAME)

    if variable is None:
        print(f"No existe variable {GROUP_VARIABLE_NAME} en grupo hoja: {group_path}")
        return {
            "group_id": group_id,
            "group_name": group_name,
            "group_path": group_path,
            "found": False,
            "changed": False,
            "path": config_file,
            "message": "Variable no encontrada"
        }

    raw_value = variable.get("value", "")
    parsed_json, validation_message = validate_json_value(raw_value, group_path)

    if parsed_json is None:
        invalid_dir = group_dir
        invalid_file = os.path.join(invalid_dir, f"{GROUP_VARIABLE_NAME}.invalid.txt")

        os.makedirs(invalid_dir, exist_ok=True)

        with open(invalid_file, "w", encoding="utf-8") as file:
            file.write(str(raw_value))

        print(f"Se guardo respaldo invalido en: {invalid_file}")

        return {
            "group_id": group_id,
            "group_name": group_name,
            "group_path": group_path,
            "found": True,
            "changed": True,
            "path": invalid_file,
            "message": validation_message
        }

    new_content = json.dumps(
        parsed_json,
        indent=2,
        ensure_ascii=False,
        sort_keys=True
    ) + "\n"

    os.makedirs(group_dir, exist_ok=True)

    if os.path.exists(config_file):
        with open(config_file, "r", encoding="utf-8") as file:
            current_content = file.read()

        if current_content == new_content:
            print(f"Sin cambios: {config_file}")

            return {
                "group_id": group_id,
                "group_name": group_name,
                "group_path": group_path,
                "found": True,
                "changed": False,
                "path": config_file,
                "message": "Sin cambios"
            }

    with open(config_file, "w", encoding="utf-8") as file:
        file.write(new_content)

    print(f"CONFIG_CICD actualizado: {config_file}")

    return {
        "group_id": group_id,
        "group_name": group_name,
        "group_path": group_path,
        "found": True,
        "changed": True,
        "path": config_file,
        "message": "Archivo creado o actualizado"
    }


def configure_git_remote():
    if not CI_SERVER_HOST:
        print("CI_SERVER_HOST no existe. No se modificara el remote de git.")
        return

    if not CI_PROJECT_PATH:
        print("CI_PROJECT_PATH no existe. No se modificara el remote de git.")
        return

    encoded_token = urllib.parse.quote(ACCESS_TOKEN, safe="")
    encoded_project_path = urllib.parse.quote(CI_PROJECT_PATH, safe="/")

    remote_url = (
        f"https://oauth2:{encoded_token}@"
        f"{CI_SERVER_HOST}/"
        f"{encoded_project_path}.git"
    )

    print("Configurando remote origin con token.")
    run_command(["git", "remote", "set-url", "origin", remote_url])


def commit_and_push_if_needed():
    print("")
    print("====================================")
    print("Validando cambios para commit")
    print("====================================")

    run_command(["git", "config", "user.name", GIT_USER_NAME])
    run_command(["git", "config", "user.email", GIT_USER_EMAIL])

    status = run_command(
        ["git", "status", "--porcelain", "--", CONFIG_CICD_DIR],
        allow_error=False
    )

    if not status.stdout.strip():
        print(f"No hay cambios en {CONFIG_CICD_DIR}. No se genera commit.")
        return False

    print("Cambios detectados:")
    print(status.stdout.strip())

    if DRY_RUN:
        print("DRY_RUN=true. No se hara commit ni push.")
        return True

    configure_git_remote()

    run_command(["git", "add", CONFIG_CICD_DIR])

    commit_message = f"Actualiza {GROUP_VARIABLE_NAME} de grupos hoja [skip ci]"

    commit_result = run_command(
        ["git", "commit", "-m", commit_message],
        allow_error=True
    )

    if commit_result.returncode != 0:
        print("No se pudo crear commit. Puede que no existan cambios reales.")
        return False

    branch = CI_COMMIT_REF_NAME

    if not branch:
        branch = "main"

    print(f"Enviando cambios a rama: {branch}")
    run_command(["git", "push", "origin", f"HEAD:{branch}"])

    print("Commit enviado correctamente.")
    return True


def print_leaf_project_summary(leaf_groups):
    """
    No imprime todos los proyectos.
    Solo imprime un resumen por grupo hoja.
    """
    print("")
    print("====================================")
    print("Resumen de proyectos por grupo hoja")
    print("====================================")

    total_projects = 0

    for group in leaf_groups:
        group_id = safe_string(group.get("id"))
        group_path = safe_string(group.get("full_path"))

        projects = get_direct_projects(group_id)
        count = len(projects)
        total_projects += count

        print(f"{group_path}: {count} proyecto(s) directos")

    print(f"Total proyectos directos en grupos hoja: {total_projects}")


def main():
    validate_env()

    print("====================================")
    print("Sincronizando CONFIG_CICD de grupos hoja")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"GROUP_ID_SEARCH={GROUP_ID_SEARCH}")
    print(f"GROUP_VARIABLE_NAME={GROUP_VARIABLE_NAME}")
    print(f"CONFIG_CICD_DIR={CONFIG_CICD_DIR}")

    root_group = get_group(GROUP_ID_SEARCH)

    root_group_id = safe_string(root_group.get("id"))
    root_group_name = safe_string(root_group.get("name"))
    root_group_path = safe_string(root_group.get("full_path"))

    print("")
    print("Grupo raiz detectado")
    print(f"ID: {root_group_id}")
    print(f"Nombre: {root_group_name}")
    print(f"Path: {root_group_path}")

    leaf_groups, visited_groups = find_leaf_groups(root_group)

    print("")
    print("====================================")
    print("Grupos hoja encontrados")
    print("====================================")
    print(f"Grupos revisados: {len(visited_groups)}")
    print(f"Grupos hoja: {len(leaf_groups)}")

    # Esto solo imprime resumen por grupo, no imprime todos los proyectos.
    print_leaf_project_summary(leaf_groups)

    results = []

    for group in leaf_groups:
        result = save_group_config_if_needed(group)
        results.append(result)

    print("")
    print("====================================")
    print("Resumen CONFIG_CICD")
    print("====================================")

    found_count = 0
    changed_count = 0
    missing_count = 0

    for result in results:
        if result["found"]:
            found_count += 1
        else:
            missing_count += 1

        if result["changed"]:
            changed_count += 1

        print(
            f"{result['group_path']} | "
            f"found={result['found']} | "
            f"changed={result['changed']} | "
            f"path={result['path']} | "
            f"message={result['message']}"
        )

    print("")
    print(f"Variables encontradas: {found_count}")
    print(f"Variables no encontradas: {missing_count}")
    print(f"Archivos creados o actualizados: {changed_count}")

    commit_and_push_if_needed()


if __name__ == "__main__":
    main()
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

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

CONFIG_CICD_DIR = os.getenv("CONFIG_CICD_DIR", "config-cicds").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_datos_ejecucion").strip()

PROD_ENVIRONMENTS = {
    "produccion",
    "producción",
    "prod",
    "prd"
}

PROD_BRANCHES = {
    "main",
    "master",
    "prod",
    "produccion",
    "producción"
}


def log(message):
    print(message)


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def validate_env():
    if not ACCESS_TOKEN:
        fail("Falta ACCESS_TOKEN")

    if not CI_API_V4_URL:
        fail("Falta CI_API_V4_URL")

    if not GROUP_ID_SEARCH:
        fail("Falta GROUP_ID_SEARCH")

    if not DATA_PROJECT_ID:
        fail("Falta DATA_PROJECT_ID")

    if not DATA_PROJECT_BRANCH:
        fail("Falta DATA_PROJECT_BRANCH")

    if not CONFIG_CICD_DIR:
        fail("Falta CONFIG_CICD_DIR")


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
    items = []

    while True:
        params = dict(extra_params)
        params["per_page"] = 100
        params["page"] = page

        data = gitlab_get(path, params)

        if not isinstance(data, list):
            print("ERROR: La respuesta de GitLab no fue lista")
            print(json.dumps(data, indent=2, ensure_ascii=False))
            sys.exit(1)

        if not data:
            break

        items.extend(data)
        page += 1

    return items


def get_group(group_id_or_path):
    return gitlab_get(
        f"groups/{encode_gitlab_id(group_id_or_path)}"
    )


def get_subgroups(group_id):
    return gitlab_get_all_pages(
        f"groups/{encode_gitlab_id(group_id)}/subgroups",
        {
            "all_available": "true"
        }
    )


def get_direct_projects(group_id):
    return gitlab_get_all_pages(
        f"groups/{encode_gitlab_id(group_id)}/projects",
        {
            "include_subgroups": "false",
            "simple": "false"
        }
    )


def get_project(project_id):
    return gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}"
    )


def get_project_pipelines(project_id, ref=None):
    params = {
        "per_page": 1
    }

    if ref:
        params["ref"] = ref

    return gitlab_get_all_pages(
        f"projects/{encode_gitlab_id(project_id)}/pipelines",
        params
    )


def get_pipeline_jobs(project_id, pipeline_id):
    return gitlab_get_all_pages(
        f"projects/{encode_gitlab_id(project_id)}/pipelines/{pipeline_id}/jobs"
    )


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


def clone_datos_orquestador():
    project = get_project(DATA_PROJECT_ID)

    project_name = safe_string(project.get("name"))
    project_path = safe_string(project.get("path_with_namespace"))
    http_url_to_repo = safe_string(project.get("http_url_to_repo"))

    print("")
    print("====================================")
    print("Clonando datos_orquestador")
    print("====================================")
    print(f"ID: {DATA_PROJECT_ID}")
    print(f"Nombre: {project_name}")
    print(f"Path: {project_path}")
    print(f"Rama: {DATA_PROJECT_BRANCH}")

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


def find_leaf_groups(root_group):
    queue = deque()
    visited = set()
    leaf_groups = []

    queue.append(
        {
            "id": safe_string(root_group.get("id")),
            "name": safe_string(root_group.get("name")),
            "full_path": safe_string(root_group.get("full_path"))
        }
    )

    while queue:
        group = queue.popleft()

        group_id = safe_string(group.get("id"))
        group_path = safe_string(group.get("full_path"))

        if not group_id:
            continue

        if group_id in visited:
            continue

        visited.add(group_id)

        subgroups = get_subgroups(group_id)

        if subgroups:
            print(f"[GRUPO] {group_path} -> {len(subgroups)} subgrupo(s)")

            for subgroup in subgroups:
                queue.append(
                    {
                        "id": safe_string(subgroup.get("id")),
                        "name": safe_string(subgroup.get("name")),
                        "full_path": safe_string(subgroup.get("full_path"))
                    }
                )
        else:
            print(f"[HOJA] {group_path}")
            leaf_groups.append(group)

    return leaf_groups, visited


def load_config_cicd_for_group(group):
    group_name = safe_string(group.get("name"))
    folder_name = sanitize_folder_name(group_name)

    config_path = os.path.join(
        CLONE_DIR,
        CONFIG_CICD_DIR,
        folder_name,
        "CONFIG_CICD.json"
    )

    if not os.path.exists(config_path):
        print(f"[SIN CONFIG_CICD] {config_path}")
        return None

    try:
        with open(config_path, "r", encoding="utf-8") as file:
            return json.load(file)

    except Exception as error:
        print(f"[JSON INVALIDO] {config_path}")
        print(str(error))
        return None


def load_config_cicd_for_project(project):
    project_name = safe_string(project.get("name"))
    folder_name = sanitize_folder_name(project_name)

    config_path = os.path.join(
        CLONE_DIR,
        CONFIG_CICD_DIR,
        folder_name,
        "CONFIG_CICD.json"
    )

    if not os.path.exists(config_path):
        print(f"[SIN CONFIG_CICD PROYECTO] {config_path}")
        return None

    try:
        with open(config_path, "r", encoding="utf-8") as file:
            return json.load(file)

    except Exception as error:
        print(f"[JSON INVALIDO PROYECTO] {config_path}")
        print(str(error))
        return None


def is_main_entry(entry):
    environment = safe_string(entry.get("environment")).lower()
    branch = safe_string(entry.get("branch")).lower()

    if environment in PROD_ENVIRONMENTS:
        return True

    if branch in PROD_BRANCHES:
        return True

    return False


def get_latest_pipeline_url(project_id, branch_name):
    branch_name = safe_string(branch_name)

    if not branch_name:
        return ""

    if "*" in branch_name:
        return ""

    pipelines = get_project_pipelines(project_id, ref=branch_name)

    if not pipelines:
        return ""

    return safe_string(pipelines[0].get("web_url"))


def get_latest_pipeline_with_jobs(project_id, branch_name):
    branch_name = safe_string(branch_name)

    result = {
        "pipeline_id": "",
        "pipeline_status": "",
        "pipeline_url": "",
        "jobs": []
    }

    if not branch_name:
        return result

    pipelines = get_project_pipelines(project_id, ref=branch_name)

    if not pipelines:
        return result

    pipeline = pipelines[0]

    result["pipeline_id"] = safe_string(pipeline.get("id"))
    result["pipeline_status"] = safe_string(pipeline.get("status"))
    result["pipeline_url"] = safe_string(pipeline.get("web_url"))

    if result["pipeline_id"]:
        result["jobs"] = get_pipeline_jobs(project_id, result["pipeline_id"])

    return result


def find_job_by_name(jobs, job_name):
    expected = safe_string(job_name)

    for job in jobs:
        current = safe_string(job.get("name"))

        if current == expected:
            return job

    return None


def is_job_success(job):
    if not job:
        return False

    return safe_string(job.get("status")) == "success"


def cluster_is_sala_b(cluster_name):
    cluster_name = safe_string(cluster_name).lower()

    return "prdsb" in cluster_name


def build_prev_releases(project_id, cd_entries):
    releases = []

    for entry in cd_entries:
        if is_main_entry(entry):
            continue

        environment = safe_string(entry.get("environment"))
        branch = safe_string(entry.get("branch"))

        path_last_pipeline = get_latest_pipeline_url(
            project_id,
            branch
        )

        releases.append(
            {
                "environment": environment,
                "branch": branch,
                "path_last_pipeline": path_last_pipeline
            }
        )

    return releases


def build_main_clusters(project_id, cd_entries):
    sala_a_clusters = []
    sala_b_clusters = []

    sala_a_status_values = []
    sala_b_status_values = []

    for entry in cd_entries:
        if not is_main_entry(entry):
            continue

        branch = safe_string(entry.get("branch"))

        pipeline_info = get_latest_pipeline_with_jobs(
            project_id,
            branch
        )

        clusters = entry.get("clusters", [])

        if not isinstance(clusters, list):
            clusters = []

        for cluster in clusters:
            cluster_name = safe_string(cluster.get("name"))
            name_job = f"deploy-{cluster_name}"

            deploy_job = find_job_by_name(
                pipeline_info["jobs"],
                name_job
            )

            job_ok = is_job_success(deploy_job)

            cluster_item = {
                "name": cluster_name,
                "branch": branch,
                "path_last_pipeline": pipeline_info["pipeline_url"],
                "name_job": name_job
            }

            if cluster_is_sala_b(cluster_name):
                sala_b_clusters.append(cluster_item)
                sala_b_status_values.append(job_ok)
            else:
                sala_a_clusters.append(cluster_item)
                sala_a_status_values.append(job_ok)

    sala_a_status = (
        "true"
        if sala_a_status_values and all(sala_a_status_values)
        else "false"
    )

    sala_b_status = (
        "true"
        if sala_b_status_values and all(sala_b_status_values)
        else "false"
    )

    return {
        "sala_a_clusters": sala_a_clusters,
        "sala_a_status": sala_a_status,
        "sala_b_clusters": sala_b_clusters,
        "sala_b_status": sala_b_status
    }

def add_project_to_datos(
    project,
    cd_entries,
    prev_enviroments,
    main_projects,
    main_sala_a,
    main_sala_b,
    processed_project_ids
):
    project_id_raw = project.get("id")
    project_id = safe_string(project_id_raw)
    project_name = safe_string(project.get("name"))
    project_path = safe_string(project.get("path_with_namespace"))

    if not project_id:
        return False

    if project_id in processed_project_ids:
        print(f"[SKIP DUPLICADO] Proyecto ya procesado: {project_name} ({project_id})")
        return False

    processed_project_ids.add(project_id)

    print(f"Procesando proyecto: {project_name} ({project_id})")

    try:
        project_id_json = int(project_id)
    except ValueError:
        project_id_json = project_id

    main_projects.append(
        {
            "name": project_name,
            "path": project_path,
            "id": project_id_json
        }
    )

    releases = build_prev_releases(
        project_id,
        cd_entries
    )

    if releases:
        prev_enviroments.append(
            {
                "name": project_name,
                "id": project_id_json,
                "path": project_path,
                "releases": releases
            }
        )

    main_info = build_main_clusters(
        project_id,
        cd_entries
    )

    if main_info["sala_a_clusters"]:
        main_sala_a.append(
            {
                "name": project_name,
                "path": project_path,
                "id": project_id_json,
                "status": main_info["sala_a_status"],
                "clusters": main_info["sala_a_clusters"]
            }
        )

    if main_info["sala_b_clusters"]:
        main_sala_b.append(
            {
                "name": project_name,
                "path": project_path,
                "id": project_id_json,
                "status": main_info["sala_b_status"],
                "clusters": main_info["sala_b_clusters"]
            }
        )

    return True
def build_datos_ejecucion():
    root_group = get_group(GROUP_ID_SEARCH)
    leaf_groups, visited_groups = find_leaf_groups(root_group)

    prev_enviroments = []

    main_projects = []
    main_sala_a = []
    main_sala_b = []

    config_cicd_leidos = 0
    proyectos_revisados = 0

    processed_project_ids = set()

    # ==================================================
    # 1. Procesar CONFIG_CICD de grupos hoja
    # ==================================================
    for group in leaf_groups:
        group_id = safe_string(group.get("id"))
        group_path = safe_string(group.get("full_path"))

        config = load_config_cicd_for_group(group)

        if not config:
            continue

        cd_entries = config.get("cd", [])

        if not isinstance(cd_entries, list):
            print(f"[CONFIG SIN CD LIST] {group_path}")
            continue

        config_cicd_leidos += 1

        projects = get_direct_projects(group_id)

        print("")
        print("====================================")
        print(f"Procesando grupo hoja: {group_path}")
        print(f"Proyectos directos: {len(projects)}")
        print("====================================")

        for project in projects:
            added = add_project_to_datos(
                project,
                cd_entries,
                prev_enviroments,
                main_projects,
                main_sala_a,
                main_sala_b,
                processed_project_ids
            )

            if added:
                proyectos_revisados += 1

    # ==================================================
    # 2. Procesar CONFIG_CICD de proyectos directos del grupo raiz
    # ==================================================
    root_projects = get_direct_projects(GROUP_ID_SEARCH)

    print("")
    print("====================================")
    print("Procesando proyectos directos del grupo raiz")
    print("====================================")
    print(f"Proyectos directos encontrados: {len(root_projects)}")

    for project in root_projects:
        project_id = safe_string(project.get("id"))
        project_name = safe_string(project.get("name"))
        project_path = safe_string(project.get("path_with_namespace"))

        config = load_config_cicd_for_project(project)

        if not config:
            continue

        cd_entries = config.get("cd", [])

        if not isinstance(cd_entries, list):
            print(f"[CONFIG SIN CD LIST PROYECTO] {project_path}")
            continue

        print("")
        print("====================================")
        print("Procesando CONFIG_CICD de proyecto directo")
        print(f"Proyecto: {project_name}")
        print(f"ID: {project_id}")
        print(f"Path: {project_path}")
        print("====================================")

        config_cicd_leidos += 1

        added = add_project_to_datos(
            project,
            cd_entries,
            prev_enviroments,
            main_projects,
            main_sala_a,
            main_sala_b,
            processed_project_ids
        )

        if added:
            proyectos_revisados += 1

    datos_ejecucion = {
        "metadata": {
            "group_id_search": GROUP_ID_SEARCH,
            "data_project_id": DATA_PROJECT_ID,
            "grupos_revisados": len(visited_groups),
            "grupos_hoja": len(leaf_groups),
            "config_cicd_leidos": config_cicd_leidos,
            "proyectos_revisados": proyectos_revisados
        },
        "prev_enviroments": prev_enviroments,
        "main": {
            "projects": main_projects,
            "sala_a": main_sala_a,
            "sala_b": main_sala_b
        }
    }

    return datos_ejecucion
def write_datos_ejecucion_file(datos):
    output_dir = os.path.join(
        CLONE_DIR,
        DATOS_EJECUCION_DIR
    )

    output_file = os.path.join(
        output_dir,
        DATOS_EJECUCION_FILE
    )

    if os.path.exists(output_dir):
        shutil.rmtree(output_dir)

    os.makedirs(output_dir, exist_ok=True)

    with open(output_file, "w", encoding="utf-8") as file:
        json.dump(
            datos,
            file,
            indent=2,
            ensure_ascii=False
        )
        file.write("\n")

    print("")
    print("====================================")
    print("Archivo generado")
    print("====================================")
    print(output_file)


def commit_and_push_datos_ejecucion():
    print("")
    print("====================================")
    print("Validando cambios datos_ejecucion")
    print("====================================")

    run_command(
        ["git", "config", "user.name", GIT_USER_NAME],
        cwd=CLONE_DIR
    )

    run_command(
        ["git", "config", "user.email", GIT_USER_EMAIL],
        cwd=CLONE_DIR
    )

    run_command(
        ["git", "config", "http.sslVerify", "false"],
        cwd=CLONE_DIR
    )

    run_command(
        ["git", "add", DATOS_EJECUCION_DIR],
        cwd=CLONE_DIR
    )

    status = run_command(
        ["git", "status", "--porcelain", "--", DATOS_EJECUCION_DIR],
        cwd=CLONE_DIR
    )

    if not status.stdout.strip():
        print("No hay cambios en datos_ejecucion. No se genera commit.")
        return False

    print("Cambios detectados:")
    print(status.stdout.strip())

    run_command(
        [
            "git",
            "commit",
            "-m",
            "Actualiza datos_ejecucion [skip ci]"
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

    print("Commit enviado correctamente.")
    return True


def main():
    validate_env()

    print("====================================")
    print("Generando datos_ejecucion")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"GROUP_ID_SEARCH={GROUP_ID_SEARCH}")
    print(f"DATA_PROJECT_ID={DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH={DATA_PROJECT_BRANCH}")
    print(f"CONFIG_CICD_DIR={CONFIG_CICD_DIR}")
    print(f"DATOS_EJECUCION_DIR={DATOS_EJECUCION_DIR}")
    print(f"DATOS_EJECUCION_FILE={DATOS_EJECUCION_FILE}")

    clone_datos_orquestador()

    datos = build_datos_ejecucion()

    write_datos_ejecucion_file(datos)

    print("")
    print("====================================")
    print("Resumen")
    print("====================================")
    print(f"prev_enviroments: {len(datos['prev_enviroments'])}")
    print(f"main.projects: {len(datos['main']['projects'])}")
    print(f"main.sala_a: {len(datos['main']['sala_a'])}")
    print(f"main.sala_b: {len(datos['main']['sala_b'])}")
    print(f"proyectos_revisados: {datos['metadata']['proyectos_revisados']}")

    commit_and_push_datos_ejecucion()


if __name__ == "__main__":
    main()
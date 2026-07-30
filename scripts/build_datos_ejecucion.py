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

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_ejecucion").strip()

PROD_ENV_NAMES = {"produccion", "producción", "prod", "prd"}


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
    return gitlab_get(f"groups/{encode_gitlab_id(group_id_or_path)}")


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
    return gitlab_get(f"projects/{encode_gitlab_id(project_id)}")


def get_project_pipelines(project_id, ref=None, per_page=1):
    params = {
        "per_page": per_page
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


def get_project_branches(project_id, search_text):
    return gitlab_get_all_pages(
        f"projects/{encode_gitlab_id(project_id)}/repository/branches",
        {
            "search": search_text
        }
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

    queue.append({
        "id": safe_string(root_group.get("id")),
        "name": safe_string(root_group.get("name")),
        "full_path": safe_string(root_group.get("full_path"))
    })

    while queue:
        group = queue.popleft()

        group_id = safe_string(group.get("id"))

        if not group_id:
            continue

        if group_id in visited:
            continue

        visited.add(group_id)

        group_path = safe_string(group.get("full_path"))

        subgroups = get_subgroups(group_id)

        if subgroups:
            print(f"[GRUPO] {group_path} -> {len(subgroups)} subgrupo(s)")

            for subgroup in subgroups:
                queue.append({
                    "id": safe_string(subgroup.get("id")),
                    "name": safe_string(subgroup.get("name")),
                    "full_path": safe_string(subgroup.get("full_path"))
                })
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
        print(f"[SIN ARCHIVO] {config_path}")
        return None

    try:
        with open(config_path, "r", encoding="utf-8") as file:
            return json.load(file)

    except Exception as error:
        print(f"[JSON INVALIDO] {config_path}")
        print(str(error))
        return None


def is_production_entry(entry):
    environment = safe_string(entry.get("environment")).lower()
    branch = safe_string(entry.get("branch")).lower()

    if environment in PROD_ENV_NAMES:
        return True

    if branch in {"main", "master", "prod", "produccion", "producción"}:
        return True

    return False


def is_branch_pattern(branch):
    branch = safe_string(branch)

    if not branch:
        return False

    return branch.endswith("-") or "*" in branch


def expand_branch_refs(project_id, branch_value):
    branch_value = safe_string(branch_value)

    if not branch_value:
        return []

    if "*" in branch_value:
        search_text = branch_value.replace("*", "")
        branches = get_project_branches(project_id, search_text)

        return [
            safe_string(branch.get("name"))
            for branch in branches
            if safe_string(branch.get("name"))
        ]

    if branch_value.endswith("-"):
        branches = get_project_branches(project_id, branch_value)

        return [
            safe_string(branch.get("name"))
            for branch in branches
            if safe_string(branch.get("name")).startswith(branch_value)
        ]

    return [branch_value]


def get_latest_pipeline_info(project_id, branch_name):
    pipelines = get_project_pipelines(project_id, ref=branch_name, per_page=1)

    if not pipelines:
        return {
            "exists": False,
            "id": "",
            "status": "false",
            "pipeline_status": "",
            "path_last_pipeline": ""
        }

    pipeline = pipelines[0]
    pipeline_status = safe_string(pipeline.get("status"))
    web_url = safe_string(pipeline.get("web_url"))

    return {
        "exists": True,
        "id": safe_string(pipeline.get("id")),
        "status": "true" if pipeline_status == "success" else "false",
        "pipeline_status": pipeline_status,
        "path_last_pipeline": web_url
    }


def find_job_by_name(jobs, job_name):
    expected = safe_string(job_name)

    for job in jobs:
        current_name = safe_string(job.get("name"))

        if current_name == expected:
            return job

    return None


def job_to_status_and_url(job):
    if not job:
        return {
            "exists": False,
            "status": "false",
            "job_status": "",
            "path": ""
        }

    job_status = safe_string(job.get("status"))

    return {
        "exists": True,
        "status": "true" if job_status == "success" else "false",
        "job_status": job_status,
        "path": safe_string(job.get("web_url"))
    }


def cluster_is_sala_b(cluster):
    cluster_name = safe_string(cluster.get("name")).lower()

    if "prdsb" in cluster_name:
        return True

    return False


def build_non_prod_execution(project, project_id, config_entries):
    project_name = safe_string(project.get("name"))
    project_path = safe_string(project.get("path_with_namespace"))

    executions = []

    for entry in config_entries:
        if is_production_entry(entry):
            continue

        branch_value = safe_string(entry.get("branch"))
        environment = safe_string(entry.get("environment"))
        ci = safe_string(entry.get("ci"))

        branch_refs = expand_branch_refs(project_id, branch_value)

        if not branch_refs:
            executions.append({
                "environment": environment,
                "ci": ci,
                "branch": branch_value,
                "path_last_pipeline": "",
                "status": "false",
                "pipeline_status": "",
                "message": "No se encontro branch para el patron"
            })
            continue

        for branch_name in branch_refs:
            pipeline_info = get_latest_pipeline_info(project_id, branch_name)

            executions.append({
                "environment": environment,
                "ci": ci,
                "branch": branch_name,
                "path_last_pipeline": pipeline_info["path_last_pipeline"],
                "status": pipeline_info["status"],
                "pipeline_status": pipeline_info["pipeline_status"]
            })

    if not executions:
        return None

    return {
        "name": project_name,
        "path": project_path,
        "ejecuciones": executions
    }


def build_prod_execution(project, project_id, config_entries):
    project_name = safe_string(project.get("name"))
    project_path = safe_string(project.get("path_with_namespace"))

    prod_entries = [
        entry
        for entry in config_entries
        if is_production_entry(entry)
    ]

    if not prod_entries:
        return None

    result_by_sala = {
        "sala_a": {
            "name": project_name,
            "path": project_path,
            "status": "false",
            "excluido": "true",
            "clusters": []
        },
        "sala_b": {
            "name": project_name,
            "path": project_path,
            "status": "false",
            "excluido": "true",
            "clusters": []
        }
    }

    any_success_sala_a = False
    any_success_sala_b = False
    any_cluster_sala_a = False
    any_cluster_sala_b = False

    for entry in prod_entries:
        branch_value = safe_string(entry.get("branch"))
        clusters = entry.get("clusters", [])

        if not isinstance(clusters, list):
            clusters = []

        pipeline_info = get_latest_pipeline_info(project_id, branch_value)
        jobs = []

        if pipeline_info["exists"] and pipeline_info["id"]:
            jobs = get_pipeline_jobs(project_id, pipeline_info["id"])

        push_job = find_job_by_name(jobs, "push-image")
        push_job_info = job_to_status_and_url(push_job)

        for cluster in clusters:
            cluster_name = safe_string(cluster.get("name"))

            deploy_job_name = f"deploy-{cluster_name}"
            deploy_job = find_job_by_name(jobs, deploy_job_name)
            deploy_job_info = job_to_status_and_url(deploy_job)

            cluster_status = (
                push_job_info["status"] == "true"
                and deploy_job_info["status"] == "true"
            )

            cluster_item = {
                "name": cluster_name,
                "branch": branch_value,
                "path_last_pipeline": pipeline_info["path_last_pipeline"],
                "pipeline_status": pipeline_info["pipeline_status"],
                "path_job_push_image": push_job_info["path"],
                "status_job_push_image": push_job_info["status"],
                "job_status_push_image": push_job_info["job_status"],
                "path_job_deploy": deploy_job_info["path"],
                "status_job_deploy": deploy_job_info["status"],
                "job_status_deploy": deploy_job_info["job_status"],
                "status": "true" if cluster_status else "false"
            }

            if cluster_is_sala_b(cluster):
                any_cluster_sala_b = True
                result_by_sala["sala_b"]["clusters"].append(cluster_item)

                if cluster_status:
                    any_success_sala_b = True
            else:
                any_cluster_sala_a = True
                result_by_sala["sala_a"]["clusters"].append(cluster_item)

                if cluster_status:
                    any_success_sala_a = True

    output = {
        "sala_a": None,
        "sala_b": None
    }

    if any_cluster_sala_a:
        result_by_sala["sala_a"]["excluido"] = "false"
        result_by_sala["sala_a"]["status"] = "true" if any_success_sala_a else "false"
        output["sala_a"] = result_by_sala["sala_a"]

    if any_cluster_sala_b:
        result_by_sala["sala_b"]["excluido"] = "false"
        result_by_sala["sala_b"]["status"] = "true" if any_success_sala_b else "false"
        output["sala_b"] = result_by_sala["sala_b"]

    return output


def build_datos_ejecucion():
    root_group = get_group(GROUP_ID_SEARCH)
    leaf_groups, visited_groups = find_leaf_groups(root_group)

    datos_no_prod = []
    datos_prod_sala_a = []
    datos_prod_sala_b = []

    total_projects = 0
    total_config_files = 0

    for group in leaf_groups:
        group_id = safe_string(group.get("id"))
        group_name = safe_string(group.get("name"))
        group_path = safe_string(group.get("full_path"))

        config = load_config_cicd_for_group(group)

        if not config:
            continue

        cd_entries = config.get("cd", [])

        if not isinstance(cd_entries, list):
            print(f"[CONFIG SIN CD LIST] {group_path}")
            continue

        total_config_files += 1

        projects = get_direct_projects(group_id)

        print("")
        print("====================================")
        print(f"Procesando grupo hoja: {group_path}")
        print(f"Proyectos directos: {len(projects)}")
        print("====================================")

        for project in projects:
            total_projects += 1

            project_id = safe_string(project.get("id"))
            project_name = safe_string(project.get("name"))

            print(f"Procesando proyecto: {project_name} ({project_id})")

            non_prod_item = build_non_prod_execution(
                project,
                project_id,
                cd_entries
            )

            if non_prod_item:
                non_prod_item["grupo"] = {
                    "id": group_id,
                    "name": group_name,
                    "path": group_path
                }
                datos_no_prod.append(non_prod_item)

            prod_item = build_prod_execution(
                project,
                project_id,
                cd_entries
            )

            if prod_item:
                if prod_item.get("sala_a"):
                    prod_item["sala_a"]["grupo"] = {
                        "id": group_id,
                        "name": group_name,
                        "path": group_path
                    }
                    datos_prod_sala_a.append(prod_item["sala_a"])

                if prod_item.get("sala_b"):
                    prod_item["sala_b"]["grupo"] = {
                        "id": group_id,
                        "name": group_name,
                        "path": group_path
                    }
                    datos_prod_sala_b.append(prod_item["sala_b"])

    datos_ejecucion = {
        "metadata": {
            "group_id_search": GROUP_ID_SEARCH,
            "data_project_id": DATA_PROJECT_ID,
            "data_project_branch": DATA_PROJECT_BRANCH,
            "config_cicd_dir": CONFIG_CICD_DIR,
            "datos_ejecucion_dir": DATOS_EJECUCION_DIR,
            "datos_ejecucion_file": DATOS_EJECUCION_FILE,
            "grupos_revisados": len(visited_groups),
            "grupos_hoja": len(leaf_groups),
            "config_cicd_leidos": total_config_files,
            "proyectos_revisados": total_projects
        },
        "cualquier_branch_excepto_prod": datos_no_prod,
        "produccion": {
            "sala_a": datos_prod_sala_a,
            "sala_b": datos_prod_sala_b
        }
    }

    return datos_ejecucion


def write_datos_ejecucion_file(datos):
    output_dir = os.path.join(CLONE_DIR, DATOS_EJECUCION_DIR)
    output_file = os.path.join(output_dir, DATOS_EJECUCION_FILE)

    if os.path.exists(output_dir):
        shutil.rmtree(output_dir)

    os.makedirs(output_dir, exist_ok=True)

    with open(output_file, "w", encoding="utf-8") as file:
        json.dump(
            datos,
            file,
            indent=2,
            ensure_ascii=False,
            sort_keys=False
        )
        file.write("\n")

    print("")
    print("====================================")
    print("Archivo datos_ejecucion generado")
    print("====================================")
    print(output_file)


def commit_and_push_datos_ejecucion():
    print("")
    print("====================================")
    print("Validando cambios datos_ejecucion")
    print("====================================")

    run_command(["git", "config", "user.name", GIT_USER_NAME], cwd=CLONE_DIR)
    run_command(["git", "config", "user.email", GIT_USER_EMAIL], cwd=CLONE_DIR)
    run_command(["git", "config", "http.sslVerify", "false"], cwd=CLONE_DIR)

    run_command(["git", "add", DATOS_EJECUCION_DIR], cwd=CLONE_DIR)

    status = run_command(
        ["git", "status", "--porcelain", "--", DATOS_EJECUCION_DIR],
        cwd=CLONE_DIR
    )

    if not status.stdout.strip():
        print("No hay cambios en datos_ejecucion. No se genera commit.")
        return False

    print("Cambios detectados:")
    print(status.stdout.strip())

    commit_message = "Actualiza datos_ejecucion [skip ci]"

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

    print("Commit de datos_ejecucion enviado correctamente.")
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
    print("Resumen datos_ejecucion")
    print("====================================")
    print(f"No produccion: {len(datos['cualquier_branch_excepto_prod'])}")
    print(f"Produccion sala_a: {len(datos['produccion']['sala_a'])}")
    print(f"Produccion sala_b: {len(datos['produccion']['sala_b'])}")
    print(f"Proyectos revisados: {datos['metadata']['proyectos_revisados']}")

    commit_and_push_datos_ejecucion()


if __name__ == "__main__":
    main()
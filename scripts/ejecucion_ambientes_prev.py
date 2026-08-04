#!/usr/bin/env python3

import json
import os
import ssl
import sys
import shutil
import subprocess
import urllib.parse
import urllib.request
import urllib.error


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_prev").strip()

SKIP_CI_COMMIT_MESSAGE = os.getenv(
    "SKIP_CI_COMMIT_MESSAGE",
    "Actualiza ejecucion ambientes previos [skip ci]"
).strip()


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def validate_env():
    if not ACCESS_TOKEN:
        fail("Falta ACCESS_TOKEN")

    if not CI_API_V4_URL:
        fail("Falta CI_API_V4_URL")

    if not DATA_PROJECT_ID:
        fail("Falta DATA_PROJECT_ID")

    if not DATA_PROJECT_BRANCH:
        fail("Falta DATA_PROJECT_BRANCH")


def safe_string(value):
    if value is None:
        return ""

    return str(value).replace("\n", " ").replace("\r", " ").strip()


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


def gitlab_request(method, path, params=None, data=None, allow_error=False):
    url = build_url(path, params)

    headers = {
        "PRIVATE-TOKEN": ACCESS_TOKEN
    }

    body = None

    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method=method
    )

    try:
        with urllib.request.urlopen(
            request,
            context=ssl._create_unverified_context()
        ) as response:
            raw = response.read().decode("utf-8")

            if not raw:
                return {}

            return json.loads(raw)

    except urllib.error.HTTPError as error:
        raw_error = error.read().decode("utf-8", errors="replace")

        print("")
        print("ERROR HTTP GitLab")
        print(f"METHOD: {method}")
        print(f"URL: {url}")
        print(f"STATUS: {error.code}")
        print(raw_error)

        if allow_error:
            return None

        sys.exit(1)

    except urllib.error.URLError as error:
        print("")
        print("ERROR conexion GitLab")
        print(f"METHOD: {method}")
        print(f"URL: {url}")
        print(str(error))

        if allow_error:
            return None

        sys.exit(1)

    except json.JSONDecodeError:
        print("")
        print("ERROR: GitLab no regreso JSON valido")
        print(f"METHOD: {method}")
        print(f"URL: {url}")

        if allow_error:
            return None

        sys.exit(1)


def gitlab_get(path, params=None, allow_error=False):
    return gitlab_request(
        "GET",
        path,
        params=params,
        allow_error=allow_error
    )


def gitlab_post(path, data=None, allow_error=False):
    return gitlab_request(
        "POST",
        path,
        data=data,
        allow_error=allow_error
    )


def gitlab_get_all_pages(path, extra_params=None):
    if extra_params is None:
        extra_params = {}

    page = 1
    items = []

    while True:
        params = dict(extra_params)
        params["per_page"] = 100
        params["page"] = page

        data = gitlab_get(path, params=params)

        if not isinstance(data, list):
            print("ERROR: La respuesta de GitLab no fue una lista")
            print(json.dumps(data, indent=2, ensure_ascii=False))
            sys.exit(1)

        if not data:
            break

        items.extend(data)
        page += 1

    return items


def get_project(project_id):
    return gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}"
    )


def get_project_branches(project_id, search_text):
    return gitlab_get_all_pages(
        f"projects/{encode_gitlab_id(project_id)}/repository/branches",
        {
            "search": search_text
        }
    )


def get_ft_branches(project_id, prefix):
    branches = get_project_branches(project_id, prefix)

    result = []

    for branch in branches:
        branch_name = safe_string(branch.get("name"))

        if branch_name.startswith(prefix):
            result.append(branch_name)

    result = sorted(set(result))

    return result


def trigger_project_pipeline(project_id, branch_name):
    project_id = safe_string(project_id)
    branch_name = safe_string(branch_name)

    if not project_id:
        print("Proyecto sin ID, se omite.")
        return ""

    if not branch_name:
        print(f"Proyecto {project_id} sin branch, se omite.")
        return ""

    print(f"Ejecutando pipeline proyecto={project_id} branch={branch_name}")

    response = gitlab_post(
        f"projects/{encode_gitlab_id(project_id)}/pipeline",
        data={
            "ref": branch_name
        },
        allow_error=True
    )

    if not response:
        print(f"No se pudo ejecutar pipeline proyecto={project_id} branch={branch_name}")
        return ""

    pipeline_url = safe_string(
    response.get("web_url")
    )

    pipeline_id = safe_string(
        response.get("id")
    )

    pipeline_status = safe_string(
        response.get("status")
    )
    print(f"Pipeline creado id={pipeline_id} status={pipeline_status} url={pipeline_url}")
    return {
        "pipeline_url": pipeline_url,
        "pipeline_id": pipeline_id,
        "status": pipeline_status
    }

   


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
        fail("El proyecto datos_orquestador no regreso http_url_to_repo")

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


def get_datos_ejecucion_path():
    return os.path.join(
        CLONE_DIR,
        DATOS_EJECUCION_DIR,
        DATOS_EJECUCION_FILE
    )


def load_datos_ejecucion():
    file_path = get_datos_ejecucion_path()

    if not os.path.exists(file_path):
        fail(f"No existe archivo datos_ejecucion: {file_path}")

    with open(file_path, "r", encoding="utf-8") as file:
        return json.load(file)


def save_datos_ejecucion(data):
    file_path = get_datos_ejecucion_path()

    with open(file_path, "w", encoding="utf-8") as file:
        json.dump(
            data,
            file,
            indent=2,
            ensure_ascii=False
        )
        file.write("\n")

    print("")
    print("datos_ejecucion actualizado:")
    print(file_path)


def is_ft_pattern(branch_name):
    branch_name = safe_string(branch_name)

    return branch_name.endswith("-")


def build_release_entry(
    environment,
    branch,
    path_last_pipeline,
    pipeline_id="",
    status=""
):
    return {
        "environment": safe_string(environment),
        "branch": safe_string(branch),
        "path_last_pipeline": safe_string(path_last_pipeline),
        "pipeline_id": safe_string(pipeline_id),
        "status": safe_string(status)
    }


def ejecutar_prev_enviroments(data):
    prev_enviroments = data.get("prev_enviroments", [])

    if not isinstance(prev_enviroments, list):
        fail("La propiedad prev_enviroments no es una lista")

    proyectos_procesados = 0
    releases_procesados = 0
    pipelines_ejecutados = 0
    ft_branches_encontradas = 0

    for project_item in prev_enviroments:
        project_id = safe_string(project_item.get("id"))
        project_name = safe_string(project_item.get("name"))
        project_path = safe_string(project_item.get("path"))

        releases = project_item.get("releases", [])

        if not isinstance(releases, list):
            print(f"Proyecto sin releases validos: {project_name}")
            continue

        print("")
        print("====================================")
        print("Procesando proyecto prev")
        print(f"Nombre: {project_name}")
        print(f"ID: {project_id}")
        print(f"Path: {project_path}")
        print("====================================")

        proyectos_procesados += 1
        new_releases = []

        for release in releases:
            environment = safe_string(release.get("environment"))
            branch = safe_string(release.get("branch"))

            if not branch:
                print(f"Release sin branch en proyecto {project_name}, se conserva vacio.")
                new_releases.append(
                    build_release_entry(
                        environment,
                        branch,
                        ""
                    )
                )
                continue

            releases_procesados += 1

            if is_ft_pattern(branch):
                print(f"Branch patron detectado: {branch}")
                ft_branches = get_ft_branches(project_id, branch)

                if not ft_branches:
                    print(f"No se encontraron ramas que empiecen con {branch} en {project_name}")

                    new_releases.append(
                        build_release_entry(
                            environment,
                            branch,
                            ""
                        )
                    )

                    continue

                ft_branches_encontradas += len(ft_branches)

                for ft_branch in ft_branches:
                    pipeline_info = trigger_project_pipeline(
                        project_id,
                        ft_branch
                    )

                    if pipeline_url:
                        pipelines_ejecutados += 1

                    new_releases.append(
                        build_release_entry(
                            environment,
                            branch,
                            pipeline_info["pipeline_url"],
                            pipeline_info["pipeline_id"],
                            pipeline_info["status"]
                        )
                    )

                continue

            pipeline_url = trigger_project_pipeline(
                project_id,
                branch
            )

            if pipeline_url:
                pipelines_ejecutados += 1

            new_releases.append(
                build_release_entry(
                    environment,
                    branch,
                    pipeline_url
                )
            )

        project_item["releases"] = new_releases

    metadata = data.get("metadata", {})

    if isinstance(metadata, dict):
        metadata["ejecucion_ambientes_prev"] = {
            "proyectos_procesados": proyectos_procesados,
            "releases_procesados": releases_procesados,
            "pipelines_ejecutados": pipelines_ejecutados,
            "ft_branches_encontradas": ft_branches_encontradas
        }

        data["metadata"] = metadata

    print("")
    print("====================================")
    print("Resumen ejecucion ambientes prev")
    print("====================================")
    print(f"Proyectos procesados: {proyectos_procesados}")
    print(f"Releases procesados: {releases_procesados}")
    print(f"FT branches encontradas: {ft_branches_encontradas}")
    print(f"Pipelines ejecutados: {pipelines_ejecutados}")

    return data


def commit_and_push():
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
        ["git", "add", os.path.join(DATOS_EJECUCION_DIR, DATOS_EJECUCION_FILE)],
        cwd=CLONE_DIR
    )

    status = run_command(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            os.path.join(DATOS_EJECUCION_DIR, DATOS_EJECUCION_FILE)
        ],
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
            SKIP_CI_COMMIT_MESSAGE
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
    print("Ejecucion ambientes previos")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"DATA_PROJECT_ID={DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH={DATA_PROJECT_BRANCH}")
    print(f"DATOS_EJECUCION_DIR={DATOS_EJECUCION_DIR}")
    print(f"DATOS_EJECUCION_FILE={DATOS_EJECUCION_FILE}")

    clone_datos_orquestador()

    data = load_datos_ejecucion()

    data = ejecutar_prev_enviroments(data)

    save_datos_ejecucion(data)

    commit_and_push()


if __name__ == "__main__":
    main()
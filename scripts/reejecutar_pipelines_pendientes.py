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

DATOS_EJECUCION_DIR = os.getenv(
    "DATOS_EJECUCION_DIR",
    "datos_ejecucion"
)

DATOS_EJECUCION_FILE = os.getenv(
    "DATOS_EJECUCION_FILE",
    "datos_ejecucion.json"
)

# Ruta del archivo de pendientes (incluye subcarpeta por rama)
# Ejemplo: pendientes/ft-luis-2/ejecuciones_pendientes.json
PENDIENTES_FILE = os.getenv(
    "PENDIENTES_FILE",
    "ejecuciones_pendientes.json"
)

GIT_USER_NAME = os.getenv(
    "GIT_USER_NAME",
    "GitLab CI Bot"
)

GIT_USER_EMAIL = os.getenv(
    "GIT_USER_EMAIL",
    "gitlab-ci@banorte.com"
)

CLONE_DIR = "_datos_orquestador_retry"


def fail(msg):
    print(msg)
    sys.exit(1)


def safe_string(value):
    if value is None:
        return ""

    return str(value).strip()


def encode_gitlab_id(value):

    value = safe_string(value)

    if value.isdigit():
        return value

    return urllib.parse.quote(value, safe="")


def gitlab_request(method, path, data=None, allow_error=False):

    url = f"{CI_API_V4_URL}/{path}"

    headers = {
        "PRIVATE-TOKEN": ACCESS_TOKEN
    }

    body = None

    if data:
        body = urllib.parse.urlencode(
            data
        ).encode("utf-8")

    request = urllib.request.Request(
        url,
        headers=headers,
        data=body,
        method=method
    )

    try:

        with urllib.request.urlopen(
            request,
            context=ssl._create_unverified_context()
        ) as response:

            raw = response.read().decode(
                "utf-8"
            )

            if raw:
                return json.loads(raw)

            return {}

    except urllib.error.HTTPError as e:

        error_text = e.read().decode(
            "utf-8",
            errors="replace"
        )

        if allow_error:
            return {
                "_error": True,
                "_message": error_text
            }

        raise


def gitlab_get(path):

    return gitlab_request(
        "GET",
        path
    )


def gitlab_post(path, data=None, allow_error=False):

    return gitlab_request(
        "POST",
        path,
        data=data,
        allow_error=allow_error
    )


def get_project(project_id):

    return gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}"
    )


def run_command(command, cwd=None):

    result = subprocess.run(
        command,
        cwd=cwd,
        text=True,
        capture_output=True
    )

    if result.stdout:
        print(result.stdout)

    if result.returncode != 0:

        if result.stderr:
            print(result.stderr)

        raise RuntimeError(
            "Error ejecutando comando"
        )

    return result


def build_authenticated_repo_url(
    http_url_to_repo
):

    parsed = urllib.parse.urlsplit(
        http_url_to_repo
    )

    token = urllib.parse.quote(
        ACCESS_TOKEN,
        safe=""
    )

    netloc = (
        f"oauth2:{token}@{parsed.netloc}"
    )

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

    project = get_project(
        DATA_PROJECT_ID
    )

    if os.path.exists(CLONE_DIR):
        shutil.rmtree(CLONE_DIR)

    repo_url = (
        build_authenticated_repo_url(
            project["http_url_to_repo"]
        )
    )

    run_command(
        [
            "git",
            "-c",
            "http.sslVerify=false",
            "clone",
            "--branch",
            DATA_PROJECT_BRANCH,
            repo_url,
            CLONE_DIR
        ]
    )


def load_json(path):

    with open(
        path,
        "r",
        encoding="utf-8"
    ) as file:

        return json.load(file)


def save_json(path, data):

    with open(
        path,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            data,
            file,
            indent=2,
            ensure_ascii=False
        )

        file.write("\n")


def trigger_pipeline(
    project_id,
    branch
):

    response = gitlab_post(
        f"projects/{project_id}/pipeline",
        {
            "ref": branch
        },
        allow_error=True
    )

    if response.get("_error"):

        return {
            "success": False,
            "pipeline_url": "",
            "status": "failed"
        }

    return {
        "success": True,
        "pipeline_url":
            safe_string(
                response.get(
                    "web_url"
                )
            ),
        "status":
            safe_string(
                response.get(
                    "status"
                )
            )
    }


def update_datos_ejecucion(
    datos,
    project_id,
    branch,
    pipeline_url
):

    prevs = datos.get(
        "prev_enviroments",
        []
    )

    for project in prevs:

        if (
            str(
                project.get("id")
            )
            !=
            str(project_id)
        ):
            continue

        releases = project.get(
            "releases",
            []
        )

        for release in releases:

            if (
                safe_string(
                    release.get("branch")
                )
                ==
                branch
            ):

                release[
                    "path_last_pipeline"
                ] = pipeline_url

                return True

    return False


def commit_and_push():

    run_command(
        [
            "git",
            "config",
            "user.name",
            GIT_USER_NAME
        ],
        cwd=CLONE_DIR
    )

    run_command(
        [
            "git",
            "config",
            "user.email",
            GIT_USER_EMAIL
        ],
        cwd=CLONE_DIR
    )
    datos_file = os.path.join(DATOS_EJECUCION_DIR, DATOS_EJECUCION_FILE)
    files_to_add = [datos_file, PENDIENTES_FILE]

    # Asegurar que el directorio del archivo de pendientes existe
    pendientes_dir = os.path.dirname(PENDIENTES_FILE)
    if pendientes_dir:
        os.makedirs(os.path.join(CLONE_DIR, pendientes_dir), exist_ok=True)
    run_command(["git", "add"] + files_to_add,cwd=CLONE_DIR)

    status = subprocess.run(
        [
            "git",
            "status",
            "--porcelain"
        ],
        cwd=CLONE_DIR,
        text=True,
        capture_output=True
    )

    if not status.stdout.strip():

        print(
            "No hay cambios"
        )

        return

    run_command(
        [
            "git",
            "commit",
            "-m",
            "Reejecucion pipelines pendientes [skip ci]"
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


def main():

    clone_datos_orquestador()

    datos_path = os.path.join(
        CLONE_DIR,
        DATOS_EJECUCION_DIR,
        DATOS_EJECUCION_FILE
    )

    pendientes_path = os.path.join(
        CLONE_DIR,
        PENDIENTES_FILE
    )

    datos = load_json(
        datos_path
    )

    pendientes = load_json(
        pendientes_path
    )

    nuevos_pendientes = []

    for item in pendientes.get(
        "pipelines_pendientes_ambiente_prev",
        []
    ):

        project_id = safe_string(
            item.get("id")
        )

        branch = safe_string(
            item.get("branch")
        )

        print(
            f"Reintentando "
            f"{project_id} "
            f"{branch}"
        )

        result = trigger_pipeline(
            project_id,
            branch
        )

        if result["success"]:

            update_datos_ejecucion(
                datos,
                project_id,
                branch,
                result["pipeline_url"]
            )

            print(
                "Pipeline creado"
            )

            continue

        nuevos_pendientes.append(
            item
        )

    pendientes[
        "pipelines_pendientes_ambiente_prev"
    ] = nuevos_pendientes

    save_json(
        datos_path,
        datos
    )

    save_json(
        pendientes_path,
        pendientes
    )

    commit_and_push()


if __name__ == "__main__":
    main()
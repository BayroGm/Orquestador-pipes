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
from datetime import datetime


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()

# Directorio de reportes (incluye subcarpeta por rama)
# Ejemplo: reportes/ft-luis-2
REPORTES_DIR = os.getenv("REPORTES_DIR", "reportes").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_reporte_prev").strip()


ORCH_ID_PROYECTOS = {
    item.strip()
    for item in os.getenv("ORCH_ID_PROYECTOS", "").split(",")
    if item.strip()
}


def project_selected(project_id):
    """
    True si el proyecto esta en ORCH_ID_PROYECTOS (input JSON del pipeline).
    Si la variable esta vacia no se filtra nada (comportamiento legacy).
    """
    if not ORCH_ID_PROYECTOS:
        return True
    return str(project_id).strip() in ORCH_ID_PROYECTOS


def filtrar_datos_por_ids(datos):
    """
    Devuelve una copia de datos_ejecucion solo con los proyectos de id_proyectos.
    No modifica el archivo original (este script solo lee).
    """
    if not ORCH_ID_PROYECTOS:
        return datos

    filtrado = dict(datos)

    prev = datos.get("prev_enviroments", [])
    if isinstance(prev, list):
        filtrado["prev_enviroments"] = [
            p for p in prev if project_selected(p.get("id"))
        ]

    main_section = datos.get("main", {})
    if isinstance(main_section, dict):
        main_filtrado = dict(main_section)
        for key in ("projects", "sala_a", "sala_b"):
            if isinstance(main_section.get(key), list):
                main_filtrado[key] = [
                    p for p in main_section[key] if project_selected(p.get("id"))
                ]
        filtrado["main"] = main_filtrado

    print(f"Filtro id_proyectos activo: {sorted(ORCH_ID_PROYECTOS)}")
    return filtrado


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

    if not DATOS_EJECUCION_DIR:
        fail("Falta DATOS_EJECUCION_DIR")

    if not DATOS_EJECUCION_FILE:
        fail("Falta DATOS_EJECUCION_FILE")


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


def gitlab_get(path, params=None):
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

        print("ERROR HTTP consultando GitLab")
        print(f"URL: {url}")
        print(f"Status: {error.code}")
        print(body)
        sys.exit(1)

    except urllib.error.URLError as error:
        print("ERROR conexion GitLab")
        print(f"URL: {url}")
        print(str(error))
        sys.exit(1)

    except json.JSONDecodeError:
        print("ERROR: GitLab no regreso JSON valido")
        print(f"URL: {url}")
        sys.exit(1)


def get_project(project_id):
    return gitlab_get(
        f"projects/{encode_gitlab_id(project_id)}"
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
        fail(f"No existe datos_ejecucion: {file_path}")

    with open(file_path, "r", encoding="utf-8") as file:
        return json.load(file)


def pipeline_was_created(path_last_pipeline):
    return bool(safe_string(path_last_pipeline))


def build_report_content(data):
    metadata = data.get("metadata", {})
    prev_enviroments = data.get("prev_enviroments", [])

    if not isinstance(prev_enviroments, list):
        fail("prev_enviroments no es una lista")

    total_projects = 0
    total_releases = 0
    total_created = 0
    total_failed = 0

    created_rows = []
    failed_rows = []

    for project_item in prev_enviroments:
        project_name = safe_string(project_item.get("name"))
        project_id = safe_string(project_item.get("id"))
        project_path = safe_string(project_item.get("path"))

        releases = project_item.get("releases", [])

        if not isinstance(releases, list):
            continue

        total_projects += 1

        for release in releases:
            total_releases += 1

            environment = safe_string(release.get("environment"))
            branch = safe_string(release.get("branch"))
            path_last_pipeline = safe_string(release.get("path_last_pipeline"))

            row = {
                "project_id": project_id,
                "project_name": project_name,
                "project_path": project_path,
                "environment": environment,
                "branch": branch,
                "path_last_pipeline": path_last_pipeline
            }

            if pipeline_was_created(path_last_pipeline):
                total_created += 1
                created_rows.append(row)
            else:
                total_failed += 1
                failed_rows.append(row)

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines = []

    lines.append("=====================================")
    lines.append("REPORTE EJECUCION AMBIENTES PREVIOS")
    lines.append("=====================================")
    lines.append("")
    lines.append(f"Fecha generacion        : {now}")
    lines.append(f"GROUP_ID_SEARCH         : {safe_string(metadata.get('group_id_search'))}")
    lines.append(f"DATA_PROJECT_ID         : {safe_string(metadata.get('data_project_id'))}")
    lines.append(f"Grupos revisados        : {safe_string(metadata.get('grupos_revisados'))}")
    lines.append(f"Grupos hoja             : {safe_string(metadata.get('grupos_hoja'))}")
    lines.append(f"CONFIG_CICD leidos      : {safe_string(metadata.get('config_cicd_leidos'))}")
    lines.append(f"Proyectos metadata      : {safe_string(metadata.get('proyectos_revisados'))}")
    lines.append("")
    lines.append("=====================================")
    lines.append("RESUMEN")
    lines.append("=====================================")
    lines.append("")
    lines.append(f"Proyectos procesados    : {total_projects}")
    lines.append(f"Releases procesados     : {total_releases}")
    lines.append(f"Pipelines creados       : {total_created}")
    lines.append(f"Pipelines no creados    : {total_failed}")
    lines.append("")

    lines.append("=====================================")
    lines.append("PIPELINES CREADOS")
    lines.append("=====================================")
    lines.append("")

    if created_rows:
        for row in created_rows:
            lines.append(
                f"{row['project_id']} | "
                f"{row['project_name']} | "
                f"{row['environment']} | "
                f"{row['branch']} | "
                f"{row['path_last_pipeline']}"
            )
    else:
        lines.append("No se registraron pipelines creados.")

    lines.append("")
    lines.append("=====================================")
    lines.append("PIPELINES NO CREADOS")
    lines.append("=====================================")
    lines.append("")

    if failed_rows:
        for row in failed_rows:
            lines.append(
                f"{row['project_id']} | "
                f"{row['project_name']} | "
                f"{row['environment']} | "
                f"{row['branch']} | "
                "SIN_PIPELINE"
            )
    else:
        lines.append("No se registraron pipelines fallidos.")

    lines.append("")
    lines.append("=====================================")
    lines.append("DETALLE POR PROYECTO")
    lines.append("=====================================")
    lines.append("")

    for project_item in prev_enviroments:
        project_name = safe_string(project_item.get("name"))
        project_id = safe_string(project_item.get("id"))
        project_path = safe_string(project_item.get("path"))

        releases = project_item.get("releases", [])

        if not isinstance(releases, list):
            continue

        lines.append("-------------------------------------")
        lines.append(f"Proyecto : {project_name}")
        lines.append(f"ID       : {project_id}")
        lines.append(f"Path     : {project_path}")
        lines.append("-------------------------------------")

        for release in releases:
            environment = safe_string(release.get("environment"))
            branch = safe_string(release.get("branch"))
            path_last_pipeline = safe_string(release.get("path_last_pipeline"))

            status = "CREADO" if path_last_pipeline else "NO CREADO"

            lines.append(f"  Ambiente : {environment}")
            lines.append(f"  Branch   : {branch}")
            lines.append(f"  Status   : {status}")
            lines.append(f"  Pipeline : {path_last_pipeline}")
            lines.append("")

    return "\n".join(lines) + "\n"


def write_report(data):
    report_dir = os.path.join(
        CLONE_DIR,
        REPORTES_DIR
    )

    os.makedirs(report_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    report_file_name = f"reporte-{timestamp}.txt"

    report_path = os.path.join(
        report_dir,
        report_file_name
    )

    content = build_report_content(data)

    with open(report_path, "w", encoding="utf-8") as file:
        file.write(content)

    print("")
    print("====================================")
    print("Reporte generado")
    print("====================================")
    print(report_path)

    return report_path


def commit_and_push_report(report_path):
    print("")
    print("====================================")
    print("Validando cambios del reporte")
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

    relative_report_path = os.path.relpath(report_path, CLONE_DIR)

    run_command(
        ["git", "add", relative_report_path],
        cwd=CLONE_DIR
    )

    status = run_command(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            relative_report_path
        ],
        cwd=CLONE_DIR
    )

    if not status.stdout.strip():
        print("No hay cambios en el reporte. No se genera commit.")
        return False

    print("Cambios detectados:")
    print(status.stdout.strip())

    commit_message = f"Agrega reporte ejecucion ambientes previos {os.path.basename(report_path)} [skip ci]"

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

    print("Reporte enviado correctamente a datos_orquestador.")
    return True


def main():
    validate_env()

    print("====================================")
    print("Generando reporte ambientes previos")
    print("====================================")
    print(f"CI_API_V4_URL={CI_API_V4_URL}")
    print(f"DATA_PROJECT_ID={DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH={DATA_PROJECT_BRANCH}")
    print(f"DATOS_EJECUCION_DIR={DATOS_EJECUCION_DIR}")
    print(f"DATOS_EJECUCION_FILE={DATOS_EJECUCION_FILE}")
    print(f"REPORTES_DIR={REPORTES_DIR}")

    clone_datos_orquestador()

    data = load_datos_ejecucion()
    data = filtrar_datos_por_ids(data)

    report_path = write_report(data)

    commit_and_push_report(report_path)


if __name__ == "__main__":
    main()

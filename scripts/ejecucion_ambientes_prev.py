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
REPORTES_DIR = os.getenv("REPORTES_DIR", "reportes").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")

GROUP_ID_SEARCH = os.getenv("GROUP_ID_SEARCH", "").strip()

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()

# Ruta del archivo de pendientes (incluye subcarpeta por rama)
# Ejemplo: pendientes/ft-luis-2/ejecuciones_pendientes.json
PENDIENTES_FILE = os.getenv("PENDIENTES_FILE", "ejecuciones_pendientes.json").strip()

GIT_USER_NAME = os.getenv("GIT_USER_NAME", "GitLab CI Bot").strip()
GIT_USER_EMAIL = os.getenv("GIT_USER_EMAIL", "gitlab-ci@banorte.com").strip()

CLONE_DIR = os.getenv("DATOS_ORQUESTADOR_CLONE_DIR", "_datos_orquestador_prev").strip()

SKIP_CI_COMMIT_MESSAGE = os.getenv(
    "SKIP_CI_COMMIT_MESSAGE",
    "Actualiza ejecucion ambientes previos [skip ci]"
).strip()

# Rama del pipeline = ambiente objetivo.
# Inyectado desde el child pipeline generado dinamicamente.
# Si esta vacio ejecuta todos los releases (comportamiento legacy).
TARGET_BRANCH = os.getenv("TARGET_BRANCH", "").strip().lower()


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


def parse_gitlab_error(raw_error):
    raw_error = safe_string(raw_error)

    if not raw_error:
        return "Error desconocido al crear pipeline"

    try:
        data = json.loads(raw_error)
    except Exception:
        return raw_error

    message = data.get("message")

    if isinstance(message, str):
        return message

    if isinstance(message, dict):
        parts = []

        for key, value in message.items():
            if isinstance(value, list):
                parts.append(f"{key}: {', '.join([safe_string(v) for v in value])}")
            else:
                parts.append(f"{key}: {safe_string(value)}")

        return " | ".join(parts)

    return raw_error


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
        motivo = parse_gitlab_error(raw_error)

        print("")
        print("ERROR HTTP GitLab")
        print(f"METHOD: {method}")
        print(f"URL: {url}")
        print(f"STATUS: {error.code}")
        print(raw_error)

        if allow_error:
            return {
                "_error": True,
                "status_code": error.code,
                "motivo": motivo,
                "raw_error": raw_error
            }

        sys.exit(1)

    except urllib.error.URLError as error:
        motivo = safe_string(error)

        print("")
        print("ERROR conexion GitLab")
        print(f"METHOD: {method}")
        print(f"URL: {url}")
        print(motivo)

        if allow_error:
            return {
                "_error": True,
                "status_code": "",
                "motivo": motivo,
                "raw_error": motivo
            }

        sys.exit(1)

    except json.JSONDecodeError:
        motivo = "GitLab no regreso JSON valido"

        print("")
        print(f"ERROR: {motivo}")
        print(f"METHOD: {method}")
        print(f"URL: {url}")

        if allow_error:
            return {
                "_error": True,
                "status_code": "",
                "motivo": motivo,
                "raw_error": motivo
            }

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


def get_group(group_id):
    return gitlab_get(
        f"groups/{encode_gitlab_id(group_id)}",
        allow_error=True
    )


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

    return sorted(set(result))


def trigger_project_pipeline(project_id, branch_name):
    project_id = safe_string(project_id)
    branch_name = safe_string(branch_name)

    if not project_id:
        return {
            "created": False,
            "pipeline_url": "",
            "pipeline_id": "",
            "status": "failed",
            "motivo": "Proyecto sin ID"
        }

    if not branch_name:
        return {
            "created": False,
            "pipeline_url": "",
            "pipeline_id": "",
            "status": "failed",
            "motivo": "Branch vacio"
        }

    print(f"Ejecutando pipeline proyecto={project_id} branch={branch_name}")

    response = gitlab_post(
        f"projects/{encode_gitlab_id(project_id)}/pipeline",
        data={
            "ref": branch_name
        },
        allow_error=True
    )

    if not response or response.get("_error"):
        motivo = "No se pudo crear pipeline"

        if isinstance(response, dict):
            motivo = safe_string(response.get("motivo")) or motivo

        print(f"No se pudo ejecutar pipeline proyecto={project_id} branch={branch_name}")
        print(f"Motivo: {motivo}")

        return {
            "created": False,
            "pipeline_url": "",
            "pipeline_id": "",
            "status": "failed",
            "motivo": motivo
        }

    pipeline_url = safe_string(response.get("web_url"))
    pipeline_id = safe_string(response.get("id"))
    pipeline_status = safe_string(response.get("status"))

    print(f"Pipeline creado id={pipeline_id} status={pipeline_status} url={pipeline_url}")

    return {
        "created": True,
        "pipeline_url": pipeline_url,
        "pipeline_id": pipeline_id,
        "status": pipeline_status,
        "motivo": ""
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


def get_pendientes_path():
    path = os.path.join(CLONE_DIR, PENDIENTES_FILE)
    # Crear directorio padre si no existe (ej: pendientes/ft-luis-2/)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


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


def get_project_name_from_group():
    response = get_group(GROUP_ID_SEARCH)

    if isinstance(response, dict) and not response.get("_error"):
        group_name = safe_string(response.get("name"))

        if group_name:
            return group_name

    return GROUP_ID_SEARCH


def save_ejecuciones_pendientes(pendientes):
    pendientes_path = get_pendientes_path()

    payload = {
        "proyecto": get_project_name_from_group(),
        "fecha": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "pipelines_pendientes_ambiente_prev": pendientes,
        "pipelines_pendientes_ambiente_prod": []
    }

    with open(pendientes_path, "w", encoding="utf-8") as file:
        json.dump(
            payload,
            file,
            indent=2,
            ensure_ascii=False
        )
        file.write("\n")

    print("")
    print("ejecuciones_pendientes actualizado:")
    print(pendientes_path)


def branch_matches_target(branch):
    """
    Determina si un release debe ejecutarse segun TARGET_BRANCH.

    - Si TARGET_BRANCH esta vacio -> ejecuta todos (comportamiento legacy).
    - Si TARGET_BRANCH tiene valor -> solo ejecuta releases cuyo branch
      coincida exactamente con TARGET_BRANCH, o cuyo branch sea un patron
      (termina en '-') que empiece con TARGET_BRANCH.
    """
    if not TARGET_BRANCH:
        return True

    branch_lower = safe_string(branch).lower()

    # Coincidencia exacta
    if branch_lower == TARGET_BRANCH:
        return True

    # Patron ft-: el branch del CONFIG_CICD termina en '-'
    # y TARGET_BRANCH empieza con ese prefijo
    if branch_lower.endswith("-") and TARGET_BRANCH.startswith(branch_lower):
        return True

    return False


def is_ft_pattern(branch_name):
    branch_name = safe_string(branch_name)

    return branch_name.endswith("-")


def build_release_entry(environment, branch, path_last_pipeline):
    return {
        "environment": safe_string(environment),
        "branch": safe_string(branch),
        "path_last_pipeline": safe_string(path_last_pipeline)
    }


def build_pending_entry(project_id,branch,pipeline_url,status,motivo):
    return {
        "id": safe_string(project_id),
        "branch": safe_string(branch),
        "path_pipeline": safe_string(pipeline_url),
        "status": safe_string(status),
        "motivo": safe_string(motivo)
    }

def build_launched_pipeline_entry(
    project_id,
    project_name,
    project_path,
    environment,
    branch,
    pipeline_info
):
    return {
        "project_id": safe_string(project_id),
        "project_name": safe_string(project_name),
        "project_path": safe_string(project_path),
        "environment": safe_string(environment),
        "branch": safe_string(branch),
        "pipeline_id": safe_string(pipeline_info.get("pipeline_id")),
        "pipeline_url": safe_string(pipeline_info.get("pipeline_url")),
        "pipeline_status": safe_string(pipeline_info.get("status")),
        "orchestrator_pipeline_id": safe_string(
            os.getenv("CI_PIPELINE_ID")
        ),
        "orchestrator_job_id": safe_string(
            os.getenv("CI_JOB_ID")
        )
    }


def ejecutar_prev_enviroments(data):
    prev_enviroments = data.get("prev_enviroments", [])
    
    if not isinstance(prev_enviroments, list):
        fail("La propiedad prev_enviroments no es una lista")

    # Validar que los IDs pedidos en ORCH_INPUT existan en datos_ejecucion.json
    if ORCH_ID_PROYECTOS:
        ids_en_datos = {safe_string(p.get("id")) for p in prev_enviroments}
        faltantes = sorted(ORCH_ID_PROYECTOS - ids_en_datos)
        if faltantes:
            print("")
            print(f"WARN: IDs de ORCH_INPUT que NO existen en prev_enviroments: {faltantes}")
            print(f"      IDs disponibles en datos_ejecucion.json ({len(ids_en_datos)}): "
                  f"{sorted(ids_en_datos)[:30]}")
            print("      Posibles causas: el proyecto no tiene CONFIG_CICD, "
                  "datos_ejecucion.json esta desactualizado (job build), "
                  "o el entry no trae el campo 'id'.")
        if len(faltantes) == len(ORCH_ID_PROYECTOS):
            fail("Ninguno de los id_proyectos existe en datos_ejecucion.json. "
                 "No se ejecuto nada ni se modifico el repo de datos.")

    proyectos_procesados = 0
    releases_procesados = 0
    pipelines_ejecutados = 0
    ft_branches_encontradas = 0

    pendientes = []
    pipelines_lanzados = []
    for project_item in prev_enviroments:
        project_id = safe_string(project_item.get("id"))
        project_name = safe_string(project_item.get("name"))
        project_path = safe_string(project_item.get("path"))

        if not project_selected(project_id):
            continue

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

            if not branch_matches_target(branch):
                print(
                    f"[SKIP] branch='{branch}' no corresponde "
                    f"a TARGET_BRANCH='{TARGET_BRANCH}'"
                )
                new_releases.append(
                    build_release_entry(
                        environment,
                        branch,
                        safe_string(release.get("path_last_pipeline"))
                    )
                )
                continue

            if not branch:
                motivo = f"Release sin branch para ambiente {environment}"

                print(motivo)

                pendientes.append(
                    build_pending_entry(
                        project_id,
                        "",
                        "",
                        "failed",
                        motivo
                    )
                )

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
                    motivo = f"No se encontraron ramas que empiecen con {branch}"

                    print(f"{motivo} en {project_name}")

                    pendientes.append(
                        build_pending_entry(
                            project_id,
                            branch,
                            "",
                            "failed",
                            motivo
                        )
                    )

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

                    if pipeline_info["created"]:
                        pipelines_ejecutados += 1

                        pipelines_lanzados.append(
                            build_launched_pipeline_entry(
                                project_id=project_id,
                                project_name=project_name,
                                project_path=project_path,
                                environment=environment,
                                branch=ft_branch,
                                pipeline_info=pipeline_info
                            )
                        )
                    else:
                        pendientes.append(
                            build_pending_entry(
                                project_id,
                                ft_branch,
                                pipeline_info["pipeline_url"],
                                pipeline_info["status"],
                                pipeline_info["motivo"]
                            )
                        )
                    

                    new_releases.append(
                        build_release_entry(
                            environment,
                            ft_branch,
                            pipeline_info["pipeline_url"]
                        )
                    )

                continue

            pipeline_info = trigger_project_pipeline(
                project_id,
                branch
            )

            if pipeline_info["created"]:
                pipelines_ejecutados += 1

                pipelines_lanzados.append(
                    build_launched_pipeline_entry(
                        project_id=project_id,
                        project_name=project_name,
                        project_path=project_path,
                        environment=environment,
                        branch=branch,
                        pipeline_info=pipeline_info
                    )
                )
            else:
                pendientes.append(
                    build_pending_entry(
                        project_id,
                        branch,
                        pipeline_info["pipeline_url"],
                        pipeline_info["status"],
                        pipeline_info["motivo"]
                    )
                )

            new_releases.append(
                build_release_entry(
                    environment,
                    branch,
                    pipeline_info["pipeline_url"]
                )
            )

        project_item["releases"] = new_releases

    metadata = data.get("metadata", {})

    if isinstance(metadata, dict):
        metadata["ejecucion_ambientes_prev"] = {
            "proyectos_procesados": proyectos_procesados,
            "releases_procesados": releases_procesados,
            "pipelines_ejecutados": pipelines_ejecutados,
            "ft_branches_encontradas": ft_branches_encontradas,
            "pipelines_pendientes": len(pendientes)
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
    print(f"Pipelines pendientes: {len(pendientes)}")

    return data, pendientes, pipelines_lanzados



def save_mapa_ejecucion(pipelines_lanzados):
    reportes_dir = os.getenv("REPORTES_DIR", "reportes").strip()
    environment = TARGET_BRANCH or os.getenv(
        "CI_COMMIT_BRANCH",
        ""
    ).strip()

    mapa_dir = os.path.join(reportes_dir, environment)
    os.makedirs(mapa_dir, exist_ok=True)

    mapa_data = {
        "orchestrator_pipeline_id": safe_string(
            os.getenv("CI_PIPELINE_ID")
        ),
        "orchestrator_job_id": safe_string(
            os.getenv("CI_JOB_ID")
        ),
        "environment": safe_string(environment),
        "created_at": datetime.now().isoformat(),
        "projects": pipelines_lanzados
    }

    ruta_mapa = os.path.join(
        mapa_dir,
        "mapa_ejecucion.json"
    )

    with open(ruta_mapa, "w", encoding="utf-8") as file:
        json.dump(
            mapa_data,
            file,
            indent=2,
            ensure_ascii=False
        )
        file.write("\n")

    print("")
    print("====================================")
    print("Mapa de ejecucion generado")
    print("====================================")
    print(f"Ruta: {ruta_mapa}")
    print(f"Pipelines registrados: {len(pipelines_lanzados)}")

    return ruta_mapa

def commit_and_push():
    print("")
    print("====================================")
    print("Validando cambios")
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

    files_to_add = [
        os.path.join(DATOS_EJECUCION_DIR, DATOS_EJECUCION_FILE),
        PENDIENTES_FILE
    ]

    run_command(
        ["git", "add"] + files_to_add,
        cwd=CLONE_DIR
    )

    status = run_command(
        [
            "git",
            "status",
            "--porcelain",
            "--"
        ] + files_to_add,
        cwd=CLONE_DIR
    )

    if not status.stdout.strip():
        print("No hay cambios. No se genera commit.")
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
    print(f"GROUP_ID_SEARCH={GROUP_ID_SEARCH}")
    print(f"DATA_PROJECT_ID={DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH={DATA_PROJECT_BRANCH}")
    print(f"DATOS_EJECUCION_DIR={DATOS_EJECUCION_DIR}")
    print(f"DATOS_EJECUCION_FILE={DATOS_EJECUCION_FILE}")
    print(f"PENDIENTES_FILE={PENDIENTES_FILE}")
    print(f"TARGET_BRANCH={TARGET_BRANCH or '(todos)'}")
    print(f"ORCH_ID_PROYECTOS={','.join(sorted(ORCH_ID_PROYECTOS)) or '(todos)'}")

    clone_datos_orquestador()

    data = load_datos_ejecucion()

    data, pendientes, pipelines_lanzados = ejecutar_prev_enviroments(
        data
    )

    save_datos_ejecucion(data)

    save_ejecuciones_pendientes(pendientes)

    save_mapa_ejecucion(pipelines_lanzados)

    commit_and_push()


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""
Genera el artefacto pipelines_creados.json con el formato:

{
  "pipelines": [
    {"name": "front-devsecops", "environment": "dev", "url": "https://.../-/pipelines/527676"}
  ]
}

Fuente de datos (repo datos_orquestador, DATA_PROJECT_ID):
  - pendientes/<TARGET_BRANCH>/mapa_ejecucion.json  -> pipelines lanzados en la ejecucion
  - datos_ejecucion/datos_ejecucion.json            -> ambiente (environment) por proyecto/branch

Solo lee del repo de datos, no modifica nada.
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request


ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()

DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()

TARGET_BRANCH = os.getenv("TARGET_BRANCH", "").strip()
OUTPUT_FILE = os.getenv("PIPELINES_OUTPUT_FILE", "pipelines_creados.json").strip()


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def safe_string(value):
    if value is None:
        return ""

    return str(value).replace("\n", " ").replace("\r", " ").strip()


def validate_env():
    if not ACCESS_TOKEN:
        fail("Falta ACCESS_TOKEN")

    if not CI_API_V4_URL:
        fail("Falta CI_API_V4_URL")

    if not DATA_PROJECT_ID:
        fail("Falta DATA_PROJECT_ID")

    if not TARGET_BRANCH:
        fail("Falta TARGET_BRANCH")


def get_raw_json(file_path):
    encoded_path = urllib.parse.quote(file_path, safe="")
    params = urllib.parse.urlencode({"ref": DATA_PROJECT_BRANCH})
    url = (
        f"{CI_API_V4_URL}/projects/{urllib.parse.quote(DATA_PROJECT_ID, safe='')}"
        f"/repository/files/{encoded_path}/raw?{params}"
    )

    request = urllib.request.Request(
        url,
        headers={"PRIVATE-TOKEN": ACCESS_TOKEN},
        method="GET"
    )

    try:
        with urllib.request.urlopen(
            request,
            context=ssl._create_unverified_context()
        ) as response:
            return json.loads(response.read().decode("utf-8"))

    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        print("ERROR HTTP consultando GitLab")
        print(f"URL: {url}")
        print(f"Status: {error.code}")
        print(body)
        fail(f"No se pudo leer {file_path} del proyecto {DATA_PROJECT_ID}")

    except urllib.error.URLError as error:
        fail(f"Error de conexion leyendo {file_path}: {error}")

    except json.JSONDecodeError:
        fail(f"{file_path} no contiene JSON valido")


def build_environment_index(datos):
    """
    Devuelve {(project_id, branch): environment} a partir de datos_ejecucion.json.
    """
    index = {}

    prev = datos.get("prev_enviroments", [])

    if not isinstance(prev, list):
        return index

    for project_item in prev:
        project_id = safe_string(project_item.get("id"))
        releases = project_item.get("releases", [])

        if not isinstance(releases, list):
            continue

        for release in releases:
            branch = safe_string(release.get("branch"))
            environment = safe_string(release.get("environment"))

            if project_id and branch and environment:
                index[(project_id, branch)] = environment

    return index


def main():
    validate_env()

    print("====================================")
    print("Exportando pipelines creados a JSON")
    print("====================================")
    print(f"DATA_PROJECT_ID={DATA_PROJECT_ID}")
    print(f"DATA_PROJECT_BRANCH={DATA_PROJECT_BRANCH}")
    print(f"TARGET_BRANCH={TARGET_BRANCH}")

    mapa_path = f"pendientes/{TARGET_BRANCH}/mapa_ejecucion.json"
    datos_path = f"{DATOS_EJECUCION_DIR}/{DATOS_EJECUCION_FILE}"

    mapa = get_raw_json(mapa_path)
    datos = get_raw_json(datos_path)

    lanzados = mapa.get("pipelines", []) if isinstance(mapa, dict) else []

    if not isinstance(lanzados, list):
        fail(f"La propiedad pipelines de {mapa_path} no es una lista")

    env_index = build_environment_index(datos)

    pipelines = []
    vistos = set()

    for item in lanzados:
        project_id = safe_string(item.get("project_id"))
        name = safe_string(item.get("project_name"))
        branch = safe_string(item.get("branch"))
        url = safe_string(item.get("pipeline_url"))

        if not url or url in vistos:
            continue

        vistos.add(url)

        environment = env_index.get((project_id, branch)) or TARGET_BRANCH

        pipelines.append({
            "name": name,
            "environment": environment,
            "url": url
        })

    with open(OUTPUT_FILE, "w", encoding="utf-8") as file:
        json.dump({"pipelines": pipelines}, file, indent=2, ensure_ascii=False)
        file.write("\n")

    print("")
    print(f"Pipelines exportados: {len(pipelines)}")
    print(f"Archivo generado: {OUTPUT_FILE}")
    print(json.dumps({"pipelines": pipelines}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

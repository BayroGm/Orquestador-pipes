#!/usr/bin/env python3
"""
Pipeline GIR - job "comenzar-ejecucion" (MANUAL).

Corre DENTRO del mismo pipeline de Merge Request que
gir_preparar_grupos.py / gir_ejecutar_grupos.py (CI_PIPELINE_SOURCE ==
"merge_request_event"), mientras el MR de campaña sigue ABIERTO. Es un
job MANUAL, se puede correr las veces que haga falta sin necesidad de
mergear el MR.

Que hace:
  1. Toma el MR desde las variables predefinidas de GitLab
     (CI_MERGE_REQUEST_IID) -- no hace falta buscarlo por API.
  2. Lee Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json desde
     datos_orquestador.
  3. Por cada "group_id" que exista en ese archivo, genera UN job en un
     archivo YAML (ejecutar-grupos-child.yml), con:
       - variable ID_GROUP = ese group_id
       - variable GIR_ID   = el GIR_ID actual
       - resource_group compartido entre todos los jobs generados, para
         que GitLab los ENCOLE (uno a la vez) y asi nunca haya dos jobs
         escribiendo al mismo tiempo el mismo ejecuciones-pendientes.json
         (evita condiciones de carrera al hacer commit).
       - script: python3 scripts/gir_ejecutar_grupo.py
  4. Deja ese archivo como artifact para que el siguiente job
     ("trigger-ejecucion-grupos") lo dispare como child pipeline.

Este script NO modifica ejecuciones-pendientes.json ni toca ningun
proyecto de aplicacion: solo LEE y genera el YAML. El trabajo real
(crear/recrear rama + disparar pipeline) ocurre en
gir_ejecutar_grupo.py, uno por cada job generado.

Solo libreria estandar.
"""

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()

CAMPAIGN_SOURCE_BRANCH = os.getenv("CAMPAIGN_SOURCE_BRANCH", "golden-image-refresh").strip()
CAMPAIGN_TARGET_BRANCH = os.getenv("CAMPAIGN_TARGET_BRANCH", "golden-image-refresh-aux").strip()

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

# Imagen a usar en los jobs generados: por default, la misma imagen con
# la que esta corriendo ESTE job (asi no hay que repetirla a mano).
IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()
RUNNER_TAGS = [t.strip() for t in os.getenv("GIR_RUNNER_TAGS", "qro").split(",") if t.strip()]

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

OUTPUT_FILE = "ejecutar-grupos-child.yml"


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def api_request(method, url, payload=None, expect_json=True, max_retries=3):
    data_bytes = None
    headers = {"PRIVATE-TOKEN": ACCESS_TOKEN}
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last_error = None
    for attempt in range(1, max_retries + 1):
        request = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, context=SSL_CONTEXT, timeout=20) as response:
                status = response.status
                raw = response.read().decode("utf-8")
                body = json.loads(raw) if (expect_json and raw) else raw
                return status, body
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8") if e.fp else ""
            if e.code in (429, 502, 503, 504) and attempt < max_retries:
                time.sleep(1.5 * attempt)
                last_error = f"HTTP {e.code}: {raw[:300]}"
                continue
            body = json.loads(raw) if (expect_json and raw) else raw
            return e.code, body
        except urllib.error.URLError as e:
            last_error = str(e)
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
                continue
            fail(f"Fallo de red al llamar {method} {url}: {last_error}")

    fail(f"No se pudo completar la solicitud tras {max_retries} intentos: {last_error}")


def get_file(project_id, file_path, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_path = urllib.parse.quote(file_path, safe="")
    params = urllib.parse.urlencode({"ref": ref})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/files/{encoded_path}/raw?{params}"
    status, body = api_request("GET", url, expect_json=False)
    if status == 404:
        return None
    if status != 200:
        fail(f"Error leyendo '{file_path}' en proyecto {project_id}@{ref}: HTTP {status} - {body}")
    return body


def resolve_gir_id():
    """
    Este job corre DENTRO del pipeline de Merge Request (mientras el MR
    sigue abierto), asi que GitLab ya nos da el IID directamente.
    """
    mr_iid = os.getenv("CI_MERGE_REQUEST_IID", "").strip()
    source_branch = os.getenv("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "").strip()
    target_branch = os.getenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "").strip()

    if not mr_iid:
        fail(
            "Este job debe correr dentro del pipeline de Merge Request "
            "(falta CI_MERGE_REQUEST_IID). Revisa las 'rules' en .gitlab-ci.yml."
        )

    if source_branch != CAMPAIGN_SOURCE_BRANCH or target_branch != CAMPAIGN_TARGET_BRANCH:
        fail(
            f"Este MR no es el MR de campaña GIR esperado. "
            f"Se esperaba '{CAMPAIGN_SOURCE_BRANCH}' -> '{CAMPAIGN_TARGET_BRANCH}', "
            f"pero este MR es '{source_branch}' -> '{target_branch}'."
        )

    return f"GIR-MR{mr_iid}"


def build_child_yaml(gir_id, group_ids):
    """
    IMPORTANTE: un archivo de pipeline que no usa `rules:` en NINGUN
    lado (ni a nivel workflow, ni a nivel job) cae en el comportamiento
    legado `only: [branches, tags]`. Un child pipeline disparado via
    `trigger:` NO es un pipeline de branch ni de tag, asi que si no
    agregamos `rules:` explicitamente, GitLab excluye TODOS los jobs
    generados y falla con:

        "downstream pipeline can not be created, The resulting
         pipeline would have been empty."

    Por eso agregamos:
      - un `workflow: rules: - when: always` a nivel de archivo, para
        que la CREACION del pipeline nunca se bloquee.
      - `rules: - when: on_success` en cada job generado, para que
        cada uno se incluya normalmente (equivalente a no tener
        restriccion, pero evitando el fallback legado).
    """
    tags_yaml = "[" + ", ".join(f'"{t}"' for t in RUNNER_TAGS) + "]"

    lines = [
        f"# Child pipeline generado dinamicamente para {gir_id}",
        f"# Un job por cada grupo encontrado en ejecuciones-pendientes.json",
        "",
        "workflow:",
        "  rules:",
        "    - when: always",
        "",
        "default:",
        f"  tags: {tags_yaml}",
        "",
        "stages:",
        "  - ejecutar-grupos",
        "",
    ]

    for group_id in group_ids:
        job_name = f"grupo-{group_id.lower()}"
        lines += [
            f"{job_name}:",
            "  stage: ejecutar-grupos",
            "  image:",
            f"    name: {IMAGE}",
            f'  resource_group: "gir-datos-{gir_id}"',
            "  rules:",
            "    - when: on_success",
            "  variables:",
            f'    GIR_ID: "{gir_id}"',
            f'    ID_GROUP: "{group_id}"',
            "  script:",
            "    - python3 --version",
            "    - python3 scripts/gir_ejecutar_grupo.py",
            "",
        ]

    return "\n".join(lines)


def main():
    if not CI_API_V4_URL:
        fail("CI_API_V4_URL esta vacio")
    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN esta vacio")
    if not CI_PROJECT_ID:
        fail("CI_PROJECT_ID esta vacio")
    if not DATOS_ORQUESTADOR_PROJECT_ID:
        fail("DATOS_ORQUESTADOR_PROJECT_ID esta vacio")

    print("====================================")
    print("Generando jobs de ejecucion por grupo")
    print("====================================")

    gir_id = resolve_gir_id()
    print(f"GIR_ID: {gir_id}")

    campaign_path = f"{GIR_DATA_DIR}/{gir_id}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)
    if raw_existing is None:
        fail(f"No existe '{campaign_path}' en datos_orquestador. Corre primero preparar-grupos-gir.")

    execution_document = json.loads(raw_existing)
    group_ids = [g["group_id"] for g in execution_document.get("groups", [])]

    if not group_ids:
        fail(f"'{campaign_path}' no tiene ningun grupo. Nada que generar.")

    print(f"Grupos encontrados: {group_ids}")

    content = build_child_yaml(gir_id, group_ids)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"\nArchivo generado: {OUTPUT_FILE}")
    print("")
    print(content)


if __name__ == "__main__":
    main()

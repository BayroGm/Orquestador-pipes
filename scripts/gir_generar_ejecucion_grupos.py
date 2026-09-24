#!/usr/bin/env python3
"""
Pipeline GIR - job "comenzar-ejecucion" (MANUAL).

Se corre a mano cuando se quiere iniciar (o reiniciar) el disparo real
de los pipelines GIR de cada proyecto, agrupados por bloques.

Direccion oficial del MR de campaña (ver gir_preparar_grupos.py):
    source_branch : golden-image-refresh        (developer edita gir.json)
    target_branch : golden-image-refresh-aux     (rama 100% automatica)

Que hace:
  1. Ubica el GIR_ID: busca el MR de campaña MAS RECIENTE ya fusionado
     (golden-image-refresh -> golden-image-refresh-aux). Si no hay
     ninguno, falla (todavia no hay nada aprobado que ejecutar).
  2. Si el pipeline viene de un "push" (es decir, se disparo justo
     despues de un merge real), verifica que el commit actual
     coincida con el merge_commit_sha de ese MR -- misma logica de
     seguridad que gir_ejecutar_grupos.py, para no reaccionar a un
     push cualquiera en la rama automatica. Si viene de "web"
     (alguien lo corrio a mano), no se exige esta verificacion.
  3. Lee Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json desde
     datos_orquestador.
  4. Por cada "group_id" que exista en ese archivo, genera UN job en un
     archivo YAML (ejecutar-grupos-child.yml), con:
       - variable ID_GROUP = ese group_id
       - variable GIR_ID   = el GIR_ID actual
       - resource_group compartido entre todos los jobs generados, para
         que GitLab los ENCOLE (uno a la vez) y asi nunca haya dos jobs
         escribiendo al mismo tiempo el mismo ejecuciones-pendientes.json
         (evita condiciones de carrera al hacer commit).
       - script: python3 scripts/gir_ejecutar_grupo.py
  5. Deja ese archivo como artifact para que el siguiente job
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

GIR_ID_OVERRIDE = os.getenv("GIR_ID_OVERRIDE", "").strip()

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


def find_latest_merged_merge_request(project_id, source_branch, target_branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({
        "state": "merged", "source_branch": source_branch, "target_branch": target_branch,
        "per_page": 1, "order_by": "updated_at", "sort": "desc",
    })
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests?{params}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"Error buscando MR fusionado ({source_branch} -> {target_branch}) en {project_id}: HTTP {status} - {body}")
    if isinstance(body, list) and len(body) > 0:
        return body[0]
    return None


def resolve_gir_id():
    if GIR_ID_OVERRIDE:
        return GIR_ID_OVERRIDE

    mr = find_latest_merged_merge_request(CI_PROJECT_ID, CAMPAIGN_SOURCE_BRANCH, CAMPAIGN_TARGET_BRANCH)
    if mr is None:
        fail(
            f"No hay ningun MR fusionado ({CAMPAIGN_SOURCE_BRANCH} -> {CAMPAIGN_TARGET_BRANCH}) todavia. "
            "No hay ninguna campaña aprobada que ejecutar."
        )

    pipeline_source = os.getenv("CI_PIPELINE_SOURCE", "").strip()
    if pipeline_source == "push":
        current_sha = os.getenv("CI_COMMIT_SHA", "").strip()
        merge_sha = mr.get("merge_commit_sha")
        if not current_sha or not merge_sha or current_sha != merge_sha:
            fail(
                f"Este push (sha={current_sha or '?'}) NO corresponde al "
                f"merge_commit_sha del MR de campaña !{mr['iid']} "
                f"(merge_commit_sha={merge_sha or '?'}). No se genera nada."
            )
        print(f"Verificado: este push SI corresponde al merge del MR de campaña !{mr['iid']}")

    return f"GIR-MR{mr['iid']}"


def build_child_yaml(gir_id, group_ids):
    tags_yaml = "[" + ", ".join(f'"{t}"' for t in RUNNER_TAGS) + "]"

    lines = [
        f"# Child pipeline generado dinamicamente para {gir_id}",
        f"# Un job por cada grupo encontrado en ejecuciones-pendientes.json",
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

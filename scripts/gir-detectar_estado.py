#!/usr/bin/env python3
"""
Pipeline GIR - job "detectar-estado-gir" (primer paso del pipeline manual).

El pipeline se lanza a mano (Run pipeline / API) sobre la rama
CAMPAIGN_SOURCE_BRANCH. Este job decide QUE se muestra, generando un child
pipeline (gir-estado-child.yml) con solo uno de estos dos caminos:

  A) Hay MR de campaña ABIERTO (golden-image-refresh -> golden-image-refresh-aux)
     Y su campaña ya existe en datos_orquestador
        -> stage "ejecutar-grupos": comenzar-ejecucion (manual) +
           trigger-ejecucion-grupos.  GIR_JSON se ignora.

  B) NO hay MR abierto (o hay MR pero su campaña nunca se guardo)
        -> stage "preparar": preparar-grupos-gir, que crea el MR con el
           template a partir de GIR_JSON y arma los grupos.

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
GIR_JSON = os.getenv("GIR_JSON", "").strip()
IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()
RUNNER_TAGS = [t.strip() for t in os.getenv("GIR_RUNNER_TAGS", "qro").split(",") if t.strip()]
GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

OUTPUT_FILE = "gir-estado-child.yml"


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


def find_open_campaign_mr(project_id, source_branch, target_branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({
        "state": "opened", "source_branch": source_branch, "target_branch": target_branch,
        "per_page": 1, "order_by": "created_at", "sort": "desc",
    })
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests?{params}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"Error buscando MR abierto ({source_branch} -> {target_branch}): HTTP {status} - {body}")
    if isinstance(body, list) and body:
        return body[0]
    return None


def _header_lines(stage):
    tags_yaml = "[" + ", ".join(f'"{t}"' for t in RUNNER_TAGS) + "]"
    return [
        "workflow:",
        "  rules:",
        "    - when: always",
        "",
        "default:",
        f"  tags: {tags_yaml}",
        "",
        "stages:",
        f"  - {stage}",
        "",
    ]


def build_preparar_yaml():
    lines = ["# Child pipeline: NO hay campaña lista -> se prepara (crea MR + grupos)", ""]
    lines += _header_lines("preparar")
    lines += [
        "preparar-grupos-gir:",
        "  stage: preparar",
        "  image:",
        f"    name: {IMAGE}",
        "  rules:",
        "    - when: on_success",
        "  script:",
        "    - python3 --version",
        "    - python3 scripts/gir_preparar_grupos.py",
        "",
    ]
    return "\n".join(lines)


def build_ejecutar_yaml():
    lines = ["# Child pipeline: hay MR abierto con campaña -> se ejecutan los grupos", ""]
    lines += _header_lines("ejecutar-grupos")
    lines += [
        "comenzar-ejecucion:",
        "  stage: ejecutar-grupos",
        "  image:",
        f"    name: {IMAGE}",
        "  rules:",
        "    - when: manual",
        "  allow_failure: false",
        "  script:",
        "    - python3 --version",
        "    - python3 scripts/gir_generar_ejecucion_grupos.py",
        "  artifacts:",
        "    paths:",
        "      - ejecutar-grupos-child.yml",
        "    expire_in: 1 hour",
        "",
        "trigger-ejecucion-grupos:",
        "  stage: ejecutar-grupos",
        "  needs:",
        "    - job: comenzar-ejecucion",
        "      artifacts: true",
        "  rules:",
        "    - when: on_success",
        "  trigger:",
        "    include:",
        "      - artifact: ejecutar-grupos-child.yml",
        "        job: comenzar-ejecucion",
        "    strategy: depend",
        "",
    ]
    return "\n".join(lines)


def main():
    for name, value in (
        ("CI_API_V4_URL", CI_API_V4_URL), ("ACCESS_TOKEN", ACCESS_TOKEN),
        ("CI_PROJECT_ID", CI_PROJECT_ID), ("DATOS_ORQUESTADOR_PROJECT_ID", DATOS_ORQUESTADOR_PROJECT_ID),
    ):
        if not value:
            fail(f"{name} esta vacio")

    print("====================================")
    print("Detectando estado de la campaña GIR")
    print("====================================")

    mr = find_open_campaign_mr(CI_PROJECT_ID, CAMPAIGN_SOURCE_BRANCH, CAMPAIGN_TARGET_BRANCH)
    campaign_ready = False
    if mr is not None:
        gir_id = f"GIR-MR{mr['iid']}"
        campaign_path = f"{GIR_DATA_DIR}/{gir_id}/ejecuciones-pendientes.json"
        campaign_ready = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH) is not None
        print(f"MR abierto: !{mr['iid']} ({mr.get('web_url')})")
        print(f"Campaña {gir_id} en datos_orquestador: {'SI' if campaign_ready else 'NO'}")
    else:
        print(f"No hay MR abierto ({CAMPAIGN_SOURCE_BRANCH} -> {CAMPAIGN_TARGET_BRANCH})")

    if campaign_ready:
        mode = "ejecutar-grupos"
        content = build_ejecutar_yaml()
        if GIR_JSON:
            print("AVISO: ya hay un MR de campaña abierto; GIR_JSON se IGNORA en este modo.")
    else:
        mode = "preparar-grupos-gir"
        if mr is None and not GIR_JSON:
            fail("No hay MR de campaña abierto y GIR_JSON esta vacio. "
                 "Vuelve a correr el pipeline capturando el JSON en la variable GIR_JSON.")
        content = build_preparar_yaml()

    print(f"\nModo seleccionado: {mode}\n")
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)
    print(content)


if __name__ == "__main__":
    main()

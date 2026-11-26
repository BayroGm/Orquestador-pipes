#!/usr/bin/env python3
"""
Pipeline GIR - job "comenzar-ejecucion" (MANUAL).

Corre dentro del child pipeline "ejecutar-grupos" que genera
gir_detectar_estado.py cuando detecta un MR de campaña ABIERTO
(golden-image-refresh -> golden-image-refresh-aux) con campaña ya
preparada. Es un job MANUAL, se puede correr las veces que haga falta
sin necesidad de mergear el MR.

Que hace:
  1. Busca por API el MR de campaña ABIERTO.
  2. Lee Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json desde
     datos_orquestador.
  3. Genera UN JOB POR PROYECTO (en vez de uno por grupo) en
     ejecutar-grupos-child.yml:
       - nombre: <group_id>-<proyecto>   (ej: g01-app-a)
       - AUTOMATICOS: arrancan solos al disparar el child pipeline
       - variables: GIR_ID, ID_GROUP, GIR_PROJECT_ID
       - script: python3 scripts/gir_ejecutar_grupo.py
         (recrea la rama GIR del proyecto, espera el pipeline que genera y
          termina en verde si fue success o en rojo si no)
       - SIN resource_group: cada job espera su pipeline durante mucho
         tiempo, y con resource_group correrian de uno en uno. La escritura
         concurrente de ejecuciones-pendientes.json se controla dentro de
         gir_ejecutar_grupo.py (commit con last_commit_id + reintentos).
  4. Deja ese archivo como artifact para que "trigger-ejecucion-grupos"
     lo dispare como child pipeline.

Solo libreria estandar.
"""

import json
import os
import re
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

IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()
RUNNER_TAGS = [t.strip() for t in os.getenv("GIR_RUNNER_TAGS", "qro").split(",") if t.strip()]

# Timeout de cada job de proyecto (rama + espera del pipeline). Debe ser
# mayor que GIR_PIPELINE_TIMEOUT (7200s por defecto) + GIR_PIPELINE_APPEAR_TIMEOUT.
# El runner tambien tiene su propio maximo.
GIR_JOB_TIMEOUT = os.getenv("GIR_JOB_TIMEOUT", "3h").strip()

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

OUTPUT_FILE = "ejecutar-grupos-child.yml"

# Variables que los jobs necesitan. Este job corre un nivel arriba (child 1)
# y SI las tiene; pero el child pipeline que se genera aqui (child 2) NO las
# hereda, asi que se escriben explicitamente en el YAML generado.
# ACCESS_TOKEN no se incluye a proposito (es secreto; viene de las variables
# de CI/CD del proyecto y esta disponible en todos los niveles).
PROPAGATED_VARS = (
    "DATOS_ORQUESTADOR_PROJECT_ID",
    "DATOS_ORQUESTADOR_BRANCH",
    "GIR_DATA_DIR",
    "GIT_SSL_NO_VERIFY",
    "CAMPAIGN_SOURCE_BRANCH",
    "CAMPAIGN_TARGET_BRANCH",
    # Ajustes opcionales del monitoreo (solo se propagan si estan definidos)
    "GIR_PIPELINE_TIMEOUT",
    "GIR_PIPELINES_ESPERADOS",
    "GIR_NUEVO_PIPELINE_ESPERA",
    "GIR_CHECK_INTERVAL",
    "GIR_SAVE_RETRIES",
)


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


def resolve_gir_id():
    """
    El pipeline ya no es de Merge Request, asi que el MR de campaña abierto
    se busca por API (GitLab permite un solo MR abierto por par source/target).
    """
    mr = find_open_campaign_mr(CI_PROJECT_ID, CAMPAIGN_SOURCE_BRANCH, CAMPAIGN_TARGET_BRANCH)
    if mr is None:
        fail(
            f"No hay MR de campaña abierto ('{CAMPAIGN_SOURCE_BRANCH}' -> '{CAMPAIGN_TARGET_BRANCH}'). "
            "Corre el pipeline capturando GIR_JSON para que se cree."
        )
    print(f"MR de campaña abierto: !{mr['iid']} ({mr.get('web_url')})")
    return f"GIR-MR{mr['iid']}"


def slugify(value):
    slug = re.sub(r"[^a-z0-9._-]+", "-", str(value).lower()).strip("-._")
    return slug[:60].strip("-._") or "proyecto"


def collect_project_jobs(execution_document):
    """
    Retorna una lista de dicts {job_name, group_id, project_id, project_name}
    con UN elemento por proyecto de cada grupo, respetando el orden del JSON.
    Los nombres de job son unicos.
    """
    jobs = []
    used = set()

    for group in execution_document.get("groups", []):
        group_id = str(group.get("group_id", "")).strip()
        if not group_id:
            continue

        for project in group.get("projects", []):
            project_id = str(project.get("project_id", "")).strip()
            if not project_id:
                continue

            project_name = str(project.get("project_name") or project_id).strip()
            job_name = f"{group_id.lower()}-{slugify(project_name)}"
            if job_name in used:
                job_name = f"{group_id.lower()}-{slugify(project_name)}-{project_id}"
            used.add(job_name)

            jobs.append({
                "job_name": job_name,
                "group_id": group_id,
                "project_id": project_id,
                "project_name": project_name,
            })

    return jobs


def build_child_yaml(gir_id, project_jobs):
    """
    IMPORTANTE: un archivo de pipeline sin `rules:` en ningun lado cae
    en el comportamiento legado only:[branches, tags]. Un child
    pipeline via `trigger:` no cuenta como branch/tag pipeline, asi que
    sin `rules:` explicito GitLab excluye TODOS los jobs generados
    ("resulting pipeline would have been empty"). Por eso agregamos
    workflow:rules a nivel de archivo y rules en cada job.
    """
    tags_yaml = "[" + ", ".join(f'"{t}"' for t in RUNNER_TAGS) + "]"

    lines = [
        f"# Child pipeline generado dinamicamente para {gir_id}",
        "# Un job AUTOMATICO por cada proyecto de cada grupo.",
        "# Cada job recrea la rama GIR de su proyecto y espera el resultado",
        "# del pipeline de esa rama (success / failed).",
        "",
        "workflow:",
        "  rules:",
        "    - when: always",
        "",
        "default:",
        f"  tags: {tags_yaml}",
        "",
    ]

    propagated = [(n, os.getenv(n, "").strip()) for n in PROPAGATED_VARS]
    propagated = [(n, v) for n, v in propagated if v]
    if propagated:
        lines.append("variables:")
        for name, value in propagated:
            lines.append(f"  {name}: {json.dumps(value)}")
        lines.append("")

    lines += [
        "stages:",
        "  - ejecutar-grupos",
        "",
    ]

    for item in project_jobs:
        lines += [
            f"{item['job_name']}:",
            "  stage: ejecutar-grupos",
            "  image:",
            f"    name: {IMAGE}",
            f"  timeout: {GIR_JOB_TIMEOUT}",
            "  rules:",
            "    - when: on_success",
            "  variables:",
            f'    GIR_ID: "{gir_id}"',
            f'    ID_GROUP: "{item["group_id"]}"',
            f'    GIR_PROJECT_ID: "{item["project_id"]}"',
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
    print("Generando jobs de ejecucion por proyecto")
    print("====================================")

    gir_id = resolve_gir_id()
    print(f"GIR_ID: {gir_id}")

    campaign_path = f"{GIR_DATA_DIR}/{gir_id}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)
    if raw_existing is None:
        fail(f"No existe '{campaign_path}' en datos_orquestador. Corre primero el pipeline en modo preparar (con GIR_JSON).")

    execution_document = json.loads(raw_existing)
    project_jobs = collect_project_jobs(execution_document)

    if not project_jobs:
        fail(f"'{campaign_path}' no tiene ningun proyecto en sus grupos. Nada que generar.")

    groups = sorted({j["group_id"] for j in project_jobs})
    print(f"Grupos encontrados   : {groups}")
    print(f"Proyectos (jobs)     : {len(project_jobs)}")
    for item in project_jobs:
        print(f"  - {item['job_name']}  (proyecto {item['project_id']})")

    content = build_child_yaml(gir_id, project_jobs)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"\nArchivo generado: {OUTPUT_FILE}")
    print("")
    print(content)


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""
Pipeline GIR AUXILIAR - job "comenzar-aceptacion-merges" (MANUAL).

A diferencia de preparar-grupos-gir / comenzar-ejecucion (que corren
DENTRO del pipeline de la rama golden-image-refresh, mientras el MR gir->gir-aux
sigue abierto), este job pertenece a un pipeline DISTINTO: el "PIPELINE GIR
AUXILIAR", que solo se crea cuando ocurre un push real a la rama
golden-image-refresh-aux -- es decir, EXACTAMENTE cuando se hace el
MERGE del MR de campaña (golden-image-refresh -> golden-image-refresh-aux).

Como este pipeline es de tipo "push" (ya no hay un MR abierto en ese
momento), NO existe CI_MERGE_REQUEST_IID disponible. Por eso, para
ubicar con seguridad cual campaña procesar, este script:

  1. Busca el MR de campaña MAS RECIENTE ya fusionado
     (golden-image-refresh -> golden-image-refresh-aux).
  2. Verifica que el commit actual (CI_COMMIT_SHA) coincida EXACTAMENTE
     con el merge_commit_sha de ese MR. Esto evita que un push
     accidental cualquiera a golden-image-refresh-aux dispare
     el proceso de aceptacion de merges sin que haya ocurrido un merge
     de campaña real.
  3. Si no coincide -> termina limpio (exit 0), no es el evento
     esperado.
  4. Si coincide -> continua: lee Golden-Image-Refresh/<GIR_ID>/
     ejecuciones-pendientes.json desde datos_orquestador (fresco, sin
     cache) y genera el archivo YAML aceptar-grupos-child.yml con:

       STAGE aceptar-grupos (igual que siempre)
         - grupo-aceptar-gXX: un job por "group_id" (GIR_ID, ID_GROUP,
           resource_group "gir-datos-<GIR_ID>", script gir_aceptar_grupo.py)

       STAGE planear-seguimiento           (NUEVO, GIR_SEGUIMIENTO_DEPLOY=true)
         - plan-seguimiento-deploy: espera el pipeline que dispara el merge en
           cada proyecto y arma el child con UN JOB POR deploy-prd*
           (gir_planificar_seguimiento.py)

       STAGE seguimiento-deploy            (NUEVO)
         - trigger-seguimiento-deploy: dispara ese child (stages sala-a / sala-b),
           cuyos jobs solo vigilan el deploy y terminan en verde o rojo.

  5. Deja ese archivo como artifact para que el siguiente job
     ("trigger-aceptacion-grupos") lo dispare como child pipeline.

Es un job MANUAL (aunque el pipeline se haya disparado automaticamente
por el push del merge) para poder re-ejecutarlo las veces que haga
falta sin necesitar un nuevo merge cada vez.

El seguimiento corre solo si TODOS los grupo-aceptar-gXX terminaron bien. Si uno
falla, se corrige y se le da Retry: al pasar, el plan y el seguimiento arrancan solos.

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

IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()
RUNNER_TAGS = [t.strip() for t in os.getenv("GIR_RUNNER_TAGS", "qro").split(",") if t.strip()]

# Seguimiento de los deploy-prd* despues del merge (false = comportamiento anterior)
GIR_SEGUIMIENTO_DEPLOY = os.getenv("GIR_SEGUIMIENTO_DEPLOY", "true").strip().lower() in ("true", "1", "yes")
# Timeout del job que planifica (espera a que aparezcan los deploy-prd* en cada proyecto)
GIR_PLAN_JOB_TIMEOUT = os.getenv("GIR_PLAN_JOB_TIMEOUT", "1h").strip()

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

OUTPUT_FILE = "aceptar-grupos-child.yml"

GIR_REANUDAR = os.getenv(
    "GIR_REANUDAR", "false"
).strip().lower() in ("true", "1", "yes")

GIR_REANUDAR_ID = os.getenv(
    "GIR_REANUDAR_ID", ""
).strip()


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
    """Busca el MR de campaña MAS RECIENTE ya fusionado para ese par source/target."""
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({
        "state": "merged", "source_branch": source_branch, "target_branch": target_branch,
        "per_page": 1, "order_by": "updated_at", "sort": "desc",
    })
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests?{params}"
    status, body = api_request("GET", url)
    if status != 200:
        fail(f"Error buscando MR fusionado ({source_branch} -> {target_branch}) en {project_id}: HTTP {status} - {body}")
    if isinstance(body, list) and body:
        return body[0]
    return None


def resolve_gir_id():
    """
    Este job pertenece al PIPELINE GIR AUXILIAR: solo debe actuar
    cuando el pipeline actual corresponde EXACTAMENTE al push generado
    por el merge real del MR de campaña. Se verifica comparando
    CI_COMMIT_SHA contra el merge_commit_sha del MR fusionado mas
    reciente.
    """
    pipeline_source = os.getenv("CI_PIPELINE_SOURCE", "").strip()
    current_branch = os.getenv("CI_COMMIT_BRANCH", "").strip()
    current_sha = os.getenv("CI_COMMIT_SHA", "").strip()

    if pipeline_source != "push":
        fail(
            "Este job pertenece al pipeline GIR AUXILIAR y solo debe correr "
            f"por un push real a '{CAMPAIGN_TARGET_BRANCH}'. "
            f"Se recibio CI_PIPELINE_SOURCE='{pipeline_source}'."
        )

    if current_branch != CAMPAIGN_TARGET_BRANCH:
        fail(
            f"Este push no es sobre la rama esperada. Se esperaba "
            f"'{CAMPAIGN_TARGET_BRANCH}', se recibio '{current_branch}'."
        )

    mr = find_latest_merged_merge_request(CI_PROJECT_ID, CAMPAIGN_SOURCE_BRANCH, CAMPAIGN_TARGET_BRANCH)
    if mr is None:
        fail(
            f"No hay ningun MR fusionado ({CAMPAIGN_SOURCE_BRANCH} -> {CAMPAIGN_TARGET_BRANCH}) "
            "todavia. No hay ninguna campaña aprobada que procesar."
        )

    merge_sha = mr.get("merge_commit_sha")

    if not current_sha or not merge_sha or current_sha != merge_sha:

        if GIR_REANUDAR:
            if not GIR_REANUDAR_ID:
                fail("GIR_REANUDAR=true pero GIR_REANUDAR_ID esta vacio")

            print("====================================")
            print("REANUDACION CONTROLADA ACTIVADA")
            print(f"GIR_ID: {GIR_REANUDAR_ID}")
            print(f"Commit actual: {current_sha}")
            print(f"Merge commit original: {merge_sha or '?'}")
            print("====================================")

            return GIR_REANUDAR_ID

        print(
            f"Este push (sha={current_sha or '?'}) NO corresponde al merge_commit_sha "
            f"del MR de campaña mas reciente !{mr['iid']} "
            f"(merge_commit_sha={merge_sha or '?'}). "
            "No es el evento de merge de campaña esperado; no se genera nada."
        )
        sys.exit(0)

    print(
        f"Verificado: este push SI corresponde al merge "
        f"del MR de campaña !{mr['iid']}"
    )

    return f"GIR-MR{mr['iid']}"



def build_child_yaml(gir_id, group_ids):
    tags_yaml = "[" + ", ".join(f'"{t}"' for t in RUNNER_TAGS) + "]"

    stages = ["aceptar-grupos"]
    if GIR_SEGUIMIENTO_DEPLOY:
        stages += ["planear-seguimiento", "seguimiento-deploy"]

    lines = [
        f"# Child pipeline generado dinamicamente para {gir_id}",
        "# Un job por cada grupo: acepta (aprueba + mergea) los MRs",
        "# individuales de los proyectos de ese grupo.",
        "",
        "workflow:",
        "  rules:",
        "    - when: always",
        "",
        "default:",
        f"  tags: {tags_yaml}",
        "",
        "stages:",
    ]
    lines += [f"  - {s}" for s in stages]
    lines.append("")

    for group_id in group_ids:
        job_name = f"grupo-aceptar-{group_id.lower()}"
        lines += [
            f"{job_name}:",
            "  stage: aceptar-grupos",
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
            "    - python3 scripts/gir_aceptar_grupo.py",
            "",
        ]

    if GIR_SEGUIMIENTO_DEPLOY:
        lines += [
            "# Espera el pipeline que dispara el merge en cada proyecto y arma un job",
            "# de seguimiento por cada deploy-prd* (stages sala-a / sala-b).",
            "plan-seguimiento-deploy:",
            "  stage: planear-seguimiento",
            "  image:",
            f"    name: {IMAGE}",
            f"  timeout: {GIR_PLAN_JOB_TIMEOUT}",
            "  rules:",
            "    - when: on_success",
            "  variables:",
            f'    GIR_ID: "{gir_id}"',
            "  script:",
            "    - python3 --version",
            "    - python3 scripts/gir_planificar_seguimiento.py",
            "  artifacts:",
            "    paths:",
            "      - seguimiento-deploy-child.yml",
            "    expire_in: 1 day",
            "",
            "trigger-seguimiento-deploy:",
            "  stage: seguimiento-deploy",
            "  needs:",
            "    - job: plan-seguimiento-deploy",
            "      artifacts: true",
            "  rules:",
            "    - when: on_success",
            "  trigger:",
            "    include:",
            "      - artifact: seguimiento-deploy-child.yml",
            "        job: plan-seguimiento-deploy",
            "    strategy: depend",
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
    print("Generando jobs de aceptacion de merges por grupo")
    print("(PIPELINE GIR AUXILIAR)")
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
    print(f"Seguimiento de deploy-prd*: {'SI' if GIR_SEGUIMIENTO_DEPLOY else 'NO (GIR_SEGUIMIENTO_DEPLOY=false)'}")

    content = build_child_yaml(gir_id, group_ids)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"\nArchivo generado: {OUTPUT_FILE}")
    print("")
    print(content)


if __name__ == "__main__":
    main()

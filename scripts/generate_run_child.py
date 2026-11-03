#!/usr/bin/env python3
"""
Genera run-child.yml (child pipeline de launch-environment).

En rama dev/qa:
  - Sin MR abierto -> run-{rama}-environment + rerun-pendings
                      + tracking de despliegues (plan-deploy-tracking, run-deploy-tracking)
                      + create-promotion-mr
  - Con MR abierto -> rerun-pendings (manual) + create-promotion-mr
En rama main:
  - Genera ademas production-child.yml (trigger-sala-a / trigger-sala-b)
"""
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request
import urllib.error
from validar_input import parse_input

CI_COMMIT_BRANCH = os.getenv("CI_COMMIT_BRANCH", "").strip()
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()
CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()
GROUP_ID_SEARCH = os.getenv("GROUP_ID_SEARCH", "480").strip()
DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()
PENDIENTES_DIR = os.getenv("PENDIENTES_DIR", "pendientes").strip()
REPORTES_DIR = os.getenv("REPORTES_DIR", "reportes").strip()
IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()
OUTPUT_FILE = "run-child.yml"

# Seguimiento de despliegues
DEPLOY_PREFIX = os.getenv("DEPLOY_PREFIX", "deploy-").strip()
DISCOVERY_TIMEOUT = os.getenv("DISCOVERY_TIMEOUT", "1800").strip()
RUNNER_TAG = os.getenv("RUNNER_TAG", "qro").strip()

ORCH_ID_PROYECTOS = ""
PRODUCTION_CHILD_FILE = "production-child.yml"


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def has_open_mr(project_id, branch):
    """True si existe al menos un MR abierto con la rama dada como source_branch."""
    if not project_id or not branch or not CI_API_V4_URL or not ACCESS_TOKEN:
        print("WARN: No se puede consultar MRs (faltan CI_PROJECT_ID, CI_API_V4_URL o ACCESS_TOKEN)")
        return False
    encoded_id = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({"state": "opened", "source_branch": branch, "per_page": 1})
    url = f"{CI_API_V4_URL}/projects/{encoded_id}/merge_requests?{params}"
    request = urllib.request.Request(url, headers={"PRIVATE-TOKEN": ACCESS_TOKEN}, method="GET")
    try:
        with urllib.request.urlopen(request, context=ssl._create_unverified_context()) as response:
            data = json.loads(response.read().decode("utf-8"))
            return isinstance(data, list) and len(data) > 0
    except Exception as e:
        print(f"WARN: Error consultando MRs: {e}")
        return False


def _promote_block(needs_lines):
    """Job que crea el MR a la siguiente rama (dev -> qa, qa -> main)."""
    return f"""
# ─────────────────────────────────────────
# STAGE: promote
# Crea el MR a la siguiente rama solo si todo lo anterior termino bien.
# ─────────────────────────────────────────
create-promotion-mr:
  stage: promote
  image:
    name: {IMAGE}
  tags: ["{RUNNER_TAG}"]
{needs_lines}  script:
    - python3 --version
    - python3 scripts/crear_merge_request.py
"""


def _tracking_block(job_name):
    """plan-deploy-tracking genera el pipeline de seguimiento; run-deploy-tracking lo lanza."""
    return f"""
# ─────────────────────────────────────────
# STAGE: tracking-plan / tracking
# Un job por cada {DEPLOY_PREFIX}* de cada proyecto lanzado.
# ─────────────────────────────────────────
plan-deploy-tracking:
  stage: tracking-plan
  image:
    name: {IMAGE}
  tags: ["{RUNNER_TAG}"]
  needs:
    - job: {job_name}
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    TARGET_BRANCH: "{CI_COMMIT_BRANCH}"
    DEPLOY_PREFIX: "{DEPLOY_PREFIX}"
    DISCOVERY_TIMEOUT: "{DISCOVERY_TIMEOUT}"
    MONITOR_STAGE: "tracking"
    MONITOR_IMAGE: "{IMAGE}"
    WAIT_SCRIPT: "scripts/esperar_deploy_job.py"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 scripts/generar_monitores_deploy.py
  artifacts:
    paths:
      - deploy-monitors.yml
    when: always
    expire_in: 7 days

run-deploy-tracking:
  stage: tracking
  needs:
    - job: plan-deploy-tracking
      artifacts: true
  trigger:
    include:
      - artifact: deploy-monitors.yml
        job: plan-deploy-tracking
    strategy: depend
"""


def _build_full_content(job_name, pendientes_file, reportes_dir_branch):
    with_tracking = CI_COMMIT_BRANCH in ("dev", "qa")
    stages = ["run"] + (["tracking-plan", "tracking", "promote"] if with_tracking else [])
    stages_txt = "\n".join(f"  - {s}" for s in stages)
    content = f"""# Child pipeline generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Job run : {job_name}
stages:
{stages_txt}

# ─────────────────────────────────────────
# STAGE: run
# ─────────────────────────────────────────
{job_name}:
  stage: run
  image:
    name: {IMAGE}
  when: manual
  variables:
    GROUP_ID_SEARCH: "{GROUP_ID_SEARCH}"
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
    TARGET_BRANCH: "{CI_COMMIT_BRANCH}"
  script:
    - python3 --version
    - git --version
    - python3 scripts/ejecucion_ambientes_prev.py
  artifacts:
    name: "pipelines-ejecutados-{job_name}-$CI_PIPELINE_ID"
    paths:
      - pipelines_ejecutados.json
    when: always
    expire_in: 30 days

rerun-pendings:
  stage: run
  image:
    name: {IMAGE}
  needs:
    - job: {job_name}
  when: manual
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 --version
    - git --version
    - python3 scripts/reejecutar_pipelines_pendientes.py
"""
    if with_tracking:
        content += _tracking_block(job_name)
        content += _promote_block("  needs:\n    - job: run-deploy-tracking\n")
    return content


def _build_reduced_content(pendientes_file):
    # Con MR activo: no se lanzan despliegues, por eso no hay tracking.
    # allow_failure: true => el child termina en verde aunque rerun-pendings no se ejecute
    content = f"""# Child pipeline generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Modo    : reducido (MR activo - solo rerun-pendings)
stages:
  - run
  - promote

# ─────────────────────────────────────────
# STAGE: run
# ─────────────────────────────────────────
rerun-pendings:
  stage: run
  image:
    name: {IMAGE}
  when: manual
  allow_failure: true
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 --version
    - git --version
    - python3 scripts/reejecutar_pipelines_pendientes.py
"""
    if CI_COMMIT_BRANCH in ("dev", "qa"):
        content += _promote_block("  needs: []\n")
    return content


def _build_production_child(pendientes_file, reportes_dir_branch):
    """production-child.yml: trigger-sala-a, trigger-sala-b y reports-status-prod."""
    return f"""# Child pipeline de PRODUCCION generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Solo disponible cuando CI_COMMIT_BRANCH == main
stages:
  - salas
  - reports

trigger-sala-a:
  stage: salas
  image:
    name: {IMAGE}
  when: manual
  allow_failure: false
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
    SALA: "A"
    ENVIRONMENT: "produccion"
  script:
    - python3 --version
    - git --version
    - python3 scripts/ejecucion_produccion.py

trigger-sala-b:
  stage: salas
  image:
    name: {IMAGE}
  when: manual
  allow_failure: false
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
    SALA: "B"
    ENVIRONMENT: "produccion"
  script:
    - python3 --version
    - git --version
    - python3 scripts/ejecucion_produccion.py

reports-status-prod:
  stage: reports
  image:
    name: {IMAGE}
  needs:
    - job: trigger-sala-a
      optional: true
    - job: trigger-sala-b
      optional: true
  when: manual
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    REPORTES_DIR: "{reportes_dir_branch}"
    TARGET_BRANCH: "main"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 scripts/generar_reporte_status.py
"""


def main():
    if not CI_COMMIT_BRANCH:
        fail("CI_COMMIT_BRANCH esta vacio")

    global ORCH_ID_PROYECTOS
    ids = parse_input()
    ORCH_ID_PROYECTOS = ",".join(str(i) for i in ids)
    job_name = f"run-{CI_COMMIT_BRANCH}-environment"

    print("====================================")
    print("Generando child pipeline")
    print("====================================")
    print(f"Rama        : {CI_COMMIT_BRANCH}")
    print(f"Nombre job  : {job_name}")
    print(f"Archivo     : {OUTPUT_FILE}")
    print(f"Proyectos   : {len(ids)} -> {ORCH_ID_PROYECTOS}")

    pendientes_file = f"{PENDIENTES_DIR}/{CI_COMMIT_BRANCH}/ejecuciones_pendientes.json"
    reportes_dir_branch = f"{REPORTES_DIR}/{CI_COMMIT_BRANCH}"

    if CI_COMMIT_BRANCH == "main":
        print("\nRama main detectada: generando production-child.yml")
        prod_content = _build_production_child(pendientes_file, reportes_dir_branch)
        with open(PRODUCTION_CHILD_FILE, "w", encoding="utf-8") as f:
            f.write(prod_content)
        print(f"Archivo generado: {PRODUCTION_CHILD_FILE}\n")
        print(prod_content)

    if CI_COMMIT_BRANCH in ("dev", "qa"):
        mr_activo = has_open_mr(CI_PROJECT_ID, CI_COMMIT_BRANCH)
        print(f"MR activo   : {'SI' if mr_activo else 'NO'}")
        if mr_activo:
            print("Modo        : reducido (hay MR activo)")
            content = _build_reduced_content(pendientes_file)
        else:
            print("Modo        : completo (sin MR activo)")
            content = _build_full_content(job_name, pendientes_file, reportes_dir_branch)
    else:
        content = _build_full_content(job_name, pendientes_file, reportes_dir_branch)

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"Archivo generado: {OUTPUT_FILE}\n")
    print(content)


if __name__ == "__main__":
    main()

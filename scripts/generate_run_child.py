#!/usr/bin/env python3
"""
Genera run-child.yml (child pipeline de launch-environment).

En rama dev/qa (stages: build, deploy):
  - Sin MR abierto:
      build : run-{rama}-environment (automatico), rerun-pendings (manual),
              plan-deploy-tracking, create-promotion-mr
      deploy: run-deploy-tracking
  - Con MR abierto:
      build : rerun-pendings (manual), create-promotion-mr

En rama main:
  - Genera production-child.yml con UN JOB MANUAL POR PROYECTO:
      stage proyectos-sala-a : deploy-<proyecto>-sala-a   (manual)
      stage proyectos-sala-b : deploy-<proyecto>-sala-b   (manual)
      stage reports          : reports-status-prod        (manual)
    Cada job crea el pipeline de main del proyecto, dispara el deploy-prd*
    de su sala y lo monitorea hasta que termina.
"""

import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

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
PRODUCTION_CHILD_FILE = "production-child.yml"

# Seguimiento de despliegues
DEPLOY_PREFIX = os.getenv("DEPLOY_PREFIX", "deploy-").strip()
DISCOVERY_TIMEOUT = os.getenv("DISCOVERY_TIMEOUT", "1800").strip()
RUNNER_TAG = os.getenv("RUNNER_TAG", "qro").strip()

# Timeout de cada job de produccion (deploy + monitoreo)
PROD_JOB_TIMEOUT = os.getenv("PROD_JOB_TIMEOUT", "3h").strip()

ORCH_ID_PROYECTOS = ""


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


# ─────────────────────────────────────────
# GitLab helpers
# ─────────────────────────────────────────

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


def fetch_datos_ejecucion():
    """
    Lee datos_ejecucion.json del repo de datos (rama DATA_PROJECT_BRANCH)
    para saber que proyectos hay en main.sala_a / main.sala_b.
    """
    if not CI_API_V4_URL or not ACCESS_TOKEN:
        fail("Faltan CI_API_V4_URL o ACCESS_TOKEN para leer datos_ejecucion.json")

    file_path = f"{DATOS_EJECUCION_DIR}/{DATOS_EJECUCION_FILE}"
    url = (
        f"{CI_API_V4_URL}/projects/{urllib.parse.quote(str(DATA_PROJECT_ID), safe='')}"
        f"/repository/files/{urllib.parse.quote(file_path, safe='')}/raw"
        f"?ref={urllib.parse.quote(DATA_PROJECT_BRANCH, safe='')}"
    )
    request = urllib.request.Request(url, headers={"PRIVATE-TOKEN": ACCESS_TOKEN}, method="GET")
    try:
        with urllib.request.urlopen(
            request, context=ssl._create_unverified_context(), timeout=60
        ) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as e:
        fail(f"No se pudo leer {file_path} del proyecto {DATA_PROJECT_ID}: {e}")


def get_projects_by_sala(ids):
    """
    Retorna {'A': [ {id, name}, ... ], 'B': [ ... ]} filtrado por los ids
    del input (ORCH_INPUT).
    """
    datos = fetch_datos_ejecucion()
    main_section = datos.get("main", {}) if isinstance(datos, dict) else {}
    if not isinstance(main_section, dict):
        main_section = {}

    selected = {str(i).strip() for i in ids}
    result = {"A": [], "B": []}

    for sala, key in (("A", "sala_a"), ("B", "sala_b")):
        items = main_section.get(key, [])
        if not isinstance(items, list):
            continue
        seen = set()
        for item in items:
            pid = str(item.get("id", "")).strip()
            if not pid or pid in seen:
                continue
            if selected and pid not in selected:
                continue
            seen.add(pid)
            name = str(item.get("name") or item.get("path") or pid).strip()
            result[sala].append({"id": pid, "name": name})

    return result


def slugify(value):
    slug = re.sub(r"[^a-z0-9._-]+", "-", str(value).lower()).strip("-._")
    return slug or "proyecto"


# ─────────────────────────────────────────
# dev / qa
# ─────────────────────────────────────────

def _promote_block(needs_lines):
    """Job que crea el MR a la siguiente rama (dev -> qa, qa -> main)."""
    return f"""
# ─────────────────────────────────────────
# STAGE: build
# Crea el MR hacia la siguiente rama.
# ─────────────────────────────────────────
create-promotion-mr:
  stage: build
  image:
    name: {IMAGE}
  tags:
    - "{RUNNER_TAG}"
{needs_lines}  script:
    - python3 --version
    - python3 scripts/crear_merge_request.py
"""


def _tracking_block(job_name):
    """plan-deploy-tracking genera el pipeline de seguimiento; run-deploy-tracking lo lanza."""
    return f"""
# ─────────────────────────────────────────
# STAGE: build
# Genera el pipeline dinamico de tracking.
# ─────────────────────────────────────────
plan-deploy-tracking:
  stage: build
  image:
    name: {IMAGE}
  tags:
    - "{RUNNER_TAG}"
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

# ─────────────────────────────────────────
# STAGE: deploy
# Ejecuta el child pipeline de tracking.
# ─────────────────────────────────────────
run-deploy-tracking:
  stage: deploy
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
    stages = ["build", "deploy"]
    stages_txt = "\n".join(f"  - {s}" for s in stages)

    content = f"""# Child pipeline generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Job run : {job_name}

stages:
{stages_txt}

# ─────────────────────────────────────────
# STAGE: build
# Ejecuta el ambiente automaticamente.
# ─────────────────────────────────────────
{job_name}:
  stage: build
  image:
    name: {IMAGE}
  tags:
    - "{RUNNER_TAG}"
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

# ─────────────────────────────────────────
# STAGE: build
# Reejecucion manual de pipelines pendientes.
# ─────────────────────────────────────────
rerun-pendings:
  stage: build
  image:
    name: {IMAGE}
  tags:
    - "{RUNNER_TAG}"
  needs:
    - job: {job_name}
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
    content += _tracking_block(job_name)
    content += _promote_block("  needs:\n    - job: plan-deploy-tracking\n")
    return content


def _build_reduced_content(pendientes_file):
    # Con MR activo: no se lanzan despliegues, por eso no hay tracking.
    content = f"""# Child pipeline generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Modo    : reducido (MR activo - solo rerun-pendings)

stages:
  - build

# ─────────────────────────────────────────
# STAGE: build
# Reejecucion manual de pipelines pendientes.
# ─────────────────────────────────────────
rerun-pendings:
  stage: build
  image:
    name: {IMAGE}
  tags:
    - "{RUNNER_TAG}"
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


# ─────────────────────────────────────────
# Produccion
# ─────────────────────────────────────────

def _prod_project_job(job_name, stage, sala, project, pendientes_file):
    """Job manual de UN proyecto: crea pipeline, dispara deploy-prd* y monitorea."""
    return f"""
{job_name}:
  stage: {stage}
  image:
    name: {IMAGE}
  tags:
    - "{RUNNER_TAG}"
  when: manual
  allow_failure: false
  timeout: {PROD_JOB_TIMEOUT}
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{project['id']}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
    SALA: "{sala}"
    ENVIRONMENT: "produccion"
  script:
    - python3 --version
    - git --version
    - python3 scripts/ejecucion_produccion.py
"""


def _build_production_child(pendientes_file, reportes_dir_branch, projects_by_sala):
    """
    production-child.yml: un job manual por proyecto en cada sala
    + reports-status-prod.
    """
    stage_a = "proyectos-sala-a"
    stage_b = "proyectos-sala-b"

    jobs_txt = ""
    job_names = []
    used = set()

    for sala, stage in (("A", stage_a), ("B", stage_b)):
        jobs_txt += f"""
# ─────────────────────────────────────────
# STAGE: {stage}
# Un job manual por proyecto.
# ─────────────────────────────────────────
"""
        for project in projects_by_sala[sala]:
            job_name = f"deploy-{slugify(project['name'])}-sala-{sala.lower()}"
            if job_name in used:
                job_name = f"deploy-{slugify(project['name'])}-{project['id']}-sala-{sala.lower()}"
            used.add(job_name)
            job_names.append(job_name)
            jobs_txt += _prod_project_job(job_name, stage, sala, project, pendientes_file)

    needs_txt = "\n".join(
        f"    - job: {name}\n      optional: true" for name in job_names
    )

    stages = []
    if projects_by_sala["A"]:
        stages.append(stage_a)
    if projects_by_sala["B"]:
        stages.append(stage_b)
    stages.append("reports")
    stages_txt = "\n".join(f"  - {s}" for s in stages)

    return f"""# Child pipeline de PRODUCCION generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Solo disponible cuando CI_COMMIT_BRANCH == main

stages:
{stages_txt}
{jobs_txt}
# ─────────────────────────────────────────
# STAGE: reports
# ─────────────────────────────────────────
reports-status-prod:
  stage: reports
  image:
    name: {IMAGE}
  tags:
    - "{RUNNER_TAG}"
  needs:
{needs_txt}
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


# ─────────────────────────────────────────
# Main
# ─────────────────────────────────────────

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

        projects_by_sala = get_projects_by_sala(ids)
        print(f"Sala A: {[p['name'] for p in projects_by_sala['A']]}")
        print(f"Sala B: {[p['name'] for p in projects_by_sala['B']]}")

        if not projects_by_sala["A"] and not projects_by_sala["B"]:
            fail(
                "Ninguno de los id_proyectos existe en main.sala_a / main.sala_b "
                "de datos_ejecucion.json. No se genera production-child.yml"
            )

        prod_content = _build_production_child(
            pendientes_file, reportes_dir_branch, projects_by_sala
        )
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
        # En main el run-child.yml no se usa (launch-environment no corre en main),
        # pero el artifact debe existir porque el job launch lo declara.
        content = _build_full_content(job_name, pendientes_file, reportes_dir_branch)

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"Archivo generado: {OUTPUT_FILE}\n")
    print(content)


if __name__ == "__main__":
    main()
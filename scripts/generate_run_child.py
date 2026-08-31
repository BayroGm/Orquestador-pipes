#!/usr/bin/env python3
"""
Genera run-child.yml con los jobs:
  - run-{rama}-environment  (manual)
  - rerun-pendings          (manual, depende del anterior)
  - report-creates          (manual, depende de run)
  - reports-status          (manual, depende de run)
"""

import os
import sys


CI_COMMIT_BRANCH = os.getenv("CI_COMMIT_BRANCH", "").strip()

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()
GROUP_ID_SEARCH = os.getenv("GROUP_ID_SEARCH", "480").strip()
DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()
PENDIENTES_DIR = os.getenv("PENDIENTES_DIR", "pendientes").strip()
REPORTES_DIR = os.getenv("REPORTES_DIR", "reportes").strip()
IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()

OUTPUT_FILE = "run-child.yml"


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def main():
    if not CI_COMMIT_BRANCH:
        fail("CI_COMMIT_BRANCH esta vacio")

    job_name = f"run-{CI_COMMIT_BRANCH}-environment"

    print("====================================")
    print("Generando child pipeline")
    print("====================================")
    print(f"Rama        : {CI_COMMIT_BRANCH}")
    print(f"Nombre job  : {job_name}")
    print(f"Archivo     : {OUTPUT_FILE}")

    # Ruta del archivo de pendientes especifica para esta rama
    pendientes_file = f"{PENDIENTES_DIR}/{CI_COMMIT_BRANCH}/ejecuciones_pendientes.json"
    # Directorio de reportes especifico para esta rama
    reportes_dir_branch = f"{REPORTES_DIR}/{CI_COMMIT_BRANCH}"

    # En rama dev: solo reports-status (automatico) y rerun-pendings (manual)
    if CI_COMMIT_BRANCH == "dev":
        content = f"""# Child pipeline generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Modo    : solo reports-status y rerun-pendings

stages:
  - reports
  - run

# ─────────────────────────────────────────
# STAGE: reports
# ─────────────────────────────────────────

reports-status:
  stage: reports
  image:
    name: {IMAGE}
  when: on_success
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    REPORTES_DIR: "{reportes_dir_branch}"
    TARGET_BRANCH: "{CI_COMMIT_BRANCH}"
    GIT_SSL_NO_VERIFY: "true"
    FAIL_ON_PENDING: "false"
  script:
    - python3 scripts/generar_reporte_status.py

# ─────────────────────────────────────────
# STAGE: run
# ─────────────────────────────────────────

rerun-pendings:
  stage: run
  image:
    name: {IMAGE}
  needs:
    - job: reports-status
  when: manual
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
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
    else:
        content = f"""# Child pipeline generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Job run : {job_name}

stages:
  - run
  - reports

# ─────────────────────────────────────────
# STAGE: run
# ─────────────────────────────────────────

{job_name}:
  stage: run
  image:
    name: {IMAGE}
  when: on_success
  variables:
    GROUP_ID_SEARCH: "{GROUP_ID_SEARCH}"
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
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

rerun-pendings:
  stage: run
  image:
    name: {IMAGE}
  needs:
    - job: {job_name}
  when: manual
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 --version
    - git --version
    - python3 scripts/reejecutar_pipelines_pendientes.py

# ─────────────────────────────────────────
# STAGE: reports
# ─────────────────────────────────────────

report-creates:
  stage: reports
  image:
    name: {IMAGE}
  needs:
    - job: {job_name}
  when: manual
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    REPORTES_DIR: "{reportes_dir_branch}"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 --version
    - git --version
    - python3 scripts/reporte_ejecucion_ambientes_prev.py

reports-status:
  stage: reports
  image:
    name: {IMAGE}
  needs:
    - job: {job_name}
  when: manual
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    REPORTES_DIR: "{reportes_dir_branch}"
    TARGET_BRANCH: "{CI_COMMIT_BRANCH}"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 scripts/generar_reporte_status.py
"""

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"Archivo generado: {OUTPUT_FILE}")
    print("")
    print(content)


if __name__ == "__main__":
    main()

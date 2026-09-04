#!/usr/bin/env python3
"""
Genera run-child.yml con los jobs:
  - run-{rama}-environment  (on_success)
  - rerun-pendings          (manual, depende del anterior)
  - report-creates          (manual, depende de run)
  - reports-status          (manual, depende de run)

En rama dev:
  - Si NO hay MR abierto con dev como source -> 4 jobs completos (igual que otras ramas)
  - Si SI hay MR abierto con dev como source -> solo reports-status (automatico) y rerun-pendings (manual)

En rama main:
  - Genera adicionalmente el child pipeline de produccion (production-child.yml)
  - El child de produccion contiene trigger-sala-a y trigger-sala-b
  - Sala A: jobs deploy-prd* que NO terminan en 'b'
  - Sala B: jobs deploy-prd* que terminan en 'b'
"""

import json
import os
import ssl
import sys
import urllib.parse
import urllib.request
import urllib.error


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
SALA_CHILD_FILES = {"A": "sala-a-child.yml", "B": "sala-b-child.yml"}


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def has_open_mr(project_id, branch):
    """
    Retorna True si existe al menos un MR abierto con la rama dada como source_branch.
    """
    if not project_id or not branch or not CI_API_V4_URL or not ACCESS_TOKEN:
        print("WARN: No se puede consultar MRs (faltan CI_PROJECT_ID, CI_API_V4_URL o ACCESS_TOKEN)")
        return False
    encoded_id = urllib.parse.quote(str(project_id), safe="")
    params = urllib.parse.urlencode({"state": "opened", "source_branch": branch, "per_page": 1})
    url = f"{CI_API_V4_URL}/projects/{encoded_id}/merge_requests?{params}"
    headers = {"PRIVATE-TOKEN": ACCESS_TOKEN}
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, context=ssl._create_unverified_context()) as response:
            data = json.loads(response.read().decode("utf-8"))
            return isinstance(data, list) and len(data) > 0
    except Exception as e:
        print(f"WARN: Error consultando MRs: {e}")
        return False


def _build_full_content(job_name, pendientes_file, reportes_dir_branch):
    return f"""# Child pipeline generado dinamicamente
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


# ─────────────────────────────────────────
# PRODUCCION: generacion del child pipeline
# Solo se ejecuta cuando CI_COMMIT_BRANCH == "main"
# ─────────────────────────────────────────

def _build_sala_child(sala, pendientes_file):
    """
    Genera el child pipeline para una sala (A, B, ...).
    Contiene unicamente el job deploy-sala-{X} que ejecuta ejecucion_produccion.py.
    Nombre del job construido dinamicamente desde la variable SALA.
    """
    sala_lower = sala.lower()
    job_name = f"deploy-sala-{sala_lower}"
    return f"""# Child pipeline Sala {sala} generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}

stages:
  - deploy

{job_name}:
  stage: deploy
  image:
    name: {IMAGE}
  when: on_success
  allow_failure: false
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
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


def _indent(text, spaces=4):
    """Indenta cada linea de text con el numero de espacios indicado."""
    pad = " " * spaces
    return "\n".join(pad + line if line.strip() else line for line in text.splitlines())


def _build_production_child(pendientes_file, reportes_dir_branch):
    """
    Genera production-child.yml con un trigger por sala.
    Cada sala es un child pipeline independiente usando trigger: include: content:
    (YAML inline), lo que evita la limitacion de artefactos en child pipelines.
    strategy: depend garantiza que el trigger espere al child.
    """
    salas = list(SALA_CHILD_FILES.keys())
    sala_blocks = ""
    for sala in salas:
        sala_lower = sala.lower()
        sala_yaml = _build_sala_child(sala, pendientes_file)
        sala_yaml_indented = _indent(sala_yaml, 4)
        sala_blocks += f"""
trigger-sala-{sala_lower}:
  stage: salas
  needs:
    - job: launch-pipeline
  allow_failure: false
  trigger:
    include:
      - content: |
{sala_yaml_indented}
    strategy: depend
"""

    needs_blocks = ""
    for sala in salas:
        sala_lower = sala.lower()
        needs_blocks += f"    - job: trigger-sala-{sala_lower}\n      optional: true\n"

    salas_label = ", ".join(s.lower() for s in salas)

    return f"""# Child pipeline de PRODUCCION generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Solo disponible cuando CI_COMMIT_BRANCH == main
# Cada sala es un child pipeline independiente (trigger: include: content:)

stages:
  - launch
  - salas
  - reports

# ─────────────────────────────────────────
# STAGE: launch
# Nodo visual de bifurcacion: de aqui parten todas las salas en paralelo
# ─────────────────────────────────────────

launch-pipeline:
  stage: launch
  image:
    name: {IMAGE}
  when: manual
  script:
    - echo "Iniciando despliegue productivo - salas: {salas_label}"
{sala_blocks}
# ─────────────────────────────────────────
# STAGE: reports
# ─────────────────────────────────────────

reports-status-prod:
  stage: reports
  image:
    name: {IMAGE}
  needs:
{needs_blocks}  when: manual
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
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

    # ─────────────────────────────────────────
    # PRODUCCION: solo en rama main
    # ─────────────────────────────────────────
    if CI_COMMIT_BRANCH == "main":
        print("")
        print("Rama main detectada: generando child pipelines por sala")

        # Generar child pipeline por sala
        for sala, sala_file in SALA_CHILD_FILES.items():
            sala_content = _build_sala_child(sala, pendientes_file)
            with open(sala_file, "w", encoding="utf-8") as f:
                f.write(sala_content)
            print(f"Archivo generado: {sala_file}")
            print(sala_content)

        prod_content = _build_production_child(pendientes_file, reportes_dir_branch)
        with open(PRODUCTION_CHILD_FILE, "w", encoding="utf-8") as f:
            f.write(prod_content)
        print(f"Archivo generado: {PRODUCTION_CHILD_FILE}")
        print("")
        print(prod_content)

        # En rama main solo se usa production-child.yml.
        # run-child.yml se declara como artefacto pero no se dispara,
        # por eso generamos un placeholder YAML valido para evitar
        # que GitLab falle al intentar subir el artefacto.
        placeholder = (
            "# Placeholder - rama main usa production-child.yml\n"
            "stages:\n"
            "  - placeholder\n"
            "\n"
            "noop:\n"
            "  stage: placeholder\n"
            "  script:\n"
            "    - echo 'rama main: usar trigger-production'\n"
        )
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            f.write(placeholder)
        print(f"Placeholder generado: {OUTPUT_FILE}")
        return

    # ─────────────────────────────────────────
    # run-child.yml: comportamiento segun rama
    # ─────────────────────────────────────────
    if CI_COMMIT_BRANCH == "dev":
        mr_activo = has_open_mr(CI_PROJECT_ID, CI_COMMIT_BRANCH)
        print(f"MR activo   : {'SI' if mr_activo else 'NO'}")

        if mr_activo:
            print("Modo        : reducido (hay MR activo)")
            content = f"""# Child pipeline generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Modo    : reducido (MR activo - solo reports-status y rerun-pendings)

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
            print("Modo        : completo (sin MR activo)")
            content = _build_full_content(job_name, pendientes_file, reportes_dir_branch)
    else:
        content = _build_full_content(job_name, pendientes_file, reportes_dir_branch)

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"Archivo generado: {OUTPUT_FILE}")
    print("")
    print(content)

    # Generar placeholders para los child files de sala (solo usados en rama main)
    # Deben existir siempre porque estan declarados como artefactos en .gitlab-ci.yml
    sala_placeholder = (
        "# Placeholder - solo disponible en rama main\n"
        "stages:\n"
        "  - placeholder\n"
        "\n"
        "noop:\n"
        "  stage: placeholder\n"
        "  script:\n"
        "    - echo 'rama main: usar trigger-production'\n"
    )
    for sala_file in SALA_CHILD_FILES.values():
        with open(sala_file, "w", encoding="utf-8") as f:
            f.write(sala_placeholder)
        print(f"Placeholder generado: {sala_file}")


if __name__ == "__main__":
    main()

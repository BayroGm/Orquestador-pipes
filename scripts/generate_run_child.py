#!/usr/bin/env python3
"""
Genera run-child.yml con los jobs:
  - run-{rama}-environment  (on_success)
  - rerun-pendings          (manual, depende del anterior)
  - report-creates          (manual, depende de run)
  - reports-status          (manual, depende de run)

En ramas dev y qa:
  - Si NO hay MR abierto con la rama como source -> 4 jobs completos (igual que otras ramas)
  - Si SI hay MR abierto con la rama como source -> solo reports-status (automatico) y rerun-pendings (manual)

En rama main:
  - Genera adicionalmente el child pipeline de produccion (production-child.yml)
  - El child de produccion contiene un unico trigger manual 'launch-pipeline'.
  - Los jobs se separan visualmente en stages 'proyectos-sala-a' y 'proyectos-sala-b'.
"""

import json
import os
import ssl
import sys
import urllib.parse
import urllib.request
import urllib.error
import re

from validar_input import parse_input

# --- (El resto de las variables de entorno y funciones iniciales permanecen igual) ---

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
PROJECT_ID = os.getenv("PROJECT_ID", "").strip()
PROJECT_NAME = os.getenv("PROJECT_NAME", "").strip()
DEPLOY_JOB_NAME = os.getenv("DEPLOY_JOB_NAME", "").strip()

OUTPUT_FILE = "run-child.yml"
PRODUCTION_CHILD_FILE = "production-child.yml"
# Archivos placeholder requeridos como artefactos (ya no se usan como child pipelines)
SALA_CHILD_FILES = {"A": "sala-a-child.yml", "B": "sala-b-child.yml"}
# IDs de proyecto (CSV) tomados del input JSON (ORCH_INPUT). Se llena en main().
ORCH_ID_PROYECTOS = ""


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
  when: manual
  variables:
    GROUP_ID_SEARCH: "{GROUP_ID_SEARCH}"
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    REPORTES_DIR: "{REPORTES_DIR}"
    GIT_SSL_NO_VERIFY: "true"
    TARGET_BRANCH: "{CI_COMMIT_BRANCH}"
  script:
    - python3 --version
    - git --version
    - python3 scripts/ejecucion_ambientes_prev.py
  artifacts:
    when: always
    expire_in: 7 days
    paths:
      - {reportes_dir_branch}/mapa_ejecucion.json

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

# ─────────────────────────────────────────
# STAGE: reports
# ─────────────────────────────────────────

export-pipelines:
  stage: reports
  image:
    name: {IMAGE}
  needs:
    - job: {job_name}
  when: on_success
  allow_failure: true
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    TARGET_BRANCH: "{CI_COMMIT_BRANCH}"
    GIT_SSL_NO_VERIFY: "true"
  script:
    - python3 --version
    - python3 scripts/exportar_pipelines_json.py
  artifacts:
    name: "pipelines-creados-{job_name}-$CI_PIPELINE_ID"
    paths:
      - pipelines_creados.json
    when: always
    expire_in: 30 days

report-creates:
  stage: reports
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
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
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
# PRODUCCION: generacion del child pipeline por proyecto
# Solo se ejecuta cuando CI_COMMIT_BRANCH == "main"
# ─────────────────────────────────────────

def _load_datos_ejecucion():
    """
    Lee datos_ejecucion.json descargado como artefacto
    desde el job build.
    """
    local_path = os.path.join(
        DATOS_EJECUCION_DIR,
        DATOS_EJECUCION_FILE
    )

    print(f"Leyendo datos_ejecucion desde: {local_path}")

    if not os.path.isfile(local_path):
        fail(f"No se encontro el archivo requerido: {local_path}")

    try:
        with open(local_path, "r", encoding="utf-8") as file:
            datos = json.load(file)
    except json.JSONDecodeError as error:
        fail(f"JSON invalido en {local_path}: {error}")
    except OSError as error:
        fail(f"No se pudo leer {local_path}: {error}")

    if not isinstance(datos, dict):
        fail("datos_ejecucion.json debe contener un objeto JSON")

    main_section = datos.get("main")

    if not isinstance(main_section, dict):
        fail("datos_ejecucion.json no contiene una seccion 'main' valida")

    sala_a = main_section.get("sala_a", [])
    sala_b = main_section.get("sala_b", [])

    if not isinstance(sala_a, list):
        fail("main.sala_a debe ser una lista")

    if not isinstance(sala_b, list):
        fail("main.sala_b debe ser una lista")

    # Filtro por ORCH_INPUT (id_proyectos): solo se generan jobs de deploy
    # para esos proyectos. La separacion Sala A / Sala B no cambia.
    if ORCH_ID_PROYECTOS:
        ids_pedidos = {i.strip() for i in ORCH_ID_PROYECTOS.split(",") if i.strip()}
        sala_a = [p for p in sala_a if str(p.get("id", "")).strip() in ids_pedidos]
        sala_b = [p for p in sala_b if str(p.get("id", "")).strip() in ids_pedidos]
        main_section["sala_a"] = sala_a
        main_section["sala_b"] = sala_b

        ids_en_salas = {
            str(p.get("id", "")).strip() for p in sala_a + sala_b
        }
        faltantes = sorted(ids_pedidos - ids_en_salas)
        print(f"Filtro id_proyectos activo: {sorted(ids_pedidos)}")
        if faltantes:
            print(f"WARN: IDs de ORCH_INPUT que NO existen en main.sala_a/sala_b: {faltantes}")
        if not ids_en_salas:
            fail(
                "Ninguno de los id_proyectos existe en main.sala_a/sala_b de "
                "datos_ejecucion.json. No se genera production-child.yml."
            )

    print(f"Proyectos Sala A: {len(sala_a)}")
    print(f"Proyectos Sala B: {len(sala_b)}")

    return datos

def _sanitize_job_name(name):
    """
    Convierte un nombre de proyecto en un nombre de job valido para GitLab CI.
    Solo letras, numeros y guiones. Max 63 caracteres.
    """
    name = str(name).lower().strip()
    name = re.sub(r"[^a-z0-9-]+", "-", name)
    name = name.strip("-")[:63]
    return name or "proyecto"


def _indent(text, spaces=4):
    """Indenta cada linea de text con el numero de espacios indicado."""
    pad = " " * spaces
    return "\n".join(pad + line if line.strip() else line for line in text.splitlines())


def _build_proyecto_jobs(proyecto, sala, pendientes_file):
    """
    Genera los jobs de deploy reales para un proyecto.
    Retorna (texto_yaml, lista_nombres_de_jobs).
    """
    clusters = proyecto.get("clusters", [])
    if not clusters:
        clusters = [{"name_job": f"deploy-{sala.lower()}"}]

    nombre_proyecto = str(proyecto.get("name", "proyecto")).strip()
    project_id = str(proyecto.get("id", "")).strip()
    project_path = str(proyecto.get("path", "")).strip()

    jobs_text = ""
    job_names = []

    # Se asigna el job al stage de su sala correspondiente
    stage_name = f"proyectos-sala-{sala.lower()}"

    for cluster in clusters:
        cluster_job_name = str(
            cluster.get("name_job", f"deploy-{sala.lower()}")
        ).strip()

        unique_job_name = (
            f"deploy-{_sanitize_job_name(nombre_proyecto)}"
            f"-sala-{sala.lower()}"
            f"-{_sanitize_job_name(cluster_job_name)}"
        )

        jobs_text += f"""
{unique_job_name}:
  stage: {stage_name}
  needs:
    - job: launch-pipeline
      artifacts: true
  image:
    name: {IMAGE}
  when: manual
  allow_failure: true # Permitir que fallos individuales no detengan toda la sala
  variables:
    DATA_PROJECT_ID: "{DATA_PROJECT_ID}"
    DATA_PROJECT_BRANCH: "{DATA_PROJECT_BRANCH}"
    DATOS_EJECUCION_DIR: "{DATOS_EJECUCION_DIR}"
    DATOS_EJECUCION_FILE: "{DATOS_EJECUCION_FILE}"
    PENDIENTES_FILE: "{pendientes_file}"
    GIT_SSL_NO_VERIFY: "true"
    SALA: "{sala}"
    ENVIRONMENT: "produccion"
    PROJECT_ID: "{project_id}"
    PROJECT_NAME: "{nombre_proyecto}"
    PROJECT_PATH: "{project_path}"
    DEPLOY_JOB_NAME: "{cluster_job_name}"
  script:
    - python3 --version
    - git --version
    - python3 scripts/ejecucion_produccion.py
"""
        job_names.append(unique_job_name)

    return jobs_text, job_names


def _build_production_child(pendientes_file, reportes_dir_branch):
    """
    Genera production-child.yml con un unico punto de entrada manual
    y stages separados para cada sala.
    """
    datos = _load_datos_ejecucion()
    main_section = datos.get("main", {})

    sala_a_jobs_text, sala_a_job_names = "", []
    proyectos_a = main_section.get("sala_a", [])
    if isinstance(proyectos_a, list):
        for proyecto in proyectos_a:
            jobs_text, job_names = _build_proyecto_jobs(proyecto, "A", pendientes_file)
            sala_a_jobs_text += jobs_text
            sala_a_job_names.extend(job_names)

    sala_b_jobs_text, sala_b_job_names = "", []
    proyectos_b = main_section.get("sala_b", [])
    if isinstance(proyectos_b, list):
        for proyecto in proyectos_b:
            jobs_text, job_names = _build_proyecto_jobs(proyecto, "B", pendientes_file)
            sala_b_jobs_text += jobs_text
            sala_b_job_names.extend(job_names)

    all_job_names = sala_a_job_names + sala_b_job_names
    n_proyectos = len(all_job_names)

    # IDs unicos de proyecto (Sala A + Sala B): launch-pipeline crea UN pipeline
    # por proyecto; los jobs de deploy lo reutilizan y buscan su job ahi.
    launch_ids = []
    for proyecto in (
        (proyectos_a if isinstance(proyectos_a, list) else [])
        + (proyectos_b if isinstance(proyectos_b, list) else [])
    ):
        pid = str(proyecto.get("id", "")).strip()
        if pid and pid not in launch_ids:
            launch_ids.append(pid)
    launch_ids_csv = ",".join(launch_ids)

    report_needs_blocks = "".join(f"    - job: {j}\n      optional: true\n" for j in all_job_names) if all_job_names else "    []"

    return f"""# Child pipeline de PRODUCCION generado dinamicamente
# Rama    : {CI_COMMIT_BRANCH}
# Jobs deploy: {n_proyectos}

stages:
  - launch
  - proyectos-sala-a
  - proyectos-sala-b
  - reports

# ─────────────────────────────────────────
# STAGE: launch (Punto de entrada unico)
# ─────────────────────────────────────────

launch-pipeline:
  stage: launch
  image:
    name: {IMAGE}
  when: on_success
  variables:
    LAUNCH_PROJECT_IDS: "{launch_ids_csv}"
    LAUNCHED_PIPELINES_FILE: "launched_pipelines.json"
    GIT_SSL_NO_VERIFY: "true"
    ENVIRONMENT: "produccion"
  script:
    - 'echo "Iniciando despliegue productivo para todas las salas..."'
    - 'echo "Proyectos Sala A: {len(sala_a_job_names)}"'
    - 'echo "Proyectos Sala B: {len(sala_b_job_names)}"'
    - python3 --version
    - python3 scripts/lanzar_pipelines_produccion.py
  artifacts:
    when: always
    expire_in: 1 day
    paths:
      - launched_pipelines.json

# ─────────────────────────────────────────
# STAGE: proyectos-sala-a
# ─────────────────────────────────────────
{sala_a_jobs_text or ''}
# ─────────────────────────────────────────
# STAGE: proyectos-sala-b
# ─────────────────────────────────────────
{sala_b_jobs_text or ''}
# ─────────────────────────────────────────
# STAGE: reports
# ─────────────────────────────────────────

reports-status-prod:
  stage: reports
  image:
    name: {IMAGE}
  needs:
{report_needs_blocks}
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

        # Generar placeholders para sala-a/b-child.yml (declarados como artefactos)
        sala_placeholder = (
            "# Placeholder - logica de proyectos embebida en production-child.yml\n"
            "stages:\n  - placeholder\nnoop:\n  stage: placeholder\n"
            "  script:\n    - echo 'placeholder'\n"
        )
        for sala_file in SALA_CHILD_FILES.values():
            with open(sala_file, "w", encoding="utf-8") as f:
                f.write(sala_placeholder)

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
    if CI_COMMIT_BRANCH in ("dev", "qa"):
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
    ORCH_ID_PROYECTOS: "{ORCH_ID_PROYECTOS}"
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

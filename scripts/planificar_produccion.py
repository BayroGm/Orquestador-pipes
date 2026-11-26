#!/usr/bin/env python3
"""
Produccion - job "plan-produccion".

Corre dentro de production-child.yml (el hijo que dispara launch-production).
Arma UN JOB POR CADA deploy-prd* de cada proyecto, agrupados por sala, para que
GitLab muestre un boton de play por job y uno por stage (sala-a / sala-b).

Que hace:
  1. Lee main.sala_a y main.sala_b de datos_ejecucion.json (repo de datos) y se
     queda con los proyectos de ORCH_ID_PROYECTOS (si viene vacio, todos).
  2. Por cada proyecto toma el pipeline MAS RECIENTE de la rama PROD_BRANCH
     (ignora los pipelines hijos) y busca ahi los jobs deploy-prd*, tambien
     dentro de su pipeline hijo (bridges, hasta PROD_DEPTH niveles; por defecto
     1: el hijo "Launch" donde viven los deploy-prd*).
     Solo usa ese pipeline: nunca un pipeline viejo con deploys pendientes.
     Si el pipeline aun esta corriendo y no muestra los deploy-prd*, espera
     hasta GIR_PLAN_TIMEOUT segundos.
  3. Genera produccion-seguimiento-child.yml con un job por deploy-prd*:
       stage sala-a     -> deploy-prd...       (todo lo que NO trae "sb")
       stage sala-b     -> deploy-prdsb...     (el nombre trae "sb")
       stage sin-deploy -> proyecto sin pipeline o sin deploy-prd* (aviso, no bloquea)
     Los jobs de sala son MANUALES y llevan needs: [] (cada sala corre sola).
     Cada uno ejecuta scripts/esperar_deploy_job.py con PLAY_JOB=true:
     hace play al deploy-prd* si esta en manual y lo vigila hasta que termine.

Variantes de nombre (todo en minusculas):
  - prefijo : deploy-prd, deploy_prd, deployprd       (PROD_DEPLOY_REGEX)
  - sala B  : el resto del nombre contiene "sb"        (PROD_SALA_B_MARCAS, coma)
              deploy-prdsb-1, deploy-prd-sb-2, deploy-prd4sb, DEPLOY_PRD_SB_1
  - opcional: PROD_SALA_B_TERMINA_B=true tambien manda a B los que terminan en
              "b" (deploy-prd4b), como lo hacia ejecucion_produccion.py.

Solo libreria estandar.
"""
import json
import os
import re
import shlex
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()

DATA_PROJECT_ID = os.getenv("DATA_PROJECT_ID", "7126").strip()
DATA_PROJECT_BRANCH = os.getenv("DATA_PROJECT_BRANCH", "main").strip()
DATOS_EJECUCION_DIR = os.getenv("DATOS_EJECUCION_DIR", "datos_ejecucion").strip()
DATOS_EJECUCION_FILE = os.getenv("DATOS_EJECUCION_FILE", "datos_ejecucion.json").strip()

ORCH_ID_PROYECTOS = {x.strip() for x in os.getenv("ORCH_ID_PROYECTOS", "").split(",") if x.strip()}

PROD_BRANCH = os.getenv("PROD_BRANCH", "main").strip()
IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()
RUNNER_TAG = os.getenv("RUNNER_TAG", "qro").strip()
PROD_JOB_TIMEOUT = os.getenv("PROD_JOB_TIMEOUT", "3h").strip()

DEPLOY_REGEX = os.getenv("PROD_DEPLOY_REGEX", r"^deploy[-_]?prd").strip()
SALA_B_MARCAS = [m.strip().lower() for m in os.getenv("PROD_SALA_B_MARCAS", "sb").split(",") if m.strip()]
SALA_B_TERMINA_B = os.getenv("PROD_SALA_B_TERMINA_B", "false").strip().lower() in ("true", "1", "yes")

MAX_DEPTH = int(os.getenv("PROD_DEPTH", "1"))
PLAN_TIMEOUT = int(os.getenv("GIR_PLAN_TIMEOUT", "1800"))
PLAN_INTERVAL = int(os.getenv("GIR_PLAN_INTERVAL", "15"))
STABLE_POLLS = int(os.getenv("GIR_PLAN_STABLE_POLLS", "2"))

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

OUTPUT_FILE = "produccion-seguimiento-child.yml"
TERMINAL_PIPELINE = {"success", "failed", "canceled", "cancelled", "skipped"}
CHILD_SOURCES = {"parent_pipeline", "pipeline"}

# El child que se genera NO hereda variables de este job: las necesarias se escriben
# en el YAML. ACCESS_TOKEN no se incluye (es secreto y existe en todos los niveles).
PROPAGATED_VARS = (
    "GIT_SSL_NO_VERIFY",
    "CHECK_INTERVAL",
    "TRACE_LINES",
    "MAX_ERRORS",
    "MAX_PLAY_ERRORS",
)

PREFIX_RE = re.compile(DEPLOY_REGEX, re.IGNORECASE)


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def is_deploy_job(job_name):
    return bool(PREFIX_RE.match(str(job_name)))


def classify_sala(job_name):
    """A | B. B si lo que sigue al prefijo deploy-prd trae una marca (por defecto 'sb')."""
    name = str(job_name).lower()
    match = PREFIX_RE.match(name)
    rest = name[match.end():] if match else name
    if any(mark in rest for mark in SALA_B_MARCAS):
        return "B"
    if SALA_B_TERMINA_B and rest.endswith("b"):
        return "B"
    return "A"


def slugify(value):
    slug = re.sub(r"[^a-z0-9._-]+", "-", str(value).lower()).strip("-._")
    return slug[:60].strip("-._") or "proyecto"


# ─────────────────────────────────────────
# API (nunca termina el script: devuelve codigo + cuerpo)
# ─────────────────────────────────────────

def api(path, params=None, raw=False):
    url = f"{CI_API_V4_URL}/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"PRIVATE-TOKEN": ACCESS_TOKEN})
    try:
        with urllib.request.urlopen(request, context=SSL_CONTEXT, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
            return response.status, (body if raw else json.loads(body or "null"))
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def paged(path, params=None):
    items, page = [], 1
    while True:
        query = dict(params or {})
        query.update({"per_page": 100, "page": page})
        code, data = api(path, query)
        if code != 200 or not isinstance(data, list):
            return code, None
        items.extend(data)
        if len(data) < 100:
            return 200, items
        page += 1


def collect_jobs(project_id, pipeline_id, depth=0, seen=None):
    """Jobs del pipeline y de sus pipelines hijos (bridges) hasta MAX_DEPTH. None si GitLab fallo."""
    seen = seen if seen is not None else set()
    key = (str(project_id), str(pipeline_id))
    if key in seen:
        return []
    seen.add(key)

    _code, items = paged(f"projects/{project_id}/pipelines/{pipeline_id}/jobs")
    if items is None:
        return None
    jobs = []
    for job in items:
        job["_project_id"] = project_id
        job["_pipeline_id"] = (job.get("pipeline") or {}).get("id") or pipeline_id
        job["_depth"] = depth
        jobs.append(job)

    if depth < MAX_DEPTH:
        _code, bridges = paged(f"projects/{project_id}/pipelines/{pipeline_id}/bridges")
        if bridges is None:
            return None
        for bridge in bridges:
            downstream = bridge.get("downstream_pipeline") or {}
            if not downstream.get("id"):
                continue
            sub = collect_jobs(downstream.get("project_id", project_id), downstream["id"], depth + 1, seen)
            if sub is None:
                return None
            jobs.extend(sub)
    return jobs


def latest_root(project_id):
    """
    Pipeline raiz mas reciente de PROD_BRANCH (los pipelines hijos tambien salen en la
    API y suelen tener el id mas alto: se descartan por 'source').
    Retorna (pipeline | None, ok). ok=False si GitLab fallo.
    """
    code, data = api(f"projects/{project_id}/pipelines",
                     {"ref": PROD_BRANCH, "order_by": "id", "sort": "desc", "per_page": 20})
    if code != 200 or not isinstance(data, list):
        return None, False
    for pipeline in data:
        if str(pipeline.get("source") or "") in CHILD_SOURCES:
            continue
        return pipeline, True
    return None, True


def pick_best(matches):
    return min(matches, key=lambda j: (j["_depth"], -int(j["id"])))


def discover(project_id):
    """
    deploy-prd* del pipeline mas reciente.
    Retorna (jobs | None si GitLab fallo, definitivo_sin_deploy, motivo, root_id).
    """
    root, ok = latest_root(project_id)
    if not ok:
        return None, False, "", None
    if root is None:
        return [], True, f"No hay pipelines en la rama '{PROD_BRANCH}'", None

    jobs = collect_jobs(project_id, root["id"])
    if jobs is None:
        return None, False, "", root["id"]

    by_name = {}
    for job in jobs:
        if is_deploy_job(job.get("name", "")):
            by_name.setdefault(job["name"], []).append(job)
    if by_name:
        return [pick_best(v) for _n, v in sorted(by_name.items())], False, "", root["id"]

    if str(root.get("status", "")).lower() not in TERMINAL_PIPELINE:
        return [], False, "", root["id"]
    return [], True, (f"El pipeline #{root['id']} de '{PROD_BRANCH}' termino ({root.get('status')}) "
                      f"y no tiene jobs deploy-prd*"), root["id"]


# ─────────────────────────────────────────
# Proyectos (datos_ejecucion.json)
# ─────────────────────────────────────────

def fetch_projects():
    file_path = f"{DATOS_EJECUCION_DIR}/{DATOS_EJECUCION_FILE}"
    code, body = api(
        f"projects/{urllib.parse.quote(str(DATA_PROJECT_ID), safe='')}/repository/files/"
        f"{urllib.parse.quote(file_path, safe='')}/raw",
        {"ref": DATA_PROJECT_BRANCH}, raw=True)
    if code != 200 or not body:
        fail(f"No se pudo leer {file_path} del proyecto {DATA_PROJECT_ID}@{DATA_PROJECT_BRANCH} (HTTP {code})")
    try:
        datos = json.loads(body)
    except ValueError:
        fail(f"{file_path} no es un JSON valido")

    main_section = datos.get("main", {}) if isinstance(datos, dict) else {}
    found, in_data = [], set()
    for key in ("sala_a", "sala_b"):
        items = main_section.get(key, []) if isinstance(main_section, dict) else []
        for item in items or []:
            pid = str(item.get("id", "")).strip()
            if not pid:
                continue
            in_data.add(pid)
            if ORCH_ID_PROYECTOS and pid not in ORCH_ID_PROYECTOS:
                continue
            if any(p["project_id"] == pid for p in found):
                continue
            found.append({
                "project_id": pid,
                "project_name": str(item.get("name") or item.get("path") or pid).strip(),
                "jobs": [], "done": False, "stable": 0, "reason": "",
            })

    if ORCH_ID_PROYECTOS:
        missing = sorted(ORCH_ID_PROYECTOS - in_data)
        if missing:
            print(f"AVISO: IDs de ORCH_INPUT que NO estan en main.sala_a/sala_b: {missing}")
    else:
        print("AVISO: ORCH_ID_PROYECTOS vacio -> se toman TODOS los proyectos de main.sala_a / sala_b")
    if not found:
        fail("No hay proyectos que planificar: ningun id_proyectos existe en main.sala_a / main.sala_b")
    return found


def plan_projects(projects):
    """Espera hasta que cada proyecto tenga sus deploy-prd* (o se agote el tiempo)."""
    start = time.time()
    pending = list(projects)

    while pending:
        elapsed = int(time.time() - start)
        for p in pending:
            jobs, final, reason, _root_id = discover(p["project_id"])
            if jobs is None:
                continue
            if jobs:
                signature = [(j["name"], j["id"]) for j in jobs]
                if signature == [(j["name"], j["id"]) for j in p["jobs"]]:
                    p["stable"] += 1
                else:
                    p["jobs"], p["stable"] = jobs, 1
                    print(f"  [{p['project_id']}] {p['project_name']}: "
                          f"{', '.join(j['name'] for j in jobs)} (elapsed={elapsed}s)")
                if p["stable"] >= STABLE_POLLS:
                    p["done"] = True
            elif final:
                p["done"] = True
                p["reason"] = reason

        pending = [p for p in pending if not p["done"]]
        if not pending:
            break
        if time.time() - start >= PLAN_TIMEOUT:
            for p in pending:
                p["done"] = True
                if not p["jobs"]:
                    p["reason"] = f"No aparecieron jobs deploy-prd* en {PLAN_TIMEOUT}s"
            print(f"AVISO: se agoto GIR_PLAN_TIMEOUT ({PLAN_TIMEOUT}s) con proyectos sin resolver")
            break
        sys.stdout.flush()
        time.sleep(PLAN_INTERVAL)


# ─────────────────────────────────────────
# YAML
# ─────────────────────────────────────────

def q(value):
    return json.dumps(str(value), ensure_ascii=False)


def build_child_yaml(projects):
    entries = []   # (stage, job_name, variables | None, motivo | None)
    used = set()

    def unique(base, project_id):
        name = base
        if name in used:
            name = f"{base}-{project_id}"
        used.add(name)
        return name

    for p in projects:
        slug = slugify(p["project_name"])
        if p["jobs"]:
            for job in p["jobs"]:
                sala = classify_sala(job["name"])
                variables = {
                    "PROJECT_ID": str(job["_project_id"]),
                    "PIPELINE_ID": str(job["_pipeline_id"]),
                    "JOB_ID": str(job["id"]),
                    "JOB_NAME": job["name"],
                    "PROJECT_NAME": p["project_name"],
                    "PLAY_JOB": "true",
                }
                entries.append((f"sala-{sala.lower()}", unique(f"{slug}-{slugify(job['name'])}", p["project_id"]),
                                variables, None))
        else:
            entries.append(("sin-deploy", unique(f"{slug}-sin-deploy-prd", p["project_id"]), None,
                            p["reason"] or "No se encontraron jobs deploy-prd*"))

    stage_order = [s for s in ("sala-a", "sala-b", "sin-deploy") if any(e[0] == s for e in entries)]

    lines = [
        "# Child pipeline de PRODUCCION generado dinamicamente",
        f"# Rama de los proyectos: {PROD_BRANCH}",
        "# Un job por cada deploy-prd*, agrupado por sala. Los jobs de sala son MANUALES:",
        "# play por job o por stage. Al darle play hacen play al deploy-prd* (si esta en",
        "# manual) y lo vigilan hasta que termine (scripts/esperar_deploy_job.py).",
        "",
        "workflow:",
        "  rules:",
        "    - when: always",
        "",
        "default:",
        f'  tags: ["{RUNNER_TAG}"]',
        "",
    ]
    propagated = [(n, os.getenv(n, "").strip()) for n in PROPAGATED_VARS]
    propagated = [(n, v) for n, v in propagated if v]
    if propagated:
        lines.append("variables:")
        lines += [f"  {n}: {q(v)}" for n, v in propagated]
        lines.append("")

    lines.append("stages:")
    lines += [f"  - {s}" for s in stage_order]
    lines.append("")

    for stage in stage_order:
        for _stage, job_name, variables, motivo in [e for e in entries if e[0] == stage]:
            lines += [f"{job_name}:", f"  stage: {stage}", "  image:", f"    name: {IMAGE}"]
            if variables is not None:
                lines += [
                    f"  timeout: {PROD_JOB_TIMEOUT}",
                    "  needs: []",
                    "  rules:",
                    "    - when: manual",
                    "  allow_failure: false",
                    "  variables:",
                ]
                lines += [f"    {k}: {q(v)}" for k, v in variables.items()]
                lines += ["  script:", "    - python3 --version", "    - python3 scripts/esperar_deploy_job.py", ""]
            else:
                lines += [
                    "  needs: []",
                    "  rules:",
                    "    - when: on_success",
                    "  allow_failure: true",
                    "  script:",
                    f"    - {q('echo ' + shlex.quote('AVISO: ' + motivo))}",
                    f"    - {q('echo ' + shlex.quote('No hay nada que desplegar para este proyecto. Si es un error, vuelve a lanzar launch-production.'))}",
                    "    - exit 1",
                    "",
                ]
    return "\n".join(lines), entries


def main():
    for name, value in (("CI_API_V4_URL", CI_API_V4_URL), ("ACCESS_TOKEN", ACCESS_TOKEN),
                        ("DATA_PROJECT_ID", DATA_PROJECT_ID)):
        if not value:
            fail(f"{name} esta vacio")
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    print("====================================")
    print("Planificando seguimiento de produccion")
    print("====================================")
    print(f"Rama de produccion : {PROD_BRANCH}")
    print(f"Marcas de sala B   : {SALA_B_MARCAS}{' + terminan en b' if SALA_B_TERMINA_B else ''}")

    projects = fetch_projects()
    print(f"Proyectos          : {len(projects)}")
    for p in projects:
        print(f"  - [{p['project_id']}] {p['project_name']}")
    print(f"\nBuscando los deploy-prd* del ultimo pipeline de '{PROD_BRANCH}' (max {PLAN_TIMEOUT}s)...")

    plan_projects(projects)
    content, entries = build_child_yaml(projects)

    print("\n=== Seguimiento planificado ===")
    for stage, job_name, variables, motivo in entries:
        extra = f"pipeline {variables['PIPELINE_ID']}" if variables else f"AVISO: {motivo}"
        print(f"  {stage:10} {job_name:40} {extra}")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"\nArchivo generado: {OUTPUT_FILE}\n")
    print(content)


if __name__ == "__main__":
    main()

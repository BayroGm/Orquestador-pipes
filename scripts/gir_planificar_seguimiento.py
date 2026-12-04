#!/usr/bin/env python3
"""
Pipeline GIR AUXILIAR - job "plan-seguimiento-deploy".

Corre dentro del child pipeline "aceptar-grupos-child.yml", DESPUES de los jobs
grupo-aceptar-gXX (solo si todos terminaron bien). Recibe GIR_ID.

Que hace:
  1. Lee Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json y toma los
     proyectos con status "merged" y su merge_commit_sha.
  2. Por cada proyecto espera a que exista el pipeline del merge en su rama
     principal (se filtra por commit Y por rama) y a que aparezcan sus deploy-prd*.
     Los deploy-prd* NO estan en el pipeline del proyecto: los crea el job
     deploy_stage por curl en el proyecto 1035. Se correlaciona cada proyecto con
     SU pipeline de 1035 usando las variables que deploy_stage imprime en su trace
     (ARTIFACT, ISNAME, IMAGE_DESTINO). Si no hay coincidencia clara, no adivina.
  3. Genera seguimiento-deploy-child.yml con UN JOB POR CADA deploy-prd*:
       stage sala-a    -> deploy-prd...  (todo lo que no contiene "prdsb")
       stage sala-b    -> deploy-prdsb... (marca configurable: GIR_SALA_B_MARCA)
       stage sin-deploy -> proyectos sin deploy-prd* o sin merge_commit_sha
  4. Deja el YAML como artifact para "trigger-seguimiento-deploy".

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
from datetime import datetime, timedelta, timezone

CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
GIR_ID = os.getenv("GIR_ID", "").strip()
DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()
IMAGE = os.getenv("CI_JOB_IMAGE", "quay.ocp.banorte.com/base/helm:git").strip()
RUNNER_TAGS = [t.strip() for t in os.getenv("GIR_RUNNER_TAGS", "qro").split(",") if t.strip()]
GIR_JOB_TIMEOUT = os.getenv("GIR_DEPLOY_JOB_TIMEOUT", "3h").strip()
# true: los jobs de sala son manuales (boton de play por job y por stage)
SEGUIMIENTO_MANUAL = os.getenv("GIR_SEGUIMIENTO_MANUAL", "true").strip().lower() in ("true", "1", "yes")
DEPLOY_PREFIX = os.getenv("GIR_DEPLOY_PREFIX", "deploy-prd").strip().lower()
SALA_B_MARCA = os.getenv("GIR_SALA_B_MARCA", "prdsb").strip().lower()
MAX_DEPTH = int(os.getenv("GIR_DEPLOY_DEPTH", "1"))
PLAN_TIMEOUT = int(os.getenv("GIR_PLAN_TIMEOUT", "1800"))
PLAN_INTERVAL = int(os.getenv("GIR_PLAN_INTERVAL", "15"))
STABLE_POLLS = int(os.getenv("GIR_PLAN_STABLE_POLLS", "2"))
FILTRAR_REF = os.getenv("GIR_DEPLOY_FILTRAR_REF", "true").strip().lower() in ("true", "1", "yes")
GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

OUTPUT_FILE = "seguimiento-deploy-child.yml"
TERMINAL_PIPELINE = {"success", "failed", "canceled", "cancelled", "skipped"}

# Este job corre en el child 1; el child 2 que genera NO hereda variables, asi que
# las necesarias se escriben en el YAML. ACCESS_TOKEN no se incluye (es secreto y
# esta disponible en todos los niveles).
PROPAGATED_VARS = (
    "GIT_SSL_NO_VERIFY",
    "GIR_DEPLOY_PREFIX",
    "GIR_SALA_B_MARCA",
    "GIR_DEPLOY_DEPTH",
    "GIR_DEPLOY_FILTRAR_REF",
    "GIR_DEPLOY_PLAY",
    "GIR_DEPLOY_TIMEOUT",
    "GIR_DEPLOY_CHECK_INTERVAL",
    "GIR_DEPLOY_DESCUBRIR_TIMEOUT",
    "GIR_DEPLOY_MAX_ERRORS",
    "GIR_DEPLOY_TRACE_LINES",
    "GIR_TRIGGER_JOB_NAME",
    "GIR_TRIGGER_PROJECT_ID",
    "GIR_TRIGGER_REF",
    "GIR_TRIGGER_WINDOW_BEFORE",
    "GIR_TRIGGER_WINDOW_AFTER",
    "GIR_TRIGGER_TIME_ONLY_SECONDS",
)


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def classify_sala(job_name):
    return "B" if SALA_B_MARCA and SALA_B_MARCA in str(job_name).lower() else "A"


def is_deploy_job(job_name):
    return str(job_name).lower().startswith(DEPLOY_PREFIX)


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


# ─────────────────────────────────────────
# Pipeline de deploy disparado por curl (deploy_stage -> proyecto 1035)
# ─────────────────────────────────────────
# deploy_stage NO usa trigger: nativo, asi que no aparece en /bridges y su trace
# NO trae la respuesta del curl. Lo que SI trae son los echo de sus variables
# (ARTIFACT, ISNAME, IMAGE_DESTINO...), que el curl manda al pipeline de 1035.
# Se busca en 1035 el pipeline cuyas variables coinciden con esas. Si no hay una
# coincidencia clara NO se adivina: se devuelve None.
TRIGGER_JOB_NAME = os.getenv("GIR_TRIGGER_JOB_NAME", "deploy_stage").strip()
TRIGGER_PROJECT_ID = os.getenv("GIR_TRIGGER_PROJECT_ID", "1035").strip()
TRIGGER_REF = os.getenv("GIR_TRIGGER_REF", "main").strip()
TRIGGER_MATCH_KEYS = ("ARTIFACT", "ISNAME", "IMAGE_DESTINO", "VERSION")
TRIGGER_WINDOW_BEFORE = int(os.getenv("GIR_TRIGGER_WINDOW_BEFORE", "600"))
TRIGGER_WINDOW_AFTER = int(os.getenv("GIR_TRIGGER_WINDOW_AFTER", "900"))
TRIGGER_TIME_ONLY_SECONDS = int(os.getenv("GIR_TRIGGER_TIME_ONLY_SECONDS", "30"))

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TRIGGER_CACHE = {}
_PIPELINE_VARS_CACHE = {}


def _parse_ts(value):
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def _trace_variables(trace):
    """Lee lineas tipo 'variables[ISNAME]=valor' / 'variable[IMAGE_DESTINO]=valor'."""
    found = {}
    for line in ANSI_RE.sub("", trace).splitlines():
        match = re.search(r"variables?\[([A-Za-z0-9_]+)\]=(.*)$", line.strip())
        if match:
            value = match.group(2).strip()
            if value:
                found[match.group(1)] = value  # gana la ultima aparicion
    return found


def _pipeline_variables(project_id, pipeline_id):
    """{KEY: value} de un pipeline, o None si GitLab no deja leerlas (permisos)."""
    key = (str(project_id), str(pipeline_id))
    if key in _PIPELINE_VARS_CACHE:
        return _PIPELINE_VARS_CACHE[key]
    code, data = api(f"projects/{project_id}/pipelines/{pipeline_id}/variables")
    if code != 200 or not isinstance(data, list):
        return None  # no se cachea: puede ser un fallo temporal
    result = {str(v.get("key")): str(v.get("value", "")) for v in data}
    _PIPELINE_VARS_CACHE[key] = result
    return result


def _candidate_pipelines(job):
    """Pipelines de 1035 creados cerca del deploy_stage, del mas nuevo al mas viejo."""
    started = _parse_ts(job.get("started_at")) or _parse_ts(job.get("created_at"))
    finished = _parse_ts(job.get("finished_at")) or started
    code, pipelines = api(
        f"projects/{TRIGGER_PROJECT_ID}/pipelines",
        {"ref": TRIGGER_REF, "order_by": "id", "sort": "desc", "per_page": 100},
    )
    if code != 200 or not isinstance(pipelines, list):
        print(f"WARN: no se pudieron listar pipelines del proyecto {TRIGGER_PROJECT_ID} (HTTP {code})")
        return None, finished
    selected = []
    for pipeline in pipelines:
        created = _parse_ts(pipeline.get("created_at"))
        if started and created:
            if created < started - timedelta(seconds=TRIGGER_WINDOW_BEFORE):
                continue
            if finished and created > finished + timedelta(seconds=TRIGGER_WINDOW_AFTER):
                continue
        selected.append(pipeline)
    return selected, finished


def find_triggered_pipeline_from_deploy_stage(project_id, jobs):
    """
    Pipeline de 1035 que creo ESTE deploy_stage. Retorna
    {"project_id", "pipeline_id"} o None (nunca adivina).
    """
    deploy_jobs = [j for j in jobs if j.get("name") == TRIGGER_JOB_NAME and j.get("id")]
    deploy_jobs.sort(key=lambda j: int(j["id"]), reverse=True)

    for job in deploy_jobs:
        cache_key = (str(project_id), str(job["id"]))
        if cache_key in _TRIGGER_CACHE:
            return _TRIGGER_CACHE[cache_key]

        code, trace = api(f"projects/{project_id}/jobs/{job['id']}/trace", raw=True)
        if code != 200 or not trace:
            print(f"WARN: no se pudo leer el trace de {TRIGGER_JOB_NAME} project={project_id} job={job['id']} HTTP={code}")
            continue
        wanted = {k: v for k, v in _trace_variables(trace).items() if k in TRIGGER_MATCH_KEYS}
        print(f"{TRIGGER_JOB_NAME} project={project_id} job={job['id']}: variables en trace = {wanted or 'ninguna'}")

        candidates, finished = _candidate_pipelines(job)
        if not candidates:
            print(f"WARN: sin pipelines candidatos en {TRIGGER_PROJECT_ID} para {TRIGGER_JOB_NAME} job={job['id']}")
            continue

        chosen = None
        readable = False
        if wanted:
            matches = []
            for pipeline in candidates:
                variables = _pipeline_variables(TRIGGER_PROJECT_ID, pipeline["id"])
                if variables is None:
                    continue
                readable = True
                if all(variables.get(k) == v for k, v in wanted.items()):
                    matches.append(pipeline)
            if matches:
                chosen = max(matches, key=lambda p: int(p["id"]))  # reintento mas nuevo
                print(f"  coincidencia por variables: {len(matches)} pipeline(s); se usa {chosen['id']}")

        if chosen is None and not readable:
            # Sin permiso para leer variables (o sin variables en el trace): solo por tiempo,
            # y unicamente si hay UN candidato claro.
            near = []
            for pipeline in candidates:
                created = _parse_ts(pipeline.get("created_at"))
                if created and finished and abs((created - finished).total_seconds()) <= TRIGGER_TIME_ONLY_SECONDS:
                    near.append(pipeline)
            if len(near) == 1:
                chosen = near[0]
                print(f"  coincidencia solo por tiempo (+-{TRIGGER_TIME_ONLY_SECONDS}s): pipeline {chosen['id']}")
            else:
                print(f"  WARN: no se puede correlacionar con certeza ({len(near)} candidatos por tiempo); no se adivina")

        if chosen is None:
            print(f"  WARN: ningun pipeline de {TRIGGER_PROJECT_ID} coincide con {TRIGGER_JOB_NAME} job={job['id']}")
            continue

        result = {"project_id": str(TRIGGER_PROJECT_ID), "pipeline_id": str(chosen["id"])}
        _TRIGGER_CACHE[cache_key] = result
        print(f"Pipeline exacto de {TRIGGER_JOB_NAME}: source_project={project_id} source_job={job['id']} "
              f"-> deploy_project={TRIGGER_PROJECT_ID} deploy_pipeline={chosen['id']} status={chosen.get('status')}")
        return result

    return None


def collect_jobs(project_id, pipeline_id, depth=0, seen=None):
    """
    Jobs del pipeline, de sus pipelines hijos (bridges) y del pipeline disparado
    por curl desde deploy_stage, hasta MAX_DEPTH. Retorna None si GitLab fallo.
    """
    seen = seen if seen is not None else set()
    project_id = str(project_id)
    pipeline_id = str(pipeline_id)
    key = (project_id, pipeline_id)
    if key in seen:
        return []
    seen.add(key)

    code, items = paged(f"projects/{project_id}/pipelines/{pipeline_id}/jobs")
    if items is None:
        print(f"WARN: no se pudieron consultar jobs de project={project_id} pipeline={pipeline_id} HTTP={code}")
        return None

    jobs = []
    for job in items:
        job["_project_id"] = project_id
        job["_depth"] = depth
        jobs.append(job)

    if depth < MAX_DEPTH:
        code, bridges = paged(f"projects/{project_id}/pipelines/{pipeline_id}/bridges")
        for bridge in (bridges or []):
            downstream = bridge.get("downstream_pipeline") or {}
            if not downstream.get("id"):
                continue
            sub = collect_jobs(downstream.get("project_id", project_id), downstream["id"], depth + 1, seen)
            if sub is None:
                return None
            jobs.extend(sub)

        triggered = find_triggered_pipeline_from_deploy_stage(project_id, jobs)
        if triggered:
            sub = collect_jobs(triggered["project_id"], triggered["pipeline_id"], depth + 1, seen)
            if sub is None:
                return None
            jobs.extend(sub)

    return jobs


def list_roots(project_id, sha, ref=""):
    params = {"sha": sha, "order_by": "id", "sort": "desc", "per_page": 10}
    if ref and FILTRAR_REF:
        params["ref"] = ref
    code, data = api(f"projects/{project_id}/pipelines", params)
    if code != 200 or not isinstance(data, list):
        return None
    return data


def discover(project_id, sha, ref=""):
    """
    deploy-prd* del pipeline mas nuevo que los tenga.
    Retorna (nombres | None si GitLab fallo, sin_deploy_definitivo).
    """
    roots = list_roots(project_id, sha, ref)
    if roots is None:
        return None, False
    for root in roots:
        jobs = collect_jobs(project_id, root["id"])
        if jobs is None:
            return None, False
        names = {j["name"] for j in jobs if is_deploy_job(j.get("name", ""))}
        if names:
            return sorted(names), False
        if str(root.get("status", "")).lower() not in TERMINAL_PIPELINE:
            return [], False
    return [], bool(roots)


def get_file(project_id, file_path, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_path = urllib.parse.quote(file_path, safe="")
    code, body = api(f"projects/{encoded_project}/repository/files/{encoded_path}/raw", {"ref": ref}, raw=True)
    if code == 404:
        return None
    if code != 200:
        fail(f"Error leyendo '{file_path}' en proyecto {project_id}@{ref}: HTTP {code}")
    return body


def get_mr_info(project_id, mr_iid):
    """(merge_commit_sha, target_branch) del MR del proyecto; ("", "") si GitLab no responde."""
    code, body = api(f"projects/{project_id}/merge_requests/{mr_iid}")
    if code != 200 or not isinstance(body, dict):
        return "", ""
    sha = str(body.get("merge_commit_sha") or body.get("squash_commit_sha") or "")
    return sha, str(body.get("target_branch") or "")


# ─────────────────────────────────────────
# Campaña
# ─────────────────────────────────────────
def merged_projects(doc):
    projects = []
    for group in doc.get("groups", []):
        for p in group.get("projects", []):
            if p.get("status") != "merged":
                continue
            mr = p.get("merge_request") or {}
            sha = str(mr.get("merge_commit_sha") or "")
            ref = ""
            if mr.get("iid"):
                mr_sha, ref = get_mr_info(p["project_id"], mr["iid"])
                sha = sha or mr_sha
            # La rama destino del MR es la rama principal del proyecto; si el MR no
            # responde, se usa la default_branch guardada al preparar la campaña.
            ref = ref or str(p.get("default_branch") or "")
            projects.append({
                "group_id": str(group.get("group_id", "")),
                "project_id": str(p["project_id"]),
                "project_name": str(p.get("project_name") or p["project_id"]),
                "sha": sha,
                "ref": ref,
                "names": [],
                "done": False,
                "stable": 0,
                "reason": "",
            })
    return projects


def plan_projects(projects):
    """Espera hasta que cada proyecto tenga sus deploy-prd* (o se agote el tiempo)."""
    start = time.time()
    pending = [p for p in projects if p["sha"]]
    for p in projects:
        if not p["sha"]:
            p["done"] = True
            p["reason"] = "El MR esta mergeado pero GitLab no devolvio merge_commit_sha"
    while pending:
        elapsed = int(time.time() - start)
        for p in pending:
            names, final = discover(p["project_id"], p["sha"], p["ref"])
            if names is None:
                continue
            if names:
                if names == p["names"]:
                    p["stable"] += 1
                else:
                    p["names"], p["stable"] = names, 1
                    print(f"  [{p['project_id']}] {p['project_name']}: {', '.join(names)} (elapsed={elapsed}s)")
                if p["stable"] >= STABLE_POLLS:
                    p["done"] = True
            elif final:
                p["done"] = True
                p["reason"] = f"El pipeline del merge {p['sha'][:8]} termino y no tiene jobs {DEPLOY_PREFIX}*"
        pending = [p for p in pending if not p["done"]]
        if not pending:
            break
        if time.time() - start >= PLAN_TIMEOUT:
            for p in pending:
                p["done"] = True
                if not p["names"]:
                    p["reason"] = f"No aparecieron jobs {DEPLOY_PREFIX}* en {PLAN_TIMEOUT}s"
            print(f"AVISO: se agoto GIR_PLAN_TIMEOUT ({PLAN_TIMEOUT}s) con proyectos sin resolver")
            break
        sys.stdout.flush()
        time.sleep(PLAN_INTERVAL)


# ─────────────────────────────────────────
# YAML
# ─────────────────────────────────────────
def q(value):
    return json.dumps(str(value), ensure_ascii=False)


def build_child_yaml(gir_id, projects):
    tags_yaml = "[" + ", ".join(f'"{t}"' for t in RUNNER_TAGS) + "]"
    jobs = []  # (stage, job_name, variables{})
    used = set()

    def unique(base, project_id):
        name = base
        if name in used:
            name = f"{base}-{project_id}"
        used.add(name)
        return name

    for p in projects:
        base_vars = {
            "GIR_ID": gir_id,
            "GIR_PROJECT_ID": p["project_id"],
            "PROJECT_NAME": p["project_name"],
        }
        slug = slugify(p["project_name"])
        if p["names"]:
            for name in p["names"]:
                sala = classify_sala(name)
                variables = dict(base_vars, MERGE_SHA=p["sha"], MERGE_REF=p["ref"], DEPLOY_JOB_NAME=name, DEPLOY_SALA=sala)
                jobs.append((f"sala-{sala.lower()}", unique(f"{slug}-{slugify(name)}", p["project_id"]), variables))
        elif p["sha"]:
            # Sin deploy-prd* todavia: el job vuelve a buscarlos (sirve para el retry)
            variables = dict(base_vars, MERGE_SHA=p["sha"], MERGE_REF=p["ref"], MOTIVO_AVISO=p["reason"])
            jobs.append(("sin-deploy", unique(f"{slug}-sin-deploy-prd", p["project_id"]), variables))
        else:
            variables = dict(base_vars, MOTIVO_FALLO=p["reason"])
            jobs.append(("sin-deploy", unique(f"{slug}-sin-merge-sha", p["project_id"]), variables))

    stage_order = [s for s in ("sala-a", "sala-b", "sin-deploy") if any(j[0] == s for j in jobs)]
    lines = [
        f"# Child pipeline generado dinamicamente para {gir_id}",
        "# Un job de SEGUIMIENTO por cada deploy-prd* de cada proyecto mergeado,",
        "# agrupado por sala.",
        (
            "# Los jobs de sala son MANUALES: play por job o por stage. Al darle play hacen"
            if SEGUIMIENTO_MANUAL else
            "# Los jobs de sala arrancan solos."
        ),
        "# play al deploy-prd* (si esta en manual) y lo vigilan hasta que termine.",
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
            lines.append(f"  {name}: {q(value)}")
        lines.append("")
    lines.append("stages:")
    lines += [f"  - {s}" for s in stage_order]
    lines.append("")

    for stage in stage_order:
        manual = SEGUIMIENTO_MANUAL and stage in ("sala-a", "sala-b")
        for _stage, job_name, variables in [j for j in jobs if j[0] == stage]:
            lines += [
                f"{job_name}:",
                f"  stage: {stage}",
                "  image:",
                f"    name: {IMAGE}",
                f"  timeout: {GIR_JOB_TIMEOUT}",
                "  needs: []",
                "  rules:",
                "    - when: manual" if manual else "    - when: on_success",
            ]
            if manual:
                lines.append("      allow_failure: false")
            lines.append("  variables:")
            lines += [f"    {k}: {q(v)}" for k, v in variables.items() if v != ""]
            lines += [
                "  script:",
                "    - python3 --version",
                "    - python3 scripts/gir_seguir_deploy.py",
                "",
            ]
    return "\n".join(lines), jobs


def main():
    for name, value in (("CI_API_V4_URL", CI_API_V4_URL), ("ACCESS_TOKEN", ACCESS_TOKEN),
                        ("GIR_ID", GIR_ID), ("DATOS_ORQUESTADOR_PROJECT_ID", DATOS_ORQUESTADOR_PROJECT_ID)):
        if not value:
            fail(f"{name} esta vacio")
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    print("====================================")
    print(f"Planificando seguimiento de deploys de {GIR_ID}")
    print("====================================")

    campaign_path = f"{GIR_DATA_DIR}/{GIR_ID}/ejecuciones-pendientes.json"
    raw = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)
    if raw is None:
        fail(f"No existe '{campaign_path}' en datos_orquestador")

    projects = merged_projects(json.loads(raw))
    if not projects:
        fail("No hay proyectos con status 'merged' en la campaña: nada que seguir.")

    print(f"Proyectos mergeados: {len(projects)}")
    for p in projects:
        print(f"  - [{p['project_id']}] {p['project_name']} (merge {p['sha'][:8] or 'sin sha'} en '{p['ref'] or 'cualquier rama'}')")

    print(f"\nEsperando los {DEPLOY_PREFIX}* de cada proyecto (max {PLAN_TIMEOUT}s)...")
    plan_projects(projects)

    content, jobs = build_child_yaml(GIR_ID, projects)

    print("\n=== Seguimiento planificado ===")
    print(f"Jobs de sala: {'MANUALES (play por job / por stage)' if SEGUIMIENTO_MANUAL else 'automaticos'}")
    for stage, job_name, variables in jobs:
        print(f"  {stage:10} {job_name}")
    for p in projects:
        if not p["names"] and p["reason"]:
            print(f"  AVISO [{p['project_id']}] {p['project_name']}: {p['reason']}")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"\nArchivo generado: {OUTPUT_FILE}\n")
    print(content)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Pipeline GIR AUXILIAR - job "plan-seguimiento-deploy".

Corre dentro del child pipeline "aceptar-grupos-child.yml", DESPUES de los jobs
grupo-aceptar-gXX (solo si todos terminaron bien). Recibe GIR_ID.

Que hace:
  1. Lee Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json y toma los
     proyectos con status "merged" y su merge_commit_sha.
  2. Por cada proyecto espera a que exista el pipeline del merge en su rama
     principal (la rama destino del MR, ej: main: se filtra por commit Y por
     rama) y a que aparezcan sus deploy-prd* (estan en el pipeline hijo
     "Launch", no en el raiz). Espera hasta GIR_PLAN_TIMEOUT segundos.
  3. Genera seguimiento-deploy-child.yml con UN JOB POR CADA deploy-prd*:
       stage sala-a -> deploy-prd...        (todo lo que no contiene "prdsb")
       stage sala-b -> deploy-prdsb...      (marca configurable: GIR_SALA_B_MARCA)
       stage sin-deploy -> proyectos sin deploy-prd* o sin merge_commit_sha
                           (falla con el motivo; un retry vuelve a buscarlos)
     Los jobs de sala son MANUALES (GIR_SEGUIMIENTO_MANUAL=true, por defecto):
     GitLab muestra el boton de play en cada job y en el stage (play de todos).
     Al darle play, el job hace play al deploy-prd* del proyecto y lo vigila
     (gir_seguir_deploy.py). Con GIR_SEGUIMIENTO_MANUAL=false arrancan solos
     y solo vigilan.
     Llevan needs: [] para poder ejecutarse sin esperar a los demas.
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
def downstream_project_id(downstream, fallback_project_id):
    """
    Obtiene el project_id real de un downstream multi-project.

    GitLab normalmente devuelve project_id, pero si no viene, se obtiene
    desde web_url consultando el proyecto por su path.
    """
    project_id = downstream.get("project_id")

    if project_id:
        return str(project_id)

    web_url = str(downstream.get("web_url") or "")

    if "/-/pipelines/" not in web_url:
        print(
            f"WARN: downstream pipeline {downstream.get('id')} "
            f"sin project_id ni web_url utilizable; "
            f"se usara proyecto origen {fallback_project_id}"
        )
        return str(fallback_project_id)

    project_path = urllib.parse.urlparse(web_url).path
    project_path = project_path.split("/-/pipelines/", 1)[0].strip("/")

    if not project_path:
        return str(fallback_project_id)

    encoded_path = urllib.parse.quote(project_path, safe="")
    code, project = api(f"projects/{encoded_path}")

    if code == 200 and isinstance(project, dict) and project.get("id"):
        print(
            f"Downstream multi-project resuelto: "
            f"pipeline={downstream.get('id')} "
            f"project_path={project_path} "
            f"project_id={project['id']}"
        )
        return str(project["id"])

    print(
        f"WARN: no se pudo resolver el proyecto downstream "
        f"'{project_path}' (HTTP {code}); "
        f"se usara proyecto origen {fallback_project_id}"
    )

    return str(fallback_project_id)


def find_triggered_pipeline_from_deploy_stage(project_id, jobs):
    """
    deploy_stage dispara por curl un pipeline en el proyecto 1035.
    Como no usa trigger: de GitLab, no aparece en /bridges.

    Se obtiene el pipeline downstream buscando el pipeline mas reciente
    del proyecto 1035 disparado despues del deploy_stage.
    """

    for job in jobs:
        if job.get("name") != "deploy_stage":
            continue

        print(
            f"Encontrado deploy_stage: job={job.get('id')} "
            f"status={job.get('status')}"
        )

        # Produccion: deploy_stage dispara al proyecto 1035.
        deploy_project_id = "1035"

        code, pipelines = api(
            f"projects/{deploy_project_id}/pipelines",
            {
                "ref": "main",
                "order_by": "id",
                "sort": "desc",
                "per_page": 20,
            },
        )

        if code != 200 or not isinstance(pipelines, list):
            print(
                f"WARN: no se pudieron consultar pipelines "
                f"del proyecto {deploy_project_id}"
            )
            return None

        if not pipelines:
            print(
                f"WARN: proyecto {deploy_project_id} no tiene "
                "pipelines candidatos"
            )
            return None

        # Para la prueba tomamos el pipeline mas reciente.
        pipeline = pipelines[0]

        print(
            f"Pipeline deploy encontrado: "
            f"project={deploy_project_id}, "
            f"pipeline={pipeline.get('id')}, "
            f"status={pipeline.get('status')}"
        )

        return {
            "project_id": deploy_project_id,
            "pipeline_id": pipeline.get("id"),
        }

    return None

def find_triggered_pipeline_from_deploy_stage(project_id, jobs):
    """
    Obtiene el pipeline exacto disparado por deploy_stage.

    deploy_stage ejecuta curl contra:
        /api/v4/projects/1035/trigger/pipeline

    Como es un curl y no un trigger: nativo, el downstream no aparece
    en /bridges. La respuesta JSON del curl queda en el trace del job
    y contiene el id real del pipeline creado.
    """

    deploy_project_id = "1035"

    for job in jobs:
        if job.get("name") != "deploy_stage":
            continue

        job_id = job.get("id")

        if not job_id:
            continue

        print(
            f"Encontrado deploy_stage: "
            f"project={project_id}, "
            f"job={job_id}, "
            f"status={job.get('status')}"
        )

        code, trace = api(
            f"projects/{project_id}/jobs/{job_id}/trace",
            raw=True,
        )

        if code != 200 or not trace:
            print(
                f"WARN: no se pudo leer el trace de deploy_stage "
                f"project={project_id}, job={job_id}, HTTP={code}"
            )
            continue

        # La respuesta de POST /trigger/pipeline contiene al menos:
        # {"id": 616216, ..., "project_id": 1035, ...}
        #
        # Se buscan todas las coincidencias y se utiliza la última,
        # porque la respuesta del curl aparece al final del script.
        matches = re.findall(
            r'\{[^{}]*'
            r'"id"\s*:\s*(\d+)'
            r'[^{}]*'
            r'"project_id"\s*:\s*(\d+)'
            r'[^{}]*\}',
            trace,
            flags=re.DOTALL,
        )

        candidates = [
            (pipeline_id, detected_project_id)
            for pipeline_id, detected_project_id in matches
            if str(detected_project_id) == deploy_project_id
        ]

        if not candidates:
            # Fallback por si GitLab devuelve project_id antes de id.
            reverse_matches = re.findall(
                r'\{[^{}]*'
                r'"project_id"\s*:\s*(\d+)'
                r'[^{}]*'
                r'"id"\s*:\s*(\d+)'
                r'[^{}]*\}',
                trace,
                flags=re.DOTALL,
            )

            candidates = [
                (pipeline_id, detected_project_id)
                for detected_project_id, pipeline_id in reverse_matches
                if str(detected_project_id) == deploy_project_id
            ]

        if not candidates:
            print(
                f"WARN: el trace de deploy_stage job={job_id} "
                f"no contiene la respuesta del pipeline disparado "
                f"en el proyecto {deploy_project_id}"
            )
            continue

        pipeline_id, detected_project_id = candidates[-1]

        # Validar que el pipeline realmente existe en 1035.
        pipeline_code, pipeline = api(
            f"projects/{detected_project_id}/pipelines/{pipeline_id}"
        )

        if pipeline_code != 200 or not isinstance(pipeline, dict):
            print(
                f"WARN: el pipeline detectado "
                f"project={detected_project_id}, pipeline={pipeline_id} "
                f"no pudo validarse, HTTP={pipeline_code}"
            )
            continue

        print(
            f"Pipeline exacto disparado por deploy_stage: "
            f"source_project={project_id}, "
            f"source_job={job_id}, "
            f"deploy_project={detected_project_id}, "
            f"deploy_pipeline={pipeline_id}, "
            f"status={pipeline.get('status')}"
        )

        return {
            "project_id": str(detected_project_id),
            "pipeline_id": str(pipeline_id),
        }

    return None

def collect_jobs(project_id, pipeline_id, depth=0, seen=None):
    seen = seen if seen is not None else set()

    project_id = str(project_id)
    pipeline_id = str(pipeline_id)

    key = (project_id, pipeline_id)

    if key in seen:
        return []

    seen.add(key)

    code, items = paged(
        f"projects/{project_id}/pipelines/{pipeline_id}/jobs"
    )

    if items is None:
        print(
            f"WARN: no se pudieron consultar jobs de "
            f"project={project_id}, pipeline={pipeline_id}, HTTP={code}"
        )
        return None

    print(
        f"Explorando project={project_id}, "
        f"pipeline={pipeline_id}, "
        f"depth={depth}, jobs={len(items)}"
    )

    jobs = []

    for job in items:
        job["_project_id"] = project_id
        job["_depth"] = depth
        jobs.append(job)

    if depth < MAX_DEPTH:
        # Downstreams creados mediante trigger: nativo.
        code, bridges = paged(
            f"projects/{project_id}/pipelines/{pipeline_id}/bridges"
        )

        if bridges is None:
            print(
                f"WARN: no se pudieron consultar bridges de "
                f"project={project_id}, pipeline={pipeline_id}, HTTP={code}"
            )
            bridges = []

        print(
            f"Bridges encontrados en project={project_id}, "
            f"pipeline={pipeline_id}: {len(bridges)}"
        )

        for bridge in bridges:
            downstream = bridge.get("downstream_pipeline") or {}

            downstream_pipeline_id = downstream.get("id")

            if not downstream_pipeline_id:
                continue

            downstream_project_id = downstream.get(
                "project_id",
                project_id,
            )

            sub = collect_jobs(
                downstream_project_id,
                downstream_pipeline_id,
                depth + 1,
                seen,
            )

            if sub is None:
                return None

            jobs.extend(sub)

        # Pipeline disparado mediante curl por deploy_stage.
        triggered = find_triggered_pipeline_from_deploy_stage(
            project_id,
            jobs,
        )

        if triggered:
            sub = collect_jobs(
                triggered["project_id"],
                triggered["pipeline_id"],
                depth + 1,
                seen,
            )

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

    jobs = []   # (stage, job_name, variables{})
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
                lines.append("  allow_failure: false")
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

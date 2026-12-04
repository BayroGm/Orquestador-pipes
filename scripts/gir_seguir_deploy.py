#!/usr/bin/env python3
"""
Pipeline GIR AUXILIAR - job de SEGUIMIENTO de un deploy-prd* (uno por job).

Lo genera gir_planificar_seguimiento.py dentro del child pipeline
"seguimiento-deploy", agrupado por stage (sala-a / sala-b). El job es MANUAL:
GitLab muestra el boton de play en cada job y en el stage (play de todos).

Al darle play este job:
  1. Busca el deploy-prd* en el pipeline del merge del proyecto (rama principal).
  2. Si el deploy-prd* esta en "manual", le hace PLAY (una sola vez).
     Si ya esta corriendo, terminado o reintentado, NO le hace play.
  3. Lo vigila hasta que termine: success -> verde | failed / canceled /
     skipped -> rojo.

Variables:
  GIR_PROJECT_ID   project_id del proyecto de aplicacion
  MERGE_SHA        commit del merge del MR GIR en la rama principal del proyecto
  MERGE_REF        (opcional) rama destino del MR (ej: main). Si viene, solo se
                   consideran pipelines de ESA rama con ese commit
                   (GIR_DEPLOY_FILTRAR_REF=false lo desactiva)
  DEPLOY_JOB_NAME  (opcional) nombre del job a vigilar (ej: deploy-prd-8)
                   Si falta, descubre los deploy-prd* del proyecto y vigila todos.
  DEPLOY_SALA      A | B (solo informativo en el log)
  PROJECT_NAME     (opcional) nombre del proyecto para el log
  MOTIVO_FALLO     (opcional) si viene, el job solo imprime el motivo y falla
  MOTIVO_AVISO     (opcional) aviso del planificador, solo se imprime
  GIR_DEPLOY_PLAY  true (por defecto) | false -> con false NO hace play: espera
                   a que alguien ejecute el deploy-prd* a mano y solo lo vigila

Como encuentra el job (se recalcula en CADA consulta, por eso un RETRY del job
vuelve a tomar el estado actual sin recordar nada):
  1. Pipelines del proyecto con sha == MERGE_SHA (y rama == MERGE_REF).
  2. Jobs de ese pipeline y de sus pipelines hijos (bridges) hasta
     GIR_DEPLOY_DEPTH niveles.
  3. NUEVO: el job "deploy_stage" dispara por curl (no por trigger:) el pipeline
     de deploy en el proyecto 1035. Ese pipeline NO aparece en /bridges, asi que
     se lee la respuesta JSON del curl desde el trace de deploy_stage para
     obtener el pipeline EXACTO que ese job creo.
  4. Si hay varios jobs con ese nombre se toma el mas superficial y mas nuevo.
  5. Si el pipeline mas nuevo todavia no termino y aun no tiene el job, espera.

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
GIR_PROJECT_ID = os.getenv("GIR_PROJECT_ID", "").strip()
MERGE_SHA = os.getenv("MERGE_SHA", "").strip()
MERGE_REF = os.getenv("MERGE_REF", "").strip()
FILTRAR_REF = os.getenv("GIR_DEPLOY_FILTRAR_REF", "true").strip().lower() in ("true", "1", "yes")
DEPLOY_JOB_NAME = os.getenv("DEPLOY_JOB_NAME", "").strip()
DEPLOY_SALA = os.getenv("DEPLOY_SALA", "").strip()
PROJECT_NAME = os.getenv("PROJECT_NAME", "").strip() or GIR_PROJECT_ID
MOTIVO_FALLO = os.getenv("MOTIVO_FALLO", "").strip()
MOTIVO_AVISO = os.getenv("MOTIVO_AVISO", "").strip()
PLAY = os.getenv("GIR_DEPLOY_PLAY", "true").strip().lower() in ("true", "1", "yes")
DEPLOY_PREFIX = os.getenv("GIR_DEPLOY_PREFIX", "deploy-prd").strip().lower()
SALA_B_MARCA = os.getenv("GIR_SALA_B_MARCA", "prdsb").strip().lower()
MAX_DEPTH = int(os.getenv("GIR_DEPLOY_DEPTH", "1"))
CHECK_INTERVAL = int(os.getenv("GIR_DEPLOY_CHECK_INTERVAL", "20"))
TIMEOUT = int(os.getenv("GIR_DEPLOY_TIMEOUT", "7200"))
DISCOVER_TIMEOUT = int(os.getenv("GIR_DEPLOY_DESCUBRIR_TIMEOUT", "120"))
MAX_ERRORS = int(os.getenv("GIR_DEPLOY_MAX_ERRORS", "20"))
TRACE_LINES = int(os.getenv("GIR_DEPLOY_TRACE_LINES", "20"))

# Job de la aplicacion que dispara por curl el pipeline de deploy, y proyecto destino
TRIGGER_JOB_NAME = os.getenv("GIR_TRIGGER_JOB_NAME", "deploy_stage").strip()
TRIGGER_PROJECT_ID = os.getenv("GIR_TRIGGER_PROJECT_ID", "1035").strip()

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None

TERMINAL_PIPELINE = {"success", "failed", "canceled", "cancelled", "skipped"}
FINAL_JOB = ("success", "failed", "canceled", "cancelled", "skipped")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_LOGGED_TRIGGERS = set()


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def classify_sala(job_name):
    return "B" if SALA_B_MARCA and SALA_B_MARCA in str(job_name).lower() else "A"


def is_deploy_job(job_name):
    return str(job_name).lower().startswith(DEPLOY_PREFIX)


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


def play_job(project_id, job_id):
    """POST /jobs/:id/play. Retorna (codigo, cuerpo | texto del error)."""
    url = f"{CI_API_V4_URL}/projects/{project_id}/jobs/{job_id}/play"
    request = urllib.request.Request(url, data=b"", headers={"PRIVATE-TOKEN": ACCESS_TOKEN}, method="POST")
    try:
        with urllib.request.urlopen(request, context=SSL_CONTEXT, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(body or "null")
            except ValueError:
                return response.status, None
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            text = ""
        return e.code, text
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def paged(path, params=None):
    """Todas las paginas. Retorna (codigo, items) con items=None si GitLab fallo."""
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
# Pipeline disparado por curl (deploy_stage -> proyecto 1035)
# ─────────────────────────────────────────
def _pipeline_ids_from_trace(trace):
    """
    Busca en el trace la respuesta JSON de POST /projects/<TRIGGER_PROJECT_ID>/trigger/pipeline.
    La respuesta es un objeto con "id" y "project_id" (y objetos anidados como "user"),
    por eso se decodifica JSON de verdad en vez de usar un regex con llaves.
    Retorna la lista de pipeline_id encontrados (en orden de aparicion).
    """
    decoder = json.JSONDecoder()
    ids = []
    pos = 0
    while True:
        start = trace.find("{", pos)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(trace, start)
        except ValueError:
            pos = start + 1
            continue
        if (
            isinstance(obj, dict)
            and obj.get("id")
            and str(obj.get("project_id")) == TRIGGER_PROJECT_ID
            and ("web_url" in obj or "sha" in obj or "status" in obj)
        ):
            ids.append(str(obj["id"]))
        pos = end

    if not ids:
        # Fallback: URL del pipeline en el proyecto destino (si el curl la imprimio)
        for match in re.finditer(r"/-/pipelines/(\d+)", trace):
            ids.append(match.group(1))
    return ids


def find_triggered_pipeline_from_deploy_stage(project_id, jobs):
    """
    deploy_stage dispara por curl el pipeline de deploy en el proyecto 1035, asi
    que NO aparece en /bridges. La respuesta del curl queda en el trace del job
    y contiene el id del pipeline que ESE job creo.
    Retorna {"project_id", "pipeline_id"} o None.
    """
    candidates_jobs = [j for j in jobs if j.get("name") == TRIGGER_JOB_NAME and j.get("id")]
    # El mas nuevo primero (por si hubo reintentos)
    candidates_jobs.sort(key=lambda j: int(j["id"]), reverse=True)

    for job in candidates_jobs:
        job_id = job["id"]
        code, trace = api(f"projects/{project_id}/jobs/{job_id}/trace", raw=True)
        if code != 200 or not trace:
            print(f"WARN: no se pudo leer el trace de {TRIGGER_JOB_NAME} project={project_id} job={job_id} HTTP={code}")
            continue

        ids = _pipeline_ids_from_trace(ANSI.sub("", trace))
        if not ids:
            print(f"WARN: el trace de {TRIGGER_JOB_NAME} job={job_id} no contiene el pipeline disparado en el proyecto {TRIGGER_PROJECT_ID}")
            continue

        pipeline_id = ids[-1]
        pcode, pipeline = api(f"projects/{TRIGGER_PROJECT_ID}/pipelines/{pipeline_id}")
        if pcode != 200 or not isinstance(pipeline, dict):
            print(f"WARN: el pipeline {pipeline_id} del proyecto {TRIGGER_PROJECT_ID} no pudo validarse (HTTP {pcode})")
            continue

        key = (str(project_id), str(job_id), pipeline_id)
        if key not in _LOGGED_TRIGGERS:
            _LOGGED_TRIGGERS.add(key)
            print(f"Pipeline exacto disparado por {TRIGGER_JOB_NAME}: source_project={project_id} "
                  f"source_job={job_id} deploy_project={TRIGGER_PROJECT_ID} deploy_pipeline={pipeline_id} "
                  f"status={pipeline.get('status')}")
        return {"project_id": str(TRIGGER_PROJECT_ID), "pipeline_id": pipeline_id}

    return None


def collect_jobs(project_id, pipeline_id, depth=0, seen=None):
    """
    Jobs del pipeline, de sus pipelines hijos (bridges) y del pipeline disparado
    por curl desde deploy_stage, hasta MAX_DEPTH. Cada job lleva _project_id y
    _depth. Retorna None si GitLab fallo.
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
        # 1) Child / downstream pipelines nativos (trigger:)
        code, bridges = paged(f"projects/{project_id}/pipelines/{pipeline_id}/bridges")
        if bridges is None:
            print(f"WARN: no se pudieron consultar bridges de project={project_id} pipeline={pipeline_id} HTTP={code}")
            bridges = []
        for bridge in bridges:
            downstream = bridge.get("downstream_pipeline") or {}
            if not downstream.get("id"):
                continue
            sub = collect_jobs(downstream.get("project_id", project_id), downstream["id"], depth + 1, seen)
            if sub is None:
                return None
            jobs.extend(sub)

        # 2) Pipeline disparado por curl desde deploy_stage (no es bridge)
        triggered = find_triggered_pipeline_from_deploy_stage(project_id, jobs)
        if triggered:
            sub = collect_jobs(triggered["project_id"], triggered["pipeline_id"], depth + 1, seen)
            if sub is None:
                return None
            jobs.extend(sub)

    return jobs


def list_roots(project_id, sha, ref=""):
    """
    Pipelines del proyecto con ese sha (y de esa rama, si se indica), del mas
    nuevo al mas viejo. None si GitLab fallo.
    """
    params = {"sha": sha, "order_by": "id", "sort": "desc", "per_page": 10}
    if ref and FILTRAR_REF:
        params["ref"] = ref
    code, data = api(f"projects/{project_id}/pipelines", params)
    if code != 200 or not isinstance(data, list):
        return None
    return data


def best(matches):
    return min(matches, key=lambda j: (j["_depth"], -int(j["id"])))


def resolve_jobs(project_id, sha, names, ref=""):
    """
    {nombre: job | None} o None si GitLab fallo.
    Toma el pipeline mas nuevo que ya tenga el job; si el mas nuevo aun no termina
    y todavia no lo tiene, espera (None) en vez de usar un pipeline viejo.
    """
    roots = list_roots(project_id, sha, ref)
    if roots is None:
        return None
    cache = {}
    found = {}
    for name in names:
        found[name] = None
        for root in roots:
            if root["id"] not in cache:
                cache[root["id"]] = collect_jobs(project_id, root["id"])
            jobs = cache[root["id"]]
            if jobs is None:
                return None
            matches = [j for j in jobs if j.get("name") == name]
            if matches:
                found[name] = best(matches)
                found[name]["_root"] = root
                break
            if str(root.get("status", "")).lower() not in TERMINAL_PIPELINE:
                break
    return found


def discover(project_id, sha, ref=""):
    """
    deploy-prd* del pipeline mas nuevo que los tenga.
    Retorna (jobs_por_nombre | None si GitLab fallo, sin_deploy_definitivo).
    """
    roots = list_roots(project_id, sha, ref)
    if roots is None:
        return None, False
    for root in roots:
        jobs = collect_jobs(project_id, root["id"])
        if jobs is None:
            return None, False
        by_name = {}
        for job in jobs:
            if is_deploy_job(job.get("name", "")):
                by_name.setdefault(job["name"], []).append(job)
        if by_name:
            return {n: best(v) for n, v in by_name.items()}, False
        if str(root.get("status", "")).lower() not in TERMINAL_PIPELINE:
            return {}, False
    return {}, bool(roots)


# ─────────────────────────────────────────
# Detalle de fallos
# ─────────────────────────────────────────
def trace_tail(project_id, job_id):
    code, trace = api(f"projects/{project_id}/jobs/{job_id}/trace", raw=True)
    if code != 200 or not trace:
        return []
    lines = [ANSI.sub("", line) for line in trace.splitlines()]
    lines = [l for l in lines if l.strip() and not re.search(r"section_(start|end):|Cleaning up project directory", l)]
    return lines[-TRACE_LINES:]


def print_failed_siblings(project_id, pipeline_id, exclude_id):
    _code, jobs = paged(f"projects/{project_id}/pipelines/{pipeline_id}/jobs")
    bad = [j for j in (jobs or []) if j.get("status") in ("failed", "canceled") and str(j["id"]) != str(exclude_id)]
    if bad:
        print("\nJobs fallidos en el mismo pipeline:")
        for j in bad:
            print(f"- {j['name']}: {j['status']} ({j.get('failure_reason') or '-'}) {j.get('web_url', '')}")


# ─────────────────────────────────────────
# Descubrimiento, play y seguimiento
# ─────────────────────────────────────────
def discover_names():
    deadline = time.time() + DISCOVER_TIMEOUT
    print(f"Sin DEPLOY_JOB_NAME: se buscan los {DEPLOY_PREFIX}* del merge {MERGE_SHA[:8]} "
          f"en '{MERGE_REF or 'cualquier rama'}' (max {DISCOVER_TIMEOUT}s)...")
    errors = 0
    while True:
        found, final = discover(GIR_PROJECT_ID, MERGE_SHA, MERGE_REF)
        if found is None:
            errors += 1
            if errors >= MAX_ERRORS:
                fail("No fue posible consultar GitLab")
        elif found:
            names = sorted(found)
            print(f"Encontrados: {', '.join(names)}")
            return names
        elif final:
            fail(f"El pipeline del merge {MERGE_SHA[:8]} termino y no tiene jobs {DEPLOY_PREFIX}*")
        if time.time() >= deadline:
            fail(f"No aparecio ningun job {DEPLOY_PREFIX}* en {DISCOVER_TIMEOUT}s")
        time.sleep(CHECK_INTERVAL)


def try_play(name, job, results, played):
    """
    Si el deploy esta en manual, le hace play UNA sola vez.
    Retorna el status a usar despues del intento (o None si debe pasar al siguiente job).
    """
    played.add(name)
    code, body = play_job(job["_project_id"], job["id"])
    if code in (200, 201):
        new_status = str(body.get("status") or "pending").lower() if isinstance(body, dict) else "pending"
        print(f"{name}: PLAY ejecutado (job {job['id']}); ahora esta '{new_status}'")
        return new_status
    if code == 400:
        # "Unplayable Job": alguien lo ejecuto justo antes; se sigue vigilando
        print(f"{name}: el job ya no estaba en manual (HTTP 400); se sigue vigilando")
        return "pending"
    print(f"{name}: NO se pudo hacer play (HTTP {code}) {body or ''}")
    if code in (401, 403):
        print("  El token no tiene permiso para ejecutar este job (revisa permisos / entorno protegido).")
    results[name] = "play_failed"
    return None


def track(names):
    start = time.time()
    last = {}
    results = {}
    played = set()
    errors = 0
    while True:
        found = resolve_jobs(GIR_PROJECT_ID, MERGE_SHA, names, MERGE_REF)
        if found is None:
            errors += 1
            print(f"WARN: no se pudo consultar GitLab ({errors}/{MAX_ERRORS})")
            if errors >= MAX_ERRORS:
                fail(f"No fue posible consultar GitLab ({errors} intentos seguidos)")
            time.sleep(CHECK_INTERVAL)
            continue
        errors = 0
        for name in names:
            if name in results:
                continue
            job = found.get(name)
            if job is None:
                if last.get(name) != "none":
                    print(f"{name}: todavia no existe en el pipeline del merge; se espera...")
                    last[name] = "none"
                continue
            status = str(job.get("status", "")).lower()
            key = f"{job['id']}:{status}"
            if last.get(name) == key and status not in FINAL_JOB:
                continue
            if not str(last.get(name, "")).startswith(f"{job['id']}:"):
                print(f"\n{'=' * 44}\nProyecto : {PROJECT_NAME}\nJob      : {name} (sala {classify_sala(name)})"
                      f"\nPipeline : {job.get('pipeline', {}).get('id', '?')}\nLink     : {job.get('web_url') or 'no disponible'}\n{'=' * 44}\n")
            last[name] = key

            # ── Play del deploy (una sola vez, solo si esta en manual) ──
            if status == "manual" and PLAY and name not in played:
                status = try_play(name, job, results, played)
                if status is None:
                    continue
                last[name] = f"{job['id']}:{status}"

            if status == "success":
                print(f"{name}: SUCCESS")
                results[name] = "success"
            elif status == "failed":
                print(f"{name}: FAILED")
                if job.get("failure_reason"):
                    print(f"Razon GitLab: {job['failure_reason']}")
                tail = trace_tail(job["_project_id"], job["id"])
                if tail:
                    print("\nMotivo del fallo (ultimas lineas del trace):\n" + "-" * 44)
                    print("\n".join(tail))
                    print("-" * 44)
                results[name] = "failed"
            elif status in ("canceled", "cancelled"):
                print(f"{name}: CANCELED")
                print_failed_siblings(job["_project_id"], job.get("pipeline", {}).get("id"), job["id"])
                results[name] = "canceled"
            elif status == "skipped":
                print(f"{name}: SKIPPED (no se ejecuto; normalmente un job previo fallo)")
                print_failed_siblings(job["_project_id"], job.get("pipeline", {}).get("id"), job["id"])
                results[name] = "skipped"
            elif status == "manual":
                print(f"{name}: esperando ejecucion manual (GIR_DEPLOY_PLAY=false: no se hace play)...")
            elif status == "running":
                print(f"{name}: en ejecucion...")
            else:
                print(f"{name}: aun no esta listo ({status})...")
        sys.stdout.flush()
        if all(n in results for n in names):
            break
        if time.time() - start >= TIMEOUT:
            pending = [n for n in names if n not in results]
            print(f"\nERROR: timeout ({TIMEOUT}s) esperando: {', '.join(pending)}")
            sys.exit(1)
        time.sleep(CHECK_INTERVAL)
    print("\nResumen: " + ", ".join(f"{n}={r}" for n, r in results.items()))
    sys.exit(0 if all(r == "success" for r in results.values()) else 1)


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    if MOTIVO_FALLO:
        fail(MOTIVO_FALLO)
    for var, val in (("CI_API_V4_URL", CI_API_V4_URL), ("ACCESS_TOKEN", ACCESS_TOKEN),
                     ("GIR_PROJECT_ID", GIR_PROJECT_ID), ("MERGE_SHA", MERGE_SHA)):
        if not val:
            fail(f"Falta {var}")
    if MOTIVO_AVISO:
        print(f"AVISO del planificador: {MOTIVO_AVISO}")
    print(f"Seguimiento de deploy | proyecto {PROJECT_NAME} ({GIR_PROJECT_ID}) | merge {MERGE_SHA[:8]} "
          f"en '{MERGE_REF or 'cualquier rama'}' | sala {DEPLOY_SALA or '?'} | play: {'SI' if PLAY else 'NO'}")
    names = [DEPLOY_JOB_NAME] if DEPLOY_JOB_NAME else discover_names()
    track(names)


if __name__ == "__main__":
    main()

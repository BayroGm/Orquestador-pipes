#!/usr/bin/env python3
"""
Monitor de UN job de despliegue. Lo ejecuta cada job generado en el child pipeline.

Variables: PROJECT_ID, PIPELINE_ID, JOB_NAME, JOB_ID (fallback), PROJECT_NAME.
Sigue al job por nombre dentro del pipeline, asi que si lo reintentan toma el
job mas reciente. Imprime solo cuando algo cambia.

NUEVO (opcional): PLAY_JOB=true
  Si el job esta en "manual", le hace PLAY (una sola vez) y despues lo vigila
  hasta que termine. Si el job ya esta corriendo, terminado o reintentado NO
  le hace play. Sin PLAY_JOB (o con false) el comportamiento es el de siempre:
  espera a que alguien lo ejecute a mano.

Salida: 0 = SUCCESS | 1 = FAILED / CANCELED / SKIPPED / sin acceso / play rechazado.
Solo usa libreria estandar.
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

ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
API = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
PROJECT_ID = os.getenv("PROJECT_ID", "").strip()
PIPELINE_ID = os.getenv("PIPELINE_ID", "").strip()
JOB_ID = os.getenv("JOB_ID", "").strip()
JOB_NAME = os.getenv("JOB_NAME", "").strip()
PROJECT_NAME = os.getenv("PROJECT_NAME", PROJECT_ID).strip()
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "15"))
TRACE_LINES = int(os.getenv("TRACE_LINES", "20"))
MAX_ERRORS = int(os.getenv("MAX_ERRORS", "20"))     # consultas seguidas fallidas antes de abandonar
PLAY_JOB = os.getenv("PLAY_JOB", "false").strip().lower() in ("true", "1", "yes")
MAX_PLAY_ERRORS = int(os.getenv("MAX_PLAY_ERRORS", "3"))   # intentos de play fallidos (red / 5xx) antes de abandonar

CTX = ssl._create_unverified_context()
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
ACTIVE = {"running", "pending", "preparing", "waiting_for_resource", "scheduled"}
NOT_STARTED = {"created", "pending", "preparing", "waiting_for_resource", "scheduled", "manual"}


def fail(msg):
    print(f"ERROR: {msg}")
    sys.exit(1)


def api(path, params=None, raw=False):
    url = f"{API}/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": ACCESS_TOKEN})
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (body if raw else json.loads(body or "null"))
    except urllib.error.HTTPError as err:
        return err.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def api_post(path):
    """POST sin cuerpo (play). Retorna (codigo, json | None)."""
    url = f"{API}/{path.lstrip('/')}"
    req = urllib.request.Request(url, data=b"", headers={"PRIVATE-TOKEN": ACCESS_TOKEN}, method="POST")
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=30) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, None
    except (urllib.error.URLError, OSError):
        return 0, None
    try:
        return status, json.loads(body or "null")
    except ValueError:
        return status, None


def pipeline_jobs():
    items, page = [], 1
    while True:
        code, data = api(f"projects/{PROJECT_ID}/pipelines/{PIPELINE_ID}/jobs", {"per_page": 100, "page": page})
        if code != 200 or not isinstance(data, list):
            return code, None
        items.extend(data)
        if len(data) < 100:
            return 200, items
        page += 1


def trace_tail(job_id):
    code, trace = api(f"projects/{PROJECT_ID}/jobs/{job_id}/trace", raw=True)
    if code != 200 or not trace:
        return []
    lines = [ANSI.sub("", l) for l in trace.splitlines()]
    lines = [l for l in lines if l.strip() and not re.search(r"section_(start|end):|Cleaning up project directory", l)]
    return lines[-TRACE_LINES:]


def print_failed_siblings(jobs, exclude_id):
    bad = [j for j in jobs if j.get("status") in ("failed", "canceled") and str(j["id"]) != str(exclude_id)]
    if bad:
        print("\nJobs fallidos en el mismo pipeline:")
        for j in bad:
            reason = j.get("failure_reason") or "-"
            print(f"- {j['name']}: {j['status']} ({reason}) {j.get('web_url', '')}")


def main():
    for var, val in (("ACCESS_TOKEN", ACCESS_TOKEN), ("CI_API_V4_URL", API), ("PROJECT_ID", PROJECT_ID),
                     ("PIPELINE_ID", PIPELINE_ID), ("JOB_NAME", JOB_NAME)):
        if not val:
            fail(f"Falta {var}")

    header_shown, last_status, last_prev, errors = False, "", None, 0
    played, play_errors = False, 0
    while True:
        code, jobs = pipeline_jobs()
        if jobs is None:
            if code in (401, 403, 404):
                fail({401: "ACCESS_TOKEN no autorizado", 403: "sin permisos sobre el proyecto",
                      404: "pipeline o proyecto no encontrado"}[code] + f" (proyecto {PROJECT_ID}, pipeline {PIPELINE_ID})")
            errors += 1
            if errors >= MAX_ERRORS:
                fail(f"No fue posible consultar GitLab ({errors} intentos seguidos, HTTP {code})")
            time.sleep(CHECK_INTERVAL)
            continue
        errors = 0

        same = [j for j in jobs if j.get("name") == JOB_NAME]
        job = max(same, key=lambda j: int(j["id"])) if same else None
        if job is None and JOB_ID:                       # fallback por id
            c, data = api(f"projects/{PROJECT_ID}/jobs/{JOB_ID}")
            job = data if c == 200 and isinstance(data, dict) else None
        if job is None:
            fail(f"El job '{JOB_NAME}' ya no existe en el pipeline {PIPELINE_ID}")

        status = job.get("status", "")
        if not header_shown:
            print("\n" + "=" * 44)
            print(f"Proyecto: {PROJECT_NAME}")
            print(f"Job:      {job.get('name', JOB_NAME)}")
            print(f"Pipeline: {PIPELINE_ID}")
            print(f"Estado:   {status}")
            print(f"Link:     {job.get('web_url') or 'no disponible'}")
            print(f"Play:     {'SI (si esta en manual)' if PLAY_JOB else 'NO (solo vigila)'}")
            print("=" * 44 + "\n")
            header_shown = True

        # ── PLAY (opcional): solo si esta en manual y una sola vez ──
        if status == "manual" and PLAY_JOB:
            if played:
                # GitLab aun lo muestra en manual unos segundos despues del play
                sys.stdout.flush()
                time.sleep(CHECK_INTERVAL)
                continue
            pcode, pdata = api_post(f"projects/{PROJECT_ID}/jobs/{job['id']}/play")
            if pcode in (200, 201):
                played = True
                status = str((pdata or {}).get("status") or "pending")
                print(f"{JOB_NAME}: PLAY ejecutado (job {job['id']}); ahora esta '{status}'")
                if status == "manual":              # la respuesta aun no refleja el cambio
                    sys.stdout.flush()
                    time.sleep(CHECK_INTERVAL)
                    continue
            elif pcode == 400:
                # "Unplayable Job": alguien lo ejecuto justo antes; se sigue vigilando
                played = True
                print(f"{JOB_NAME}: el job ya no estaba en manual (HTTP 400); se sigue vigilando")
                sys.stdout.flush()
                time.sleep(CHECK_INTERVAL)
                continue
            elif pcode in (401, 403):
                fail(f"{JOB_NAME}: el token no tiene permiso para ejecutar este job (HTTP {pcode}). "
                     "Revisa permisos del token / entorno protegido.")
            else:
                play_errors += 1
                print(f"WARN: no se pudo hacer play (HTTP {pcode}) intento {play_errors}/{MAX_PLAY_ERRORS}")
                if play_errors >= MAX_PLAY_ERRORS:
                    fail(f"{JOB_NAME}: no fue posible ejecutar el job (HTTP {pcode})")
                time.sleep(CHECK_INTERVAL)
                continue

        # Jobs anteriores en proceso mientras el deploy aun no inicia
        if status in NOT_STARTED:
            prev = sorted(f"{j['name']}: {j['status']}" for j in jobs
                          if j.get("status") in ACTIVE and j["id"] != job["id"])
            if prev != last_prev:
                print("Jobs previos en proceso:" if prev else "Sin jobs previos activos.")
                for p in prev:
                    print(f"- {p}")
                last_prev = prev

        if status != last_status:
            if status == "success":
                print(f"{JOB_NAME}: SUCCESS")
                sys.exit(0)
            if status == "failed":
                print(f"{JOB_NAME}: FAILED")
                if job.get("failure_reason"):
                    print(f"Razon GitLab: {job['failure_reason']}")
                tail = trace_tail(job["id"])
                if tail:
                    print("\nMotivo del fallo (ultimas lineas del trace):")
                    print("-" * 44)
                    print("\n".join(tail))
                    print("-" * 44)
                sys.exit(1)
            if status in ("canceled", "cancelled"):
                print(f"{JOB_NAME}: CANCELED")
                print_failed_siblings(jobs, job["id"])
                sys.exit(1)
            if status == "skipped":
                print(f"{JOB_NAME}: SKIPPED (no se ejecuto; normalmente un job previo fallo)")
                print_failed_siblings(jobs, job["id"])
                sys.exit(1)
            if status == "manual":
                print(f"{JOB_NAME}: esperando ejecucion manual...")
            elif status == "running":
                print(f"{JOB_NAME}: en ejecucion...")
            else:
                print(f"{JOB_NAME}: aun no esta listo ({status})...")
            last_status = status
        sys.stdout.flush()
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()

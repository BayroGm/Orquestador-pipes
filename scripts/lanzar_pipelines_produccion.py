#!/usr/bin/env python3
"""
lanzar_pipelines_produccion.py

Job 'launch-pipeline' del child pipeline de produccion.

Crea UNA sola vez un pipeline nuevo en la rama main de cada proyecto
(LAUNCH_PROJECT_IDS, CSV) y guarda los IDs en un artefacto JSON
(LAUNCHED_PIPELINES_FILE, default launched_pipelines.json).

Los jobs de deploy de cada sala (ejecucion_produccion.py) leen ese artefacto,
buscan su job deploy-prd* (en el pipeline o en sus child pipelines downstream)
y lo ejecutan. Ya no crean pipelines por su cuenta.
"""

import json
import os
import sys

import ejecucion_produccion as ep


LAUNCH_PROJECT_IDS = [
    item.strip()
    for item in os.getenv("LAUNCH_PROJECT_IDS", "").split(",")
    if item.strip()
]
OUTPUT_FILE = os.getenv("LAUNCHED_PIPELINES_FILE", "launched_pipelines.json").strip()


def main():
    if not ep.ACCESS_TOKEN:
        ep.fail("Falta ACCESS_TOKEN")
    if not ep.CI_API_V4_URL:
        ep.fail("Falta CI_API_V4_URL")
    if not LAUNCH_PROJECT_IDS:
        ep.fail("LAUNCH_PROJECT_IDS esta vacio: no hay proyectos para lanzar")

    print("====================================")
    print("Launch pipeline produccion")
    print("====================================")
    print(f"CI_PIPELINE_ID : {ep.CI_PIPELINE_ID}")
    print(f"PROD_BRANCH    : {ep.PROD_BRANCH}")
    print(f"Proyectos      : {len(LAUNCH_PROJECT_IDS)} -> {','.join(LAUNCH_PROJECT_IDS)}")

    result = {
        "orchestrator_pipeline_id": ep.CI_PIPELINE_ID,
        "branch": ep.PROD_BRANCH,
        "created_at": ep.now_iso(),
        "pipelines": {},
    }

    creados = 0
    fallidos = 0

    for project_id in LAUNCH_PROJECT_IDS:
        print("")
        print(f"--- Proyecto {project_id} ---")
        pipeline = ep.create_pipeline(project_id, ep.PROD_BRANCH)

        if pipeline:
            creados += 1
            result["pipelines"][project_id] = {
                "pipeline_id": ep.safe_string(pipeline.get("id")),
                "pipeline_url": ep.safe_string(pipeline.get("web_url")),
                "status": ep.safe_string(pipeline.get("status")),
                "error": "",
            }
        else:
            fallidos += 1
            result["pipelines"][project_id] = {
                "pipeline_id": "",
                "pipeline_url": "",
                "status": "failed",
                "error": f"No se pudo crear pipeline en rama {ep.PROD_BRANCH}",
            }

    ep.save_json(OUTPUT_FILE, result)

    print("")
    print("====================================")
    print("Resumen launch")
    print("====================================")
    print(f"Pipelines creados : {creados}")
    print(f"Pipelines fallidos: {fallidos}")
    print(f"Artefacto         : {OUTPUT_FILE}")

    if creados == 0:
        ep.fail("No se pudo crear ningun pipeline")

    if fallidos:
        print("WARN: algunos proyectos no pudieron lanzarse; sus jobs de deploy quedaran como pendientes")


if __name__ == "__main__":
    main()

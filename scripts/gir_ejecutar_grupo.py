#!/usr/bin/env python3
"""
Pipeline GIR - job generado dinamicamente "grupo-<id>" (uno por grupo).

Corre dentro del child pipeline generado por
gir_generar_ejecucion_grupos.py. Recibe dos variables:
  GIR_ID    -> identifica la campaña (carpeta en datos_orquestador)
  ID_GROUP  -> el group_id que le toca procesar a ESTE job (ej: "G01")

Que hace, por cada proyecto que pertenece a ese grupo:
  1. Verifica si existe la rama "golden-image-refresh" en el proyecto.
       NO existe -> la crea desde el default_branch del proyecto
                    (ya guardado en el JSON, sin necesidad de otra
                    llamada a la API).
       SI existe -> la BORRA y la vuelve a crear (arranque en frio,
                    tal como se pidio: cada corrida de este job deja
                    la rama limpia, sin importar lo que tuviera antes).
  2. Dispara un pipeline nuevo en esa rama (siempre, ya que la rama se
     acaba de recrear, no puede haber un pipeline previo corriendo
     sobre el commit anterior que valga la pena reutilizar).
  3. Marca el proyecto como "gir_running", reinicia attempt+1, y
     limpia cualquier referencia vieja de merge_request/main_pipeline
     (quedaron obsoletas porque la rama se recreo desde cero).

IMPORTANTE sobre concurrencia: varios jobs "grupo-<id>" pueden
generarse y programarse para correr al mismo tiempo (uno por grupo).
Todos ellos leen y escriben el MISMO archivo
ejecuciones-pendientes.json en datos_orquestador. Para evitar que dos
jobs se pisen al hacer commit (uno sobreescribiendo los cambios del
otro), el .gitlab-ci.yml generado les asigna a TODOS el mismo
`resource_group`, lo que hace que GitLab los ejecute de a uno a la vez
(en cola), nunca en paralelo real, aunque conceptualmente representen
grupos distintos.

NOTA: si vuelves a correr "comenzar-ejecucion" despues de que algunos
proyectos del grupo ya se hayan fusionado (merged), este job los va a
re-procesar de todas formas (recrea su rama y dispara un pipeline
nuevo), porque procesa TODOS los proyectos del grupo sin distinguir
su status actual. Esto es intencional segun lo solicitado, pero vale
la pena tenerlo presente antes de re-ejecutar un grupo que ya tuvo
proyectos completados.

Solo libreria estandar.
"""

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone


CI_API_V4_URL = os.getenv("CI_API_V4_URL", "").strip().rstrip("/")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "").strip()
CI_PROJECT_ID = os.getenv("CI_PROJECT_ID", "").strip()

GIR_ID = os.getenv("GIR_ID", "").strip()
ID_GROUP = os.getenv("ID_GROUP", "").strip()

DATOS_ORQUESTADOR_PROJECT_ID = os.getenv("DATOS_ORQUESTADOR_PROJECT_ID", "").strip()
DATOS_ORQUESTADOR_BRANCH = os.getenv("DATOS_ORQUESTADOR_BRANCH", "main").strip()
GIR_DATA_DIR = os.getenv("GIR_DATA_DIR", "Golden-Image-Refresh").strip()

GIT_SSL_NO_VERIFY = os.getenv("GIT_SSL_NO_VERIFY", "false").strip().lower() in ("true", "1", "yes")
SSL_CONTEXT = ssl._create_unverified_context() if GIT_SSL_NO_VERIFY else None


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def log_block(title, lines):
    print(f"\n=== {title} ===")
    for line in lines:
        print(f"  - {line}")
    print()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# ─────────────────────────────────────────
# Cliente API GitLab (urllib puro)
# ─────────────────────────────────────────

def api_request(method, url, payload=None, expect_json=True, max_retries=3):
    data_bytes = None
    headers = {"PRIVATE-TOKEN": ACCESS_TOKEN}
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last_error = None
    for attempt in range(1, max_retries + 1):
        request = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, context=SSL_CONTEXT, timeout=20) as response:
                status = response.status
                raw = response.read().decode("utf-8")
                body = json.loads(raw) if (expect_json and raw) else raw
                return status, body
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8") if e.fp else ""
            if e.code in (429, 502, 503, 504) and attempt < max_retries:
                time.sleep(1.5 * attempt)
                last_error = f"HTTP {e.code}: {raw[:300]}"
                continue
            body = json.loads(raw) if (expect_json and raw) else raw
            return e.code, body
        except urllib.error.URLError as e:
            last_error = str(e)
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
                continue
            fail(f"Fallo de red al llamar {method} {url}: {last_error}")

    fail(f"No se pudo completar la solicitud tras {max_retries} intentos: {last_error}")


def get_file(project_id, file_path, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_path = urllib.parse.quote(file_path, safe="")
    params = urllib.parse.urlencode({"ref": ref})
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/files/{encoded_path}/raw?{params}"
    status, body = api_request("GET", url, expect_json=False)
    if status == 404:
        return None
    if status != 200:
        fail(f"Error leyendo '{file_path}' en proyecto {project_id}@{ref}: HTTP {status} - {body}")
    return body


def create_commit(project_id, branch, commit_message, actions):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/commits"
    payload = {"branch": branch, "commit_message": commit_message, "actions": actions}
    status, body = api_request("POST", url, payload=payload)
    if status == 201:
        return body
    if status == 400:
        return None
    fail(f"Error creando commit en proyecto {project_id}@{branch}: HTTP {status} - {body}")


def get_branch(project_id, branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_branch = urllib.parse.quote(branch, safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches/{encoded_branch}"
    status, body = api_request("GET", url)
    if status == 404:
        return None
    if status != 200:
        fail(f"Error consultando rama '{branch}' en proyecto {project_id}: HTTP {status} - {body}")
    return body


def delete_branch(project_id, branch):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    encoded_branch = urllib.parse.quote(branch, safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches/{encoded_branch}"
    status, body = api_request("DELETE", url, expect_json=False)
    if status not in (204, 200):
        fail(f"Error borrando rama '{branch}' en proyecto {project_id}: HTTP {status} - {body}")


def create_branch(project_id, branch, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/repository/branches"
    params = urllib.parse.urlencode({"branch": branch, "ref": ref})
    status, body = api_request("POST", f"{url}?{params}")
    if status == 201:
        return body
    fail(f"Error creando rama '{branch}' (desde '{ref}') en proyecto {project_id}: HTTP {status} - {body}")


def trigger_pipeline(project_id, ref):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/pipeline"
    status, body = api_request("POST", url, payload={"ref": ref})
    if status == 201:
        return body
    fail(f"Error disparando pipeline en proyecto {project_id}@{ref}: HTTP {status} - {body}")


def create_mr_note(project_id, mr_iid, body_text):
    encoded_project = urllib.parse.quote(str(project_id), safe="")
    url = f"{CI_API_V4_URL}/projects/{encoded_project}/merge_requests/{mr_iid}/notes"
    status, body = api_request("POST", url, payload={"body": body_text})
    if status != 201:
        print(f"WARN: no se pudo publicar comentario en MR !{mr_iid}: HTTP {status} - {body}")
        return None
    return body


# ─────────────────────────────────────────
# Logica principal: recrear rama + disparar pipeline, por proyecto
# ─────────────────────────────────────────

def process_project(project_entry):
    project_id = project_entry["project_id"]
    branch_name = project_entry["gir_branch"]["name"]
    default_branch = project_entry.get("default_branch")

    if not default_branch:
        project_entry["status"] = "failed"
        project_entry["error"] = "No hay default_branch registrado para este proyecto"
        print(f"  [{project_id}] ERROR: sin default_branch registrado, se marca como failed")
        return

    existing_branch = get_branch(project_id, branch_name)
    if existing_branch is not None:
        print(f"  [{project_id}] rama '{branch_name}' ya existia -> se borra y se vuelve a crear")
        delete_branch(project_id, branch_name)
        create_branch(project_id, branch_name, default_branch)
        project_entry["gir_branch"]["existed_before"] = True
    else:
        print(f"  [{project_id}] rama '{branch_name}' no existia -> se crea desde '{default_branch}'")
        create_branch(project_id, branch_name, default_branch)
        project_entry["gir_branch"]["existed_before"] = False

    project_entry["gir_branch"]["created_by_campaign"] = True

    pipeline = trigger_pipeline(project_id, branch_name)
    print(f"  [{project_id}] pipeline disparado: {pipeline['id']} ({pipeline.get('web_url')})")

    previous_attempt = project_entry["gir_pipeline"].get("attempt", 0)
    project_entry["gir_pipeline"] = {
        "pipeline_id": pipeline["id"],
        "pipeline_url": pipeline.get("web_url"),
        "status": pipeline.get("status"),
        "attempt": previous_attempt + 1,
    }
    # La rama se recreo desde cero: cualquier MR/pipeline de main previo
    # queda obsoleto.
    project_entry["merge_request"] = {
        "iid": None, "reference": None, "url": None, "state": None, "merge_commit_sha": None,
    }
    project_entry["main_pipeline"] = {"pipeline_id": None, "pipeline_url": None, "status": None}
    project_entry["status"] = "gir_running"
    project_entry["error"] = None
    project_entry["updated_at"] = now_iso()


def build_group_comment(gir_id, id_group, group):
    lines = [
        f"### Grupo `{id_group}` — pipelines GIR disparados ({gir_id})",
        "",
    ]
    for project in group["projects"]:
        pipeline_url = project["gir_pipeline"].get("pipeline_url") or "-"
        lines.append(f"- `{project['project_id']}` {project['project_name']} -> [{pipeline_url}]({pipeline_url})")
    return "\n".join(lines)


def main():
    if not CI_API_V4_URL:
        fail("CI_API_V4_URL esta vacio")
    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN esta vacio")
    if not CI_PROJECT_ID:
        fail("CI_PROJECT_ID esta vacio")
    if not DATOS_ORQUESTADOR_PROJECT_ID:
        fail("DATOS_ORQUESTADOR_PROJECT_ID esta vacio")
    if not GIR_ID:
        fail("GIR_ID esta vacio")
    if not ID_GROUP:
        fail("ID_GROUP esta vacio")

    print("====================================")
    print(f"Ejecutando grupo {ID_GROUP} de {GIR_ID}")
    print("====================================")

    campaign_path = f"{GIR_DATA_DIR}/{GIR_ID}/ejecuciones-pendientes.json"
    raw_existing = get_file(DATOS_ORQUESTADOR_PROJECT_ID, campaign_path, DATOS_ORQUESTADOR_BRANCH)
    if raw_existing is None:
        fail(f"No existe '{campaign_path}' en datos_orquestador")

    execution_document = json.loads(raw_existing)

    group = next((g for g in execution_document["groups"] if g["group_id"] == ID_GROUP), None)
    if group is None:
        fail(f"No se encontro el grupo '{ID_GROUP}' dentro de '{campaign_path}'")

    for project_entry in group["projects"]:
        process_project(project_entry)

    group["status"] = "running"
    execution_document["updated_at"] = now_iso()

    commit = create_commit(
        DATOS_ORQUESTADOR_PROJECT_ID,
        DATOS_ORQUESTADOR_BRANCH,
        f"chore(gir): disparar pipelines del grupo {ID_GROUP} ({GIR_ID})",
        [{
            "action": "update",
            "file_path": campaign_path,
            "content": json.dumps(execution_document, indent=2, ensure_ascii=False) + "\n",
        }],
    )
    if commit is None:
        fail(f"No se pudo actualizar '{campaign_path}' en datos_orquestador")

    mr_info = execution_document.get("campaign_merge_request", {})
    if mr_info.get("iid"):
        comment = build_group_comment(GIR_ID, ID_GROUP, group)
        create_mr_note(mr_info["project_id"], mr_info["iid"], comment)

    log_block(f"Grupo {ID_GROUP} disparado", [
        f"GIR_ID: {GIR_ID}",
        f"Proyectos procesados: {len(group['projects'])}",
        f"Commit: {commit.get('id')}",
    ])


if __name__ == "__main__":
    main()

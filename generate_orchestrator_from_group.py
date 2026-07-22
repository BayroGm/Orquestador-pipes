#!/usr/bin/env python3

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


API_URL = os.environ.get("CI_API_V4_URL", "").rstrip("/")
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "")
GROUP_ID_SEARCH = os.environ.get("GROUP_ID_SEARCH", "")

ORCH_DRY_RUN = os.environ.get("ORCH_DRY_RUN", "true")

ORCH_PROJECT_LIMIT = int(os.environ.get("ORCH_PROJECT_LIMIT", "10"))
ORCH_PROJECT_OFFSET = int(os.environ.get("ORCH_PROJECT_OFFSET", "0"))
ORCH_STOP_AFTER_DISCOVERY = os.environ.get("ORCH_STOP_AFTER_DISCOVERY", "false").lower() == "true"

ENV_FILTER = os.environ.get("ORCH_ENVIRONMENTS", "")
CLUSTER_FILTER = os.environ.get("ORCH_CLUSTERS", "")
PROJECT_INCLUDE = os.environ.get("ORCH_PROJECT_INCLUDE", "")
PROJECT_EXCLUDE = os.environ.get("ORCH_PROJECT_EXCLUDE", "")

WAIT_PIPELINE = os.environ.get("WAIT_PIPELINE", "true")
AUTO_PLAY_LAST_MANUAL_JOB = os.environ.get("AUTO_PLAY_LAST_MANUAL_JOB", "false")
POLL_SECONDS = os.environ.get("POLL_SECONDS", "10")
POLL_RETRIES = os.environ.get("POLL_RETRIES", "90")
MANUAL_JOB_REGEX = os.environ.get("MANUAL_JOB_REGEX", "")


def fail(message: str):
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def warn(message: str):
    print(f"WARN: {message}", file=sys.stderr)


def csv_to_set(value: str):
    if not value or not value.strip():
        return set()

    return {item.strip() for item in value.split(",") if item.strip()}


def safe_name(value: str) -> str:
    value = str(value or "").strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    value = re.sub(r"-+", "-", value)
    value = value.strip("-")
    return value or "na"


def yaml_quote(value) -> str:
    value = "" if value is None else str(value)
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


def normalize_bool(value: str) -> str:
    return "true" if str(value).lower() == "true" else "false"


def api_request(method: str, path: str, data=None, silent_404=False):
    if not API_URL:
        fail("CI_API_V4_URL no esta definido")

    if not ACCESS_TOKEN:
        fail("ACCESS_TOKEN no esta definido")

    url = f"{API_URL}{path}"

    headers = {
        "PRIVATE-TOKEN": ACCESS_TOKEN
    }

    body = None

    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    request = urllib.request.Request(
        url=url,
        data=body,
        headers=headers,
        method=method
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8")
            if not raw:
                return None
            return json.loads(raw)

    except urllib.error.HTTPError as exc:
        if silent_404 and exc.code == 404:
            return None

        error_body = exc.read().decode("utf-8", errors="replace")
        fail(f"GitLab API error {exc.code} en {url}: {error_body}")

    except Exception as exc:
        fail(f"Error consultando GitLab API en {url}: {exc}")


def list_group_projects():
    if not GROUP_ID_SEARCH:
        fail("GROUP_ID_SEARCH no esta definido")

    encoded_group = urllib.parse.quote(str(GROUP_ID_SEARCH), safe="")
    projects = []
    page = 1

    while True:
        path = (
            f"/groups/{encoded_group}/projects"
            f"?include_subgroups=true"
            f"&per_page=100"
            f"&page={page}"
            f"&simple=true"
            f"&archived=false"
        )

        batch = api_request("GET", path)

        if not isinstance(batch, list):
            fail("La respuesta de proyectos no es lista")

        if not batch:
            break

        projects.extend(batch)
        page += 1

    projects = sorted(
        projects,
        key=lambda item: item.get("path_with_namespace", "")
    )

    total_before_limit = len(projects)

    if ORCH_PROJECT_OFFSET > 0:
        projects = projects[ORCH_PROJECT_OFFSET:]

    if ORCH_PROJECT_LIMIT > 0:
        projects = projects[:ORCH_PROJECT_LIMIT]

    print(f"Total proyectos encontrados antes de limite: {total_before_limit}")
    print(f"ORCH_PROJECT_OFFSET={ORCH_PROJECT_OFFSET}")
    print(f"ORCH_PROJECT_LIMIT={ORCH_PROJECT_LIMIT}")
    print(f"Proyectos que se consultaran en este bloque: {len(projects)}")

    return projects


def get_project_variable(project_id: int, key: str):
    encoded_key = urllib.parse.quote(key, safe="")
    path = f"/projects/{project_id}/variables/{encoded_key}"

    variable = api_request("GET", path, silent_404=True)

    if variable is None:
        return None

    if not isinstance(variable, dict):
        return None

    return variable.get("value")


def parse_config_cicd(project):
    project_id = project.get("id")
    project_name = project.get("name") or project.get("path") or str(project_id)
    project_path = project.get("path_with_namespace") or project_name

    value = get_project_variable(project_id, "CONFIG_CICD")

    if not value:
        warn(f"{project_path} no tiene CONFIG_CICD")
        return []

    try:
        config = json.loads(value)
    except Exception as exc:
        warn(f"{project_path} tiene CONFIG_CICD invalido: {exc}")
        return []

    cd_items = config.get("cd", [])

    if not isinstance(cd_items, list):
        warn(f"{project_path} tiene cd invalido")
        return []

    discovered = []

    for cd_index, cd_item in enumerate(cd_items):
        if not isinstance(cd_item, dict):
            continue

        environment = cd_item.get("environment", "sin-ambiente")
        branch = cd_item.get("branch") or project.get("default_branch") or "main"
        target_branch = cd_item.get("target-branch", "")
        ci_type = cd_item.get("ci", "")
        deploy_trigger = cd_item.get("trigger", "")
        deploy_ft = cd_item.get("deploy-ft", "")
        deploy_type = cd_item.get("type", "")
        type_run = cd_item.get("type-run", "")
        platform = cd_item.get("platform", "")
        image = cd_item.get("image", "python:3.11-slim")

        clusters = cd_item.get("clusters", [])

        if not isinstance(clusters, list) or not clusters:
            clusters = [{"name": "sin-cluster"}]

        for cluster_index, cluster in enumerate(clusters):
            if not isinstance(cluster, dict):
                continue

            cluster_name = cluster.get("name", "sin-cluster")

            discovered.append({
                "project_id": project_id,
                "project_name": project_name,
                "project_path": project_path,
                "project_web_url": project.get("web_url", ""),
                "default_branch": project.get("default_branch", ""),
                "cd_index": cd_index,
                "cluster_index": cluster_index,
                "environment": environment,
                "branch": branch,
                "target_branch": target_branch,
                "ci_type": ci_type,
                "deploy_trigger": deploy_trigger,
                "deploy_ft": deploy_ft,
                "deploy_type": deploy_type,
                "type_run": type_run,
                "platform": platform,
                "image": image,
                "cluster": cluster_name,
                "namespace": cluster.get("OC_NAMESPACE", ""),
                "helm_values": cluster.get("HELM_VALUES", ""),
                "oc_registry": cluster.get("OC_REGISTRY", ""),
            })

    return discovered


def apply_filters(items):
    env_filter = csv_to_set(ENV_FILTER)
    cluster_filter = csv_to_set(CLUSTER_FILTER)
    project_include = csv_to_set(PROJECT_INCLUDE)
    project_exclude = csv_to_set(PROJECT_EXCLUDE)

    filtered = []

    for item in items:
        project_name = item["project_name"]
        project_path = item["project_path"]
        environment = item["environment"]
        cluster = item["cluster"]

        if env_filter and environment not in env_filter:
            continue

        if cluster_filter and cluster not in cluster_filter:
            continue

        if project_include:
            if project_name not in project_include and project_path not in project_include:
                continue

        if project_name in project_exclude or project_path in project_exclude:
            continue

        filtered.append(item)

    return filtered


def build_trigger_script():
    return r'''
set -euo pipefail

echo "===================================================="
echo "Orquestador masivo GitLab"
echo "Proyecto: $ORCH_PROJECT_PATH"
echo "Project ID: $ORCH_PROJECT_ID"
echo "Ambiente: $ORCH_ENVIRONMENT"
echo "Cluster: $ORCH_CLUSTER"
echo "Ref: $ORCH_REF"
echo "Namespace: ${ORCH_NAMESPACE:-}"
echo "Helm values: ${ORCH_HELM_VALUES:-}"
echo "Dry run: ${ORCH_DRY_RUN:-true}"
echo "===================================================="

if [ "${ORCH_DRY_RUN:-true}" = "true" ]; then
  echo "DRY RUN activo. No se disparara pipeline destino."
  echo "Se ejecutaria:"
  echo "POST $CI_API_V4_URL/projects/$ORCH_PROJECT_ID/pipeline"
  echo "ref=$ORCH_REF"
  echo "variables:"
  echo "  ORCH_MODE=massive-orchestrator"
  echo "  ORCH_ENVIRONMENT=$ORCH_ENVIRONMENT"
  echo "  ORCH_CLUSTER=$ORCH_CLUSTER"
  echo "  ORCH_NAMESPACE=$ORCH_NAMESPACE"
  echo "  ORCH_HELM_VALUES=$ORCH_HELM_VALUES"
  exit 0
fi

if [ -z "${ACCESS_TOKEN:-}" ]; then
  echo "ERROR: falta ACCESS_TOKEN"
  exit 1
fi

trigger_response_file="trigger-response.json"

echo "Creando pipeline destino..."

curl -sS -k --request POST \
  -H "PRIVATE-TOKEN: $ACCESS_TOKEN" \
  --form "ref=$ORCH_REF" \
  --form "variables[ORCH_MODE]=massive-orchestrator" \
  --form "variables[ORCH_PARENT_PIPELINE_ID]=$CI_PIPELINE_ID" \
  --form "variables[ORCH_PARENT_PROJECT_ID]=$CI_PROJECT_ID" \
  --form "variables[ORCH_PROJECT_ID]=$ORCH_PROJECT_ID" \
  --form "variables[ORCH_PROJECT_NAME]=$ORCH_PROJECT_NAME" \
  --form "variables[ORCH_PROJECT_PATH]=$ORCH_PROJECT_PATH" \
  --form "variables[ORCH_ENVIRONMENT]=$ORCH_ENVIRONMENT" \
  --form "variables[ORCH_CLUSTER]=$ORCH_CLUSTER" \
  --form "variables[ORCH_NAMESPACE]=$ORCH_NAMESPACE" \
  --form "variables[ORCH_HELM_VALUES]=$ORCH_HELM_VALUES" \
  --form "variables[ORCH_TARGET_BRANCH]=$ORCH_TARGET_BRANCH" \
  --form "variables[ORCH_CI_TYPE]=$ORCH_CI_TYPE" \
  --form "variables[ORCH_DEPLOY_TRIGGER]=$ORCH_DEPLOY_TRIGGER" \
  --form "variables[ORCH_DEPLOY_FT]=$ORCH_DEPLOY_FT" \
  --form "variables[ORCH_DEPLOY_TYPE]=$ORCH_DEPLOY_TYPE" \
  --form "variables[ORCH_TYPE_RUN]=$ORCH_TYPE_RUN" \
  --form "variables[ORCH_PLATFORM]=$ORCH_PLATFORM" \
  "$CI_API_V4_URL/projects/$ORCH_PROJECT_ID/pipeline" \
  -o "$trigger_response_file"

python - <<'PY'
import json
with open("trigger-response.json", "r", encoding="utf-8") as f:
    data = json.load(f)

safe = {
    "id": data.get("id"),
    "status": data.get("status"),
    "ref": data.get("ref"),
    "sha": data.get("sha"),
    "web_url": data.get("web_url")
}

print(json.dumps(safe, indent=2, ensure_ascii=False))
PY

pipeline_id="$(python - <<'PY'
import json
with open("trigger-response.json", "r", encoding="utf-8") as f:
    data = json.load(f)

if "id" not in data:
    raise SystemExit("ERROR: no se pudo crear pipeline destino")

print(data["id"])
PY
)"

echo "Pipeline destino creado: $pipeline_id"

if [ "${WAIT_PIPELINE:-true}" != "true" ]; then
  echo "WAIT_PIPELINE=false. No se espera el resultado."
  exit 0
fi

poll_seconds="${POLL_SECONDS:-10}"
poll_retries="${POLL_RETRIES:-90}"

echo "Esperando estado del pipeline destino..."

status="created"

for i in $(seq 1 "$poll_retries"); do
  curl -sS -k \
    -H "PRIVATE-TOKEN: $ACCESS_TOKEN" \
    "$CI_API_V4_URL/projects/$ORCH_PROJECT_ID/pipelines/$pipeline_id" \
    -o pipeline-status.json

  status="$(python - <<'PY'
import json
with open("pipeline-status.json", "r", encoding="utf-8") as f:
    data = json.load(f)
print(data.get("status", "unknown"))
PY
)"

  echo "Intento $i/$poll_retries - status=$status"

  case "$status" in
    success)
      echo "Pipeline destino finalizo exitosamente."
      exit 0
      ;;
    failed|canceled|skipped)
      echo "ERROR: pipeline destino termino con status=$status"
      exit 1
      ;;
    manual)
      echo "Pipeline destino quedo en manual."
      break
      ;;
    running|pending|created|preparing|waiting_for_resource)
      sleep "$poll_seconds"
      ;;
    *)
      sleep "$poll_seconds"
      ;;
  esac
done

if [ "${AUTO_PLAY_LAST_MANUAL_JOB:-false}" != "true" ]; then
  echo "AUTO_PLAY_LAST_MANUAL_JOB=false. No se ejecutan jobs manuales."
  exit 0
fi

echo "Buscando jobs manuales del pipeline destino..."

curl -sS -k \
  -H "PRIVATE-TOKEN: $ACCESS_TOKEN" \
  "$CI_API_V4_URL/projects/$ORCH_PROJECT_ID/pipelines/$pipeline_id/jobs?per_page=100&scope[]=manual" \
  -o manual-jobs.json

manual_job_id="$(python - <<'PY'
import json
import os
import re

environment = os.environ.get("ORCH_ENVIRONMENT", "")
cluster = os.environ.get("ORCH_CLUSTER", "")
custom_regex = os.environ.get("MANUAL_JOB_REGEX", "").strip()

with open("manual-jobs.json", "r", encoding="utf-8") as f:
    jobs = json.load(f)

if not isinstance(jobs, list) or not jobs:
    print("")
    raise SystemExit(0)

patterns = []

if custom_regex:
    patterns.append(custom_regex)

if environment and cluster:
    patterns.append(f"{re.escape(environment)}.*{re.escape(cluster)}")
    patterns.append(f"{re.escape(cluster)}.*{re.escape(environment)}")

if cluster:
    patterns.append(re.escape(cluster))

if environment:
    patterns.append(re.escape(environment))

matching = []

for pattern_text in patterns:
    pattern = re.compile(pattern_text, re.IGNORECASE)
    matching = [job for job in jobs if pattern.search(job.get("name", ""))]
    if matching:
        break

source = matching if matching else jobs
source = sorted(source, key=lambda item: item.get("id", 0))

print(source[-1]["id"])
PY
)"

if [ -z "$manual_job_id" ]; then
  echo "No hay job manual para ejecutar."
  exit 0
fi

echo "Ejecutando job manual seleccionado: $manual_job_id"

curl -sS -k --request POST \
  -H "PRIVATE-TOKEN: $ACCESS_TOKEN" \
  "$CI_API_V4_URL/projects/$ORCH_PROJECT_ID/jobs/$manual_job_id/play" \
  -o play-response.json

python - <<'PY'
import json
with open("play-response.json", "r", encoding="utf-8") as f:
    data = json.load(f)

safe = {
    "id": data.get("id"),
    "name": data.get("name"),
    "status": data.get("status"),
    "stage": data.get("stage"),
    "web_url": data.get("web_url")
}

print(json.dumps(safe, indent=2, ensure_ascii=False))
PY

echo "Esperando resultado posterior al job manual..."

for i in $(seq 1 "$poll_retries"); do
  curl -sS -k \
    -H "PRIVATE-TOKEN: $ACCESS_TOKEN" \
    "$CI_API_V4_URL/projects/$ORCH_PROJECT_ID/pipelines/$pipeline_id" \
    -o pipeline-status-after-play.json

  status="$(python - <<'PY'
import json
with open("pipeline-status-after-play.json", "r", encoding="utf-8") as f:
    data = json.load(f)
print(data.get("status", "unknown"))
PY
)"

  echo "Intento post-play $i/$poll_retries - status=$status"

  case "$status" in
    success)
      echo "Pipeline destino finalizo exitosamente despues del job manual."
      exit 0
      ;;
    failed|canceled|skipped)
      echo "ERROR: pipeline destino termino con status=$status despues del job manual"
      exit 1
      ;;
    running|pending|created|preparing|waiting_for_resource|manual)
      sleep "$poll_seconds"
      ;;
    *)
      sleep "$poll_seconds"
      ;;
  esac
done

echo "ERROR: se agotaron los reintentos esperando el pipeline destino."
exit 1
'''.strip()


def generate_yaml(items):
    stages = []
    jobs = []

    for item in items:
        environment_safe = safe_name(item["environment"])
        cluster_safe = safe_name(item["cluster"])
        project_safe = safe_name(item["project_name"])

        stage = f"{environment_safe}-{cluster_safe}"

        if stage not in stages:
            stages.append(stage)

        job_name = (
            f"trigger-{environment_safe}-"
            f"{cluster_safe}-"
            f"{project_safe}-"
            f"{item['project_id']}"
        )

        jobs.append({
            "job_name": job_name,
            "stage": stage,
            **item
        })

    lines = []

    lines.append("stages:")

    if stages:
        for stage in stages:
            lines.append(f"  - {stage}")
    else:
        lines.append("  - empty")

    lines.append("")
    lines.append("default:")
    lines.append("  image: python:3.11-slim")
    lines.append("  before_script:")
    lines.append("    - apt-get update && apt-get install -y curl")
    lines.append("")

    if not jobs:
        lines.append("no-projects-found:")
        lines.append("  stage: empty")
        lines.append("  script:")
        lines.append("    - echo 'No se encontraron proyectos con CONFIG_CICD despues de aplicar filtros.'")
        lines.append("")
        return "\n".join(lines)

    trigger_script = build_trigger_script()

    for job in jobs:
        lines.append(f"{job['job_name']}:")
        lines.append(f"  stage: {job['stage']}")
        lines.append("  variables:")
        lines.append(f"    ORCH_DRY_RUN: {yaml_quote(normalize_bool(ORCH_DRY_RUN))}")
        lines.append(f"    ORCH_PROJECT_ID: {yaml_quote(job['project_id'])}")
        lines.append(f"    ORCH_PROJECT_NAME: {yaml_quote(job['project_name'])}")
        lines.append(f"    ORCH_PROJECT_PATH: {yaml_quote(job['project_path'])}")
        lines.append(f"    ORCH_PROJECT_WEB_URL: {yaml_quote(job['project_web_url'])}")
        lines.append(f"    ORCH_ENVIRONMENT: {yaml_quote(job['environment'])}")
        lines.append(f"    ORCH_CLUSTER: {yaml_quote(job['cluster'])}")
        lines.append(f"    ORCH_REF: {yaml_quote(job['branch'])}")
        lines.append(f"    ORCH_TARGET_BRANCH: {yaml_quote(job['target_branch'])}")
        lines.append(f"    ORCH_CI_TYPE: {yaml_quote(job['ci_type'])}")
        lines.append(f"    ORCH_DEPLOY_TRIGGER: {yaml_quote(job['deploy_trigger'])}")
        lines.append(f"    ORCH_DEPLOY_FT: {yaml_quote(job['deploy_ft'])}")
        lines.append(f"    ORCH_DEPLOY_TYPE: {yaml_quote(job['deploy_type'])}")
        lines.append(f"    ORCH_TYPE_RUN: {yaml_quote(job['type_run'])}")
        lines.append(f"    ORCH_PLATFORM: {yaml_quote(job['platform'])}")
        lines.append(f"    ORCH_NAMESPACE: {yaml_quote(job['namespace'])}")
        lines.append(f"    ORCH_HELM_VALUES: {yaml_quote(job['helm_values'])}")
        lines.append(f"    ORCH_OC_REGISTRY: {yaml_quote(job['oc_registry'])}")
        lines.append(f"    WAIT_PIPELINE: {yaml_quote(normalize_bool(WAIT_PIPELINE))}")
        lines.append(f"    AUTO_PLAY_LAST_MANUAL_JOB: {yaml_quote(normalize_bool(AUTO_PLAY_LAST_MANUAL_JOB))}")
        lines.append(f"    POLL_SECONDS: {yaml_quote(POLL_SECONDS)}")
        lines.append(f"    POLL_RETRIES: {yaml_quote(POLL_RETRIES)}")
        lines.append(f"    MANUAL_JOB_REGEX: {yaml_quote(MANUAL_JOB_REGEX)}")
        lines.append("  script:")
        lines.append("    - |")

        for script_line in trigger_script.splitlines():
            lines.append(f"      {script_line}")

        lines.append("  rules:")
        lines.append("    - when: manual")
        lines.append("  allow_failure: false")
        lines.append("")

    return "\n".join(lines)


def print_projects(projects):
    print("Proyectos seleccionados para este bloque:")

    if not projects:
        print("  - Ninguno")
        return

    for index, project in enumerate(projects, start=1):
        project_id = project.get("id")
        project_path = project.get("path_with_namespace")
        default_branch = project.get("default_branch", "")
        print(f"  {index}. id={project_id} path={project_path} default_branch={default_branch}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    if ORCH_PROJECT_LIMIT < 0:
        fail("ORCH_PROJECT_LIMIT no puede ser negativo")

    if ORCH_PROJECT_OFFSET < 0:
        fail("ORCH_PROJECT_OFFSET no puede ser negativo")

    projects = list_group_projects()

    print_projects(projects)

    if ORCH_STOP_AFTER_DISCOVERY:
        print("ORCH_STOP_AFTER_DISCOVERY=true")
        print("Finalizando sin consultar CONFIG_CICD y sin generar child pipeline.")
        return

    discovered = []

    for project in projects:
        project_items = parse_config_cicd(project)
        discovered.extend(project_items)

    filtered = apply_filters(discovered)

    print(f"Combinaciones descubiertas ambiente/cluster/proyecto: {len(discovered)}")
    print(f"Combinaciones despues de filtros: {len(filtered)}")

    environments = sorted({item["environment"] for item in filtered})
    clusters = sorted({item["cluster"] for item in filtered})

    print("Ambientes detectados:")
    if environments:
        for environment in environments:
            print(f"  - {environment}")
    else:
        print("  - Ninguno")

    print("Clusters detectados:")
    if clusters:
        for cluster in clusters:
            print(f"  - {cluster}")
    else:
        print("  - Ninguno")

    output = generate_yaml(filtered)

    Path(args.output).write_text(output, encoding="utf-8")

    print(f"Archivo generado: {args.output}")


if __name__ == "__main__":
    main()
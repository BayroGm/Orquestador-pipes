#!/usr/bin/env bash

set -euo pipefail

TARGET_ENV="${1:-}"
INPUT_FILE="${INPUT_FILE:-orchestrator-input.json}"

if [ -z "$TARGET_ENV" ]; then
  echo "ERROR: debe indicar environment"
  echo "Uso: ./generate_environment_pipeline.sh desarrollo"
  exit 1
fi

OUTPUT_FILE="environment-${TARGET_ENV}.yml"

echo ""
echo "======================================================"
echo "GENERANDO PIPELINE DE ENVIRONMENT"
echo "======================================================"
echo "Environment solicitado : $TARGET_ENV"
echo "Input file             : $INPUT_FILE"
echo "Output file            : $OUTPUT_FILE"
echo "======================================================"
echo ""

#########################################################
# FUNCIONES
#########################################################

urlencode() {
  local raw="$1"
  local length="${#raw}"
  local i=0
  local c=""
  local encoded=""

  while [ "$i" -lt "$length" ]; do
    c="${raw:$i:1}"
    case "$c" in
      [a-zA-Z0-9.~_-])
        encoded="${encoded}${c}"
        ;;
      *)
        encoded="${encoded}$(printf '%%%02X' "'$c")"
        ;;
    esac
    i=$((i + 1))
  done

  printf '%s' "$encoded"
}

safe_job_name() {
  local value="$1"

  echo "$value" \
    | tr '[:upper:]' '[:lower:]' \
    | tr -c 'a-z0-9_' '_' \
    | sed 's/__*/_/g' \
    | sed 's/^_//' \
    | sed 's/_$//' \
    | cut -c1-120
}

yaml_escape() {
  local value="$1"

  printf '%s' "$value" \
    | sed 's/\\/\\\\/g' \
    | sed 's/"/\\"/g'
}

api_get() {
  local url="$1"

  curl -k -s \
    --header "PRIVATE-TOKEN: ${ACCESS_TOKEN}" \
    "$url"
}

validate_json_array() {
  local file="$1"
  local context="$2"
  local type_value=""

  type_value=$(jq -r 'type' "$file")

  if [ "$type_value" != "array" ]; then
    echo "ERROR: respuesta inesperada en $context"
    cat "$file" | jq .
    exit 1
  fi
}

#########################################################
# VALIDACIONES BASE
#########################################################

if [ ! -f "$INPUT_FILE" ]; then
  echo "ERROR: no existe $INPUT_FILE"
  exit 1
fi

if [ -z "${CONFIG_CICD:-}" ]; then
  echo "ERROR: variable CONFIG_CICD no definida"
  exit 1
fi

if [ ! -f "$CONFIG_CICD" ]; then
  echo "ERROR: CONFIG_CICD debe ser variable tipo File y debe existir como archivo"
  echo "Valor recibido CONFIG_CICD=$CONFIG_CICD"
  exit 1
fi

if [ -z "${ACCESS_TOKEN:-}" ]; then
  echo "ERROR: ACCESS_TOKEN no definido"
  exit 1
fi

if [ -z "${CI_API_V4_URL:-}" ]; then
  echo "ERROR: CI_API_V4_URL no definido"
  exit 1
fi

jq empty "$INPUT_FILE" >/dev/null 2>&1 || {
  echo "ERROR: $INPUT_FILE no es JSON valido"
  exit 1
}

jq empty "$CONFIG_CICD" >/dev/null 2>&1 || {
  echo "ERROR: CONFIG_CICD no es JSON valido"
  exit 1
}

GROUP_ID=$(jq -r '.idGroup' "$INPUT_FILE")

if [ -z "$GROUP_ID" ] || [ "$GROUP_ID" = "null" ]; then
  echo "ERROR: idGroup es obligatorio en $INPUT_FILE"
  exit 1
fi

MODE=$(jq -r '.mode // "include"' "$INPUT_FILE")
DRY_RUN=$(jq -r '.dryRun // false' "$INPUT_FILE")
WHEN_MODE=$(jq -r '.when // "manual"' "$INPUT_FILE")
STRATEGY_MODE=$(jq -r '.strategy // "depend"' "$INPUT_FILE")

if [ "$MODE" != "include" ] && [ "$MODE" != "exclude" ] && [ "$MODE" != "all" ]; then
  echo "ERROR: mode invalido: $MODE"
  echo "Valores permitidos: include, exclude, all"
  exit 1
fi

if [ "$WHEN_MODE" != "manual" ] && [ "$WHEN_MODE" != "on_success" ] && [ "$WHEN_MODE" != "always" ]; then
  echo "ERROR: when invalido: $WHEN_MODE"
  echo "Valores permitidos: manual, on_success, always"
  exit 1
fi

if [ "$STRATEGY_MODE" != "depend" ]; then
  echo "ERROR: strategy invalida: $STRATEGY_MODE"
  echo "Valor permitido para gobierno y trazabilidad: depend"
  exit 1
fi

echo "idGroup  : $GROUP_ID"
echo "mode     : $MODE"
echo "dryRun   : $DRY_RUN"
echo "when     : $WHEN_MODE"
echo "strategy : $STRATEGY_MODE"
echo ""

#########################################################
# OBTENER CONFIGURACION DEL ENVIRONMENT
#########################################################

BRANCH=$(jq -r \
  --arg env "$TARGET_ENV" \
  '.cd[] | select(.environment==$env) | .branch' \
  "$CONFIG_CICD" | head -n 1)

if [ -z "$BRANCH" ] || [ "$BRANCH" = "null" ]; then
  echo "ERROR: no existe environment=$TARGET_ENV en CONFIG_CICD o no tiene branch"
  exit 1
fi

CLUSTERS=$(jq -r \
  --arg env "$TARGET_ENV" \
  '.cd[] | select(.environment==$env) | .clusters[]?.name' \
  "$CONFIG_CICD" | paste -sd "," -)

if [ -z "$CLUSTERS" ]; then
  CLUSTERS="N/A"
fi

echo "Environment : $TARGET_ENV"
echo "Branch      : $BRANCH"
echo "Clusters    : $CLUSTERS"
echo ""

#########################################################
# LISTAS DE INCLUSION Y EXCLUSION
#########################################################

rm -f include.lst exclude.lst env_apps.lst
touch include.lst exclude.lst env_apps.lst

jq -r '.projects[]?' "$INPUT_FILE" > include.lst
jq -r '.exclude[]?' "$INPUT_FILE" > exclude.lst

jq -r \
  --arg env "$TARGET_ENV" \
  '.cd[] | select(.environment==$env) | .apps[]?' \
  "$CONFIG_CICD" > env_apps.lst

ENV_APPS_COUNT=$(wc -l < env_apps.lst | tr -d ' ')

echo "Lista include desde INPUT_FILE:"
cat include.lst || true
echo ""

echo "Lista exclude desde INPUT_FILE:"
cat exclude.lst || true
echo ""

echo "Apps declaradas en CONFIG_CICD para $TARGET_ENV:"
cat env_apps.lst || true
echo ""

#########################################################
# VALIDAR GRUPO PADRE
#########################################################

echo "Validando grupo padre en GitLab..."

GROUP_INFO=$(api_get "$CI_API_V4_URL/groups/$GROUP_ID")
GROUP_NAME=$(echo "$GROUP_INFO" | jq -r '.full_path // empty')

if [ -z "$GROUP_NAME" ]; then
  echo "ERROR: grupo no encontrado idGroup=$GROUP_ID"
  echo "$GROUP_INFO" | jq .
  exit 1
fi

echo "Grupo padre encontrado: $GROUP_NAME"
echo ""

#########################################################
# BUSCAR SUBGRUPOS AP*
#########################################################

echo "Consultando subgrupos AP* del grupo padre..."

rm -f subgroups_all.json subgroups_page.json subgroups_tmp.json subgroups_ap.json
echo "[]" > subgroups_all.json

PAGE=1

while true
do
  URL="$CI_API_V4_URL/groups/$GROUP_ID/subgroups?per_page=100&page=$PAGE"
  echo "Consultando pagina de subgrupos: $PAGE"

  RESPONSE=$(api_get "$URL")
  echo "$RESPONSE" > subgroups_page.json

  validate_json_array subgroups_page.json "consulta de subgrupos"

  COUNT=$(jq 'length' subgroups_page.json)

  if [ "$COUNT" = "0" ]; then
    break
  fi

  jq -s '.[0] + .[1]' subgroups_all.json subgroups_page.json > subgroups_tmp.json
  mv subgroups_tmp.json subgroups_all.json

  PAGE=$((PAGE + 1))
done

jq '
  [
    .[]
    | select(
        (.path | test("^[Aa][Pp]"))
        or
        (.name | test("^[Aa][Pp]"))
      )
  ]
' subgroups_all.json > subgroups_ap.json

AP_GROUPS_COUNT=$(jq 'length' subgroups_ap.json)

echo ""
echo "Subgrupos AP* encontrados: $AP_GROUPS_COUNT"
jq -r '.[] | "  - " + .full_path + " id=" + (.id|tostring)' subgroups_ap.json
echo ""

if [ "$AP_GROUPS_COUNT" = "0" ]; then
  echo "ERROR: no se encontraron subgrupos AP* bajo idGroup=$GROUP_ID"
  exit 1
fi

#########################################################
# CONSULTAR PROYECTOS EN SUBGRUPOS AP*
#########################################################

echo "Consultando proyectos dentro de subgrupos AP*..."

rm -f projects_all.ndjson projects_all.json
touch projects_all.ndjson

jq -r '.[] | "\(.id)|\(.full_path)"' subgroups_ap.json |
while IFS='|' read -r AP_GROUP_ID AP_GROUP_FULL_PATH
do
  echo ""
  echo "Subgrupo AP*: $AP_GROUP_FULL_PATH id=$AP_GROUP_ID"

  PAGE=1

  while true
  do
    URL="$CI_API_V4_URL/groups/$AP_GROUP_ID/projects?per_page=100&page=$PAGE&archived=false&include_subgroups=false"
    echo "Consultando proyectos pagina $PAGE"

    RESPONSE=$(api_get "$URL")
    echo "$RESPONSE" > projects_page.json

    validate_json_array projects_page.json "consulta de proyectos del subgrupo $AP_GROUP_FULL_PATH"

    COUNT=$(jq 'length' projects_page.json)

    if [ "$COUNT" = "0" ]; then
      break
    fi

    jq -r \
      --arg ap_group_id "$AP_GROUP_ID" \
      --arg ap_group_full_path "$AP_GROUP_FULL_PATH" \
      '.[] | @base64' projects_page.json |
    while read -r PROJECT_ROW
    do
      PROJECT_JSON=$(echo "$PROJECT_ROW" | base64 -d)

      PROJECT_ID=$(echo "$PROJECT_JSON" | jq -r '.id')
      PROJECT_PATH=$(echo "$PROJECT_JSON" | jq -r '.path')
      PROJECT_FULL_PATH=$(echo "$PROJECT_JSON" | jq -r '.path_with_namespace')

      jq -n \
        --argjson id "$PROJECT_ID" \
        --arg path "$PROJECT_PATH" \
        --arg path_with_namespace "$PROJECT_FULL_PATH" \
        --arg ap_group_id "$AP_GROUP_ID" \
        --arg ap_group_full_path "$AP_GROUP_FULL_PATH" \
        '{
          id: $id,
          path: $path,
          path_with_namespace: $path_with_namespace,
          ap_group_id: $ap_group_id,
          ap_group_full_path: $ap_group_full_path
        }' >> projects_all.ndjson
    done

    PAGE=$((PAGE + 1))
  done

done

if [ -s projects_all.ndjson ]; then
  jq -s '.' projects_all.ndjson > projects_all.json
else
  echo "[]" > projects_all.json
fi

TOTAL_PROJECTS=$(jq 'length' projects_all.json)

echo ""
echo "Total proyectos encontrados en subgrupos AP*: $TOTAL_PROJECTS"
echo ""

if [ "$TOTAL_PROJECTS" = "0" ]; then
  echo "ERROR: no existen proyectos dentro de los subgrupos AP*"
  exit 1
fi

#########################################################
# FILTRAR PROYECTOS
#########################################################

echo "Filtrando proyectos segun mode=$MODE..."

rm -f projects_filtered.ndjson projects_filtered.json
touch projects_filtered.ndjson

jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)|\(.ap_group_full_path)"' projects_all.json |
while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH AP_GROUP_FULL_PATH
do
  INCLUDE_MATCH="false"
  EXCLUDE_MATCH="false"
  ENV_APP_MATCH="true"

  if [ "$ENV_APPS_COUNT" != "0" ]; then
    ENV_APP_MATCH="false"

    if grep -Fxq "$PROJECT_PATH" env_apps.lst; then
      ENV_APP_MATCH="true"
    fi
  fi

  if [ "$MODE" = "include" ]; then
    if grep -Fxq "$PROJECT_PATH" include.lst; then
      INCLUDE_MATCH="true"
    fi
  elif [ "$MODE" = "exclude" ]; then
    INCLUDE_MATCH="true"
  elif [ "$MODE" = "all" ]; then
    INCLUDE_MATCH="true"
  fi

  if grep -Fxq "$PROJECT_PATH" exclude.lst; then
    EXCLUDE_MATCH="true"
  fi

  if [ "$INCLUDE_MATCH" = "true" ] && [ "$EXCLUDE_MATCH" = "false" ] && [ "$ENV_APP_MATCH" = "true" ]; then
    jq -n \
      --argjson id "$PROJECT_ID" \
      --arg path "$PROJECT_PATH" \
      --arg path_with_namespace "$PROJECT_FULL_PATH" \
      --arg ap_group_full_path "$AP_GROUP_FULL_PATH" \
      '{
        id: $id,
        path: $path,
        path_with_namespace: $path_with_namespace,
        ap_group_full_path: $ap_group_full_path
      }' >> projects_filtered.ndjson
  fi

done

if [ -s projects_filtered.ndjson ]; then
  jq -s '.' projects_filtered.ndjson > projects_filtered.json
else
  echo "[]" > projects_filtered.json
fi

SELECTED=$(jq 'length' projects_filtered.json)

echo "Proyectos seleccionados: $SELECTED"
jq -r '.[] | "  - " + .path + " id=" + (.id|tostring) + " grupo=" + .ap_group_full_path' projects_filtered.json
echo ""

if [ "$SELECTED" = "0" ]; then
  echo "WARNING: no hay proyectos seleccionados para environment=$TARGET_ENV"
fi

#########################################################
# VALIDAR RAMA EN PROYECTOS SELECCIONADOS
#########################################################

echo "Validando existencia de rama $BRANCH en proyectos seleccionados..."

rm -f projects_valid.ndjson projects_missing_branch.ndjson
rm -f projects_valid.json projects_missing_branch.json
touch projects_valid.ndjson projects_missing_branch.ndjson

BRANCH_ENC=$(urlencode "$BRANCH")

jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)|\(.ap_group_full_path)"' projects_filtered.json |
while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH AP_GROUP_FULL_PATH
do
  echo "Validando rama $BRANCH en $PROJECT_PATH id=$PROJECT_ID"

  BRANCH_INFO=$(api_get "$CI_API_V4_URL/projects/$PROJECT_ID/repository/branches/$BRANCH_ENC")

  EXISTS=$(echo "$BRANCH_INFO" | jq -r 'if type=="object" and has("name") then "true" else "false" end')

  if [ "$EXISTS" = "true" ]; then
    echo "OK: $PROJECT_PATH"

    jq -n \
      --argjson id "$PROJECT_ID" \
      --arg path "$PROJECT_PATH" \
      --arg path_with_namespace "$PROJECT_FULL_PATH" \
      --arg ap_group_full_path "$AP_GROUP_FULL_PATH" \
      '{
        id: $id,
        path: $path,
        path_with_namespace: $path_with_namespace,
        ap_group_full_path: $ap_group_full_path
      }' >> projects_valid.ndjson
  else
    MSG=$(echo "$BRANCH_INFO" | jq -r '.message // .error // "branch_not_found"')

    echo "SKIP: $PROJECT_PATH sin rama $BRANCH detalle=$MSG"

    jq -n \
      --argjson id "$PROJECT_ID" \
      --arg path "$PROJECT_PATH" \
      --arg path_with_namespace "$PROJECT_FULL_PATH" \
      --arg ap_group_full_path "$AP_GROUP_FULL_PATH" \
      --arg detail "$MSG" \
      '{
        id: $id,
        path: $path,
        path_with_namespace: $path_with_namespace,
        ap_group_full_path: $ap_group_full_path,
        detail: $detail
      }' >> projects_missing_branch.ndjson
  fi

done

if [ -s projects_valid.ndjson ]; then
  jq -s '.' projects_valid.ndjson > projects_valid.json
else
  echo "[]" > projects_valid.json
fi

if [ -s projects_missing_branch.ndjson ]; then
  jq -s '.' projects_missing_branch.ndjson > projects_missing_branch.json
else
  echo "[]" > projects_missing_branch.json
fi

VALID=$(jq 'length' projects_valid.json)
MISSING=$(jq 'length' projects_missing_branch.json)

echo ""
echo "======================================================"
echo "RESULTADO PRECHECK"
echo "======================================================"
echo "Environment          : $TARGET_ENV"
echo "Branch               : $BRANCH"
echo "Grupo padre          : $GROUP_NAME"
echo "Subgrupos AP*        : $AP_GROUPS_COUNT"
echo "Proyectos encontrados: $TOTAL_PROJECTS"
echo "Seleccionados        : $SELECTED"
echo "Con rama valida      : $VALID"
echo "Sin rama             : $MISSING"
echo "======================================================"
echo ""

#########################################################
# GENERAR YAML DEL ENVIRONMENT
#########################################################

echo "Generando $OUTPUT_FILE"

rm -f "$OUTPUT_FILE"

echo "stages:" > "$OUTPUT_FILE"
echo "  - gate" >> "$OUTPUT_FILE"
echo "  - trigger" >> "$OUTPUT_FILE"
echo "" >> "$OUTPUT_FILE"

echo "variables:" >> "$OUTPUT_FILE"
echo "  TARGET_ENV: \"$(yaml_escape "$TARGET_ENV")\"" >> "$OUTPUT_FILE"
echo "  TARGET_BRANCH: \"$(yaml_escape "$BRANCH")\"" >> "$OUTPUT_FILE"
echo "  TARGET_CLUSTERS: \"$(yaml_escape "$CLUSTERS")\"" >> "$OUTPUT_FILE"
echo "  TARGET_GROUP_ID: \"$(yaml_escape "$GROUP_ID")\"" >> "$OUTPUT_FILE"
echo "  TARGET_GROUP_NAME: \"$(yaml_escape "$GROUP_NAME")\"" >> "$OUTPUT_FILE"
echo "  ORCH_DRY_RUN: \"$(yaml_escape "$DRY_RUN")\"" >> "$OUTPUT_FILE"
echo "" >> "$OUTPUT_FILE"

#########################################################
# VARIABLES EXTRA DESDE INPUT_FILE
#########################################################

EXTRA_COUNT=$(jq '.extra_variables // {} | length' "$INPUT_FILE")

if [ "$EXTRA_COUNT" != "0" ]; then
  echo "# Extra variables declaradas en orchestrator-input.json" >> "$OUTPUT_FILE"

  jq -r '.extra_variables // {} | to_entries[] | "\(.key)|\(.value)"' "$INPUT_FILE" |
  while IFS='|' read -r EXTRA_KEY EXTRA_VALUE
  do
    SAFE_VALUE=$(yaml_escape "$EXTRA_VALUE")
    echo "${EXTRA_KEY}: \"${SAFE_VALUE}\"" > /dev/null
  done

  echo "" >> "$OUTPUT_FILE"
fi

#########################################################
# GATE DEL ENVIRONMENT
#########################################################

SAFE_ENV=$(safe_job_name "$TARGET_ENV")

echo "gate_${SAFE_ENV}:" >> "$OUTPUT_FILE"
echo "  stage: gate" >> "$OUTPUT_FILE"
echo "  when: manual" >> "$OUTPUT_FILE"
echo "  allow_failure: false" >> "$OUTPUT_FILE"
echo "  image: quay.ocp.banorte.com/base/jq-git-oc" >> "$OUTPUT_FILE"
echo "  tags:" >> "$OUTPUT_FILE"
echo "    - qro" >> "$OUTPUT_FILE"
echo "  script:" >> "$OUTPUT_FILE"
echo "    - echo \"======================================================\"" >> "$OUTPUT_FILE"
echo "    - echo \"Ejecutando pipeline de ${TARGET_ENV}\"" >> "$OUTPUT_FILE"
echo "    - echo \"======================================================\"" >> "$OUTPUT_FILE"
echo "    - echo \"Proyecto orquestador : \$CI_PROJECT_PATH\"" >> "$OUTPUT_FILE"
echo "    - echo \"Rama orquestador     : \$CI_COMMIT_REF_NAME\"" >> "$OUTPUT_FILE"
echo "    - echo \"Environment          : ${TARGET_ENV}\"" >> "$OUTPUT_FILE"
echo "    - echo \"Branch target        : ${BRANCH}\"" >> "$OUTPUT_FILE"
echo "    - echo \"Grupo padre          : ${GROUP_NAME}\"" >> "$OUTPUT_FILE"
echo "    - echo \"idGroup              : ${GROUP_ID}\"" >> "$OUTPUT_FILE"
echo "    - echo \"Proyectos validos    : ${VALID}\"" >> "$OUTPUT_FILE"
echo "    - echo \"Pipeline ID          : \$CI_PIPELINE_ID\"" >> "$OUTPUT_FILE"
echo "    - echo \"URL Pipeline         : \$CI_PIPELINE_URL\"" >> "$OUTPUT_FILE"
echo "    - echo \"======================================================\"" >> "$OUTPUT_FILE"
echo "" >> "$OUTPUT_FILE"

#########################################################
# SI NO HAY PROYECTOS VALIDOS
#########################################################

if [ "$VALID" = "0" ]; then
  echo "no_projects_${SAFE_ENV}:" >> "$OUTPUT_FILE"
  echo "  stage: trigger" >> "$OUTPUT_FILE"
  echo "  needs:" >> "$OUTPUT_FILE"
  echo "    - gate_${SAFE_ENV}" >> "$OUTPUT_FILE"
  echo "  image: quay.ocp.banorte.com/base/jq-git-oc" >> "$OUTPUT_FILE"
  echo "  tags:" >> "$OUTPUT_FILE"
  echo "    - qro" >> "$OUTPUT_FILE"
  echo "  script:" >> "$OUTPUT_FILE"
  echo "    - echo \"No hay proyectos con rama ${BRANCH} para environment ${TARGET_ENV}\"" >> "$OUTPUT_FILE"
  echo "" >> "$OUTPUT_FILE"
else

  #########################################################
  # TRIGGER JOBS POR PROYECTO
  #########################################################

  jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)|\(.ap_group_full_path)"' projects_valid.json |
  while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH AP_GROUP_FULL_PATH
  do
    SAFE_PROJECT=$(safe_job_name "$PROJECT_PATH")
    SAFE_JOB=$(safe_job_name "trigger_${TARGET_ENV}_${PROJECT_PATH}")

    echo "${SAFE_JOB}:" >> "$OUTPUT_FILE"
    echo "  stage: trigger" >> "$OUTPUT_FILE"
    echo "  needs:" >> "$OUTPUT_FILE"
    echo "    - gate_${SAFE_ENV}" >> "$OUTPUT_FILE"
    echo "  variables:" >> "$OUTPUT_FILE"
    echo "    ORCH_ENV: \"$(yaml_escape "$TARGET_ENV")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_BRANCH: \"$(yaml_escape "$BRANCH")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_GROUP_ID: \"$(yaml_escape "$GROUP_ID")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_GROUP_NAME: \"$(yaml_escape "$GROUP_NAME")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_AP_GROUP: \"$(yaml_escape "$AP_GROUP_FULL_PATH")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_PROJECT_ID: \"$(yaml_escape "$PROJECT_ID")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_PROJECT_NAME: \"$(yaml_escape "$PROJECT_PATH")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_PROJECT_PATH: \"$(yaml_escape "$PROJECT_FULL_PATH")\"" >> "$OUTPUT_FILE"
    echo "    ORCH_PARENT_PIPELINE_ID: \"\$CI_PIPELINE_ID\"" >> "$OUTPUT_FILE"
    echo "    ORCH_PARENT_PIPELINE_URL: \"\$CI_PIPELINE_URL\"" >> "$OUTPUT_FILE"

    if [ "$EXTRA_COUNT" != "0" ]; then
      jq -r '.extra_variables // {} | to_entries[] | "\(.key)|\(.value)"' "$INPUT_FILE" |
      while IFS='|' read -r EXTRA_KEY EXTRA_VALUE
      do
        SAFE_VALUE=$(yaml_escape "$EXTRA_VALUE")
        echo "    ${EXTRA_KEY}: \"${SAFE_VALUE}\"" >> "$OUTPUT_FILE"
      done
    fi

    echo "  trigger:" >> "$OUTPUT_FILE"
    echo "    project: \"$(yaml_escape "$PROJECT_FULL_PATH")\"" >> "$OUTPUT_FILE"
    echo "    branch: \"$(yaml_escape "$BRANCH")\"" >> "$OUTPUT_FILE"
    echo "    strategy: depend" >> "$OUTPUT_FILE"
    echo "" >> "$OUTPUT_FILE"

    echo "Trigger generado:"
    echo "  Proyecto    : $PROJECT_PATH"
    echo "  Rama        : $BRANCH"
    echo "  Environment : $TARGET_ENV"
    echo "  Grupo AP*   : $AP_GROUP_FULL_PATH"
    echo ""

  done

fi

#########################################################
# LOG FINAL
#########################################################

echo ""
echo "======================================================"
echo "$OUTPUT_FILE generado"
echo "======================================================"
echo ""

cat "$OUTPUT_FILE"

echo ""
echo "Archivo generado correctamente: $OUTPUT_FILE"
echo ""
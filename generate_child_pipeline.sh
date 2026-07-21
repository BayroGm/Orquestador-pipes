#!/usr/bin/env bash

set -euo pipefail

INPUT_FILE="${INPUT_FILE:-orchestrator-input.json}"
OUTPUT_FILE="child.yml"
SUMMARY_FILE="precheck-summary.txt"

echo ""
echo "======================================================"
echo "GENERANDO CHILD PIPELINE DINAMICO"
echo "======================================================"
echo "Input file : $INPUT_FILE"
echo "Output     : $OUTPUT_FILE"
echo "======================================================"
echo ""

print_error() {
  echo "ERROR: $1"
}

safe_name() {
  VALUE="${1:-}"

  printf '%s' "$VALUE" \
    | tr '[:upper:]' '[:lower:]' \
    | tr -c 'a-z0-9_' '_' \
    | sed 's/__*/_/g' \
    | sed 's/^_//' \
    | sed 's/_$//' \
    | cut -c1-120
}

yaml_escape() {
  VALUE="${1:-}"

  printf '%s' "$VALUE" \
    | sed 's/\\/\\\\/g' \
    | sed 's/"/\\"/g'
}

urlencode_branch() {
  VALUE="${1:-}"
  printf '%s' "$VALUE" | sed 's#/#%2F#g'
}

api_get() {
  URL="$1"

  curl -k -s \
    --header "PRIVATE-TOKEN: ${ACCESS_TOKEN}" \
    "$URL"
}

validate_json_file() {
  FILE="$1"
  MESSAGE="$2"

  if ! jq empty "$FILE" >/dev/null 2>&1; then
    print_error "$MESSAGE no es JSON valido"
    exit 1
  fi
}

validate_json_array_file() {
  FILE="$1"
  MESSAGE="$2"

  TYPE_VALUE=$(jq -r 'type' "$FILE")

  if [ "$TYPE_VALUE" != "array" ]; then
    print_error "respuesta inesperada en $MESSAGE"
    cat "$FILE" | jq .
    exit 1
  fi
}

append_extra_variables() {
  TARGET_FILE="$1"

  EXTRA_COUNT=$(jq '.extra_variables // {} | length' "$INPUT_FILE")

  if [ "$EXTRA_COUNT" != "0" ]; then
    jq -r '.extra_variables // {} | to_entries[] | "\(.key)|\(.value)"' "$INPUT_FILE" |
    while IFS='|' read -r EXTRA_KEY EXTRA_VALUE
    do
      SAFE_EXTRA_VALUE=$(yaml_escape "$EXTRA_VALUE")
      echo "    ${EXTRA_KEY}: \"${SAFE_EXTRA_VALUE}\"" >> "$TARGET_FILE"
    done
  fi
}

#########################################################
# VALIDACIONES BASE
#########################################################

if [ ! -f "$INPUT_FILE" ]; then
  print_error "no existe $INPUT_FILE"
  exit 1
fi

if [ -z "${CONFIG_CICD:-}" ]; then
  print_error "CONFIG_CICD no definida"
  echo "CONFIG_CICD debe configurarse como variable tipo File en GitLab"
  exit 1
fi

if [ ! -f "$CONFIG_CICD" ]; then
  print_error "CONFIG_CICD debe ser variable tipo File y debe existir como archivo"
  echo "Valor recibido CONFIG_CICD=$CONFIG_CICD"
  exit 1
fi

if [ -z "${ACCESS_TOKEN:-}" ]; then
  print_error "ACCESS_TOKEN no definido"
  exit 1
fi

if [ -z "${CI_API_V4_URL:-}" ]; then
  print_error "CI_API_V4_URL no definido"
  exit 1
fi

validate_json_file "$INPUT_FILE" "$INPUT_FILE"
validate_json_file "$CONFIG_CICD" "CONFIG_CICD"

GROUP_ID=$(jq -r '.idGroup' "$INPUT_FILE")

if [ -z "$GROUP_ID" ] || [ "$GROUP_ID" = "null" ]; then
  print_error "idGroup es obligatorio en $INPUT_FILE"
  exit 1
fi

MODE=$(jq -r '.mode // "include"' "$INPUT_FILE")
DRY_RUN=$(jq -r '.dryRun // false' "$INPUT_FILE")
WHEN_MODE=$(jq -r '.when // "manual"' "$INPUT_FILE")
STRATEGY_MODE=$(jq -r '.strategy // "depend"' "$INPUT_FILE")

if [ "$MODE" != "include" ] && [ "$MODE" != "exclude" ] && [ "$MODE" != "all" ]; then
  print_error "mode invalido: $MODE"
  echo "Valores permitidos: include, exclude, all"
  exit 1
fi

if [ "$WHEN_MODE" != "manual" ] && [ "$WHEN_MODE" != "on_success" ] && [ "$WHEN_MODE" != "always" ]; then
  print_error "when invalido: $WHEN_MODE"
  echo "Valores permitidos: manual, on_success, always"
  exit 1
fi

if [ "$STRATEGY_MODE" != "depend" ]; then
  print_error "strategy invalida: $STRATEGY_MODE"
  echo "Valor requerido para trazabilidad: depend"
  exit 1
fi

echo "idGroup  : $GROUP_ID"
echo "mode     : $MODE"
echo "dryRun   : $DRY_RUN"
echo "when     : $WHEN_MODE"
echo "strategy : $STRATEGY_MODE"
echo ""

#########################################################
# OBTENER ENVIRONMENTS
#########################################################

rm -f environments.lst
touch environments.lst

jq -r '.cd[] | .environment' "$CONFIG_CICD" | sort -u > environments.lst

if [ ! -s environments.lst ]; then
  print_error "no existen environments en CONFIG_CICD"
  exit 1
fi

echo "Environments detectados:"
cat environments.lst
echo ""

#########################################################
# VALIDAR GRUPO PADRE
#########################################################

echo "Validando grupo padre en GitLab..."

GROUP_INFO=$(api_get "$CI_API_V4_URL/groups/$GROUP_ID")
GROUP_NAME=$(echo "$GROUP_INFO" | jq -r '.full_path // empty')
GROUP_PATH=$(echo "$GROUP_INFO" | jq -r '.path // empty')
GROUP_DISPLAY_NAME=$(echo "$GROUP_INFO" | jq -r '.name // empty')

if [ -z "$GROUP_NAME" ]; then
  print_error "grupo no encontrado idGroup=$GROUP_ID"
  echo "$GROUP_INFO" | jq .
  exit 1
fi

echo "Grupo padre encontrado: $GROUP_NAME"
echo ""

#########################################################
# BUSCAR SUBGRUPOS AP
#########################################################

echo "Consultando subgrupos AP..."

rm -f subgroups_all.json subgroups_page.json subgroups_tmp.json subgroups_ap.ndjson subgroups_ap.json
echo "[]" > subgroups_all.json
touch subgroups_ap.ndjson

PAGE=1

while true
do
  URL="$CI_API_V4_URL/groups/$GROUP_ID/subgroups?per_page=100&page=$PAGE"
  echo "Consultando pagina de subgrupos: $PAGE"

  RESPONSE=$(api_get "$URL")
  echo "$RESPONSE" > subgroups_page.json

  validate_json_array_file subgroups_page.json "consulta de subgrupos"

  COUNT=$(jq 'length' subgroups_page.json)

  if [ "$COUNT" = "0" ]; then
    break
  fi

  jq -s '.[0] + .[1]' subgroups_all.json subgroups_page.json > subgroups_tmp.json
  mv subgroups_tmp.json subgroups_all.json

  PAGE=$((PAGE + 1))
done

GROUP_IS_AP="false"

echo "$GROUP_PATH" | grep -i '^ap' >/dev/null 2>&1 && GROUP_IS_AP="true"
echo "$GROUP_DISPLAY_NAME" | grep -i '^ap' >/dev/null 2>&1 && GROUP_IS_AP="true"

if [ "$GROUP_IS_AP" = "true" ]; then
  jq -n \
    --arg id "$GROUP_ID" \
    --arg full_path "$GROUP_NAME" \
    --arg path "$GROUP_PATH" \
    --arg name "$GROUP_DISPLAY_NAME" \
    '{id: $id, full_path: $full_path, path: $path, name: $name}' >> subgroups_ap.ndjson
fi

jq -r '.[] | "\(.id)|\(.full_path)|\(.path)|\(.name)"' subgroups_all.json |
while IFS='|' read -r SUBGROUP_ID SUBGROUP_FULL_PATH SUBGROUP_PATH SUBGROUP_NAME
do
  IS_AP="false"

  echo "$SUBGROUP_PATH" | grep -i '^ap' >/dev/null 2>&1 && IS_AP="true"
  echo "$SUBGROUP_NAME" | grep -i '^ap' >/dev/null 2>&1 && IS_AP="true"

  if [ "$IS_AP" = "true" ]; then
    jq -n \
      --arg id "$SUBGROUP_ID" \
      --arg full_path "$SUBGROUP_FULL_PATH" \
      --arg path "$SUBGROUP_PATH" \
      --arg name "$SUBGROUP_NAME" \
      '{id: $id, full_path: $full_path, path: $path, name: $name}' >> subgroups_ap.ndjson
  fi
done

if [ -s subgroups_ap.ndjson ]; then
  jq -s '.' subgroups_ap.ndjson > subgroups_ap.json
else
  echo "[]" > subgroups_ap.json
fi

AP_GROUPS_COUNT=$(jq 'length' subgroups_ap.json)

echo ""
echo "Subgrupos AP encontrados: $AP_GROUPS_COUNT"
jq -r '.[] | "  - " + .full_path + " id=" + .id' subgroups_ap.json
echo ""

if [ "$AP_GROUPS_COUNT" = "0" ]; then
  print_error "no se encontraron subgrupos AP bajo idGroup=$GROUP_ID"
  exit 1
fi

#########################################################
# CONSULTAR PROYECTOS DENTRO DE SUBGRUPOS AP
#########################################################

echo "Consultando proyectos dentro de subgrupos AP..."

rm -f projects_all.ndjson projects_all.json projects_page.json
touch projects_all.ndjson

jq -r '.[] | "\(.id)|\(.full_path)"' subgroups_ap.json |
while IFS='|' read -r AP_GROUP_ID AP_GROUP_PATH
do
  echo ""
  echo "Subgrupo AP: $AP_GROUP_PATH id=$AP_GROUP_ID"

  PAGE=1

  while true
  do
    URL="$CI_API_V4_URL/groups/$AP_GROUP_ID/projects?per_page=100&page=$PAGE&archived=false&include_subgroups=false"
    echo "Consultando proyectos pagina $PAGE"

    RESPONSE=$(api_get "$URL")
    echo "$RESPONSE" > projects_page.json

    validate_json_array_file projects_page.json "consulta de proyectos"

    COUNT=$(jq 'length' projects_page.json)

    if [ "$COUNT" = "0" ]; then
      break
    fi

    jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)"' projects_page.json |
    while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH
    do
      jq -n \
        --arg id "$PROJECT_ID" \
        --arg path "$PROJECT_PATH" \
        --arg full_path "$PROJECT_FULL_PATH" \
        --arg ap_group_id "$AP_GROUP_ID" \
        --arg ap_group_path "$AP_GROUP_PATH" \
        '{id: $id, path: $path, path_with_namespace: $full_path, ap_group_id: $ap_group_id, ap_group_path: $ap_group_path}' >> projects_all.ndjson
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
echo "Total proyectos encontrados en AP: $TOTAL_PROJECTS"
echo ""

if [ "$TOTAL_PROJECTS" = "0" ]; then
  print_error "no existen proyectos dentro de los subgrupos AP"
  exit 1
fi

#########################################################
# LISTAS GLOBALES INCLUDE Y EXCLUDE
#########################################################

rm -f include.lst exclude.lst
touch include.lst exclude.lst

jq -r '.projects[]?' "$INPUT_FILE" > include.lst
jq -r '.exclude[]?' "$INPUT_FILE" > exclude.lst

echo "Lista include desde $INPUT_FILE:"
cat include.lst || true
echo ""

echo "Lista exclude desde $INPUT_FILE:"
cat exclude.lst || true
echo ""

#########################################################
# CREAR CHILD.YML
#########################################################

rm -f "$OUTPUT_FILE"
rm -f "$SUMMARY_FILE"
rm -f projects_selected.ndjson projects_valid.ndjson projects_missing_branch.ndjson

touch projects_selected.ndjson
touch projects_valid.ndjson
touch projects_missing_branch.ndjson

echo "stages:" > "$OUTPUT_FILE"

while read -r ENV
do
  SAFE_ENV_STAGE=$(safe_name "$ENV")
  echo "  - gate_${SAFE_ENV_STAGE}" >> "$OUTPUT_FILE"
  echo "  - ${SAFE_ENV_STAGE}" >> "$OUTPUT_FILE"
done < environments.lst

echo "" >> "$OUTPUT_FILE"

echo "variables:" >> "$OUTPUT_FILE"
echo "  ORCH_GROUP_ID: \"$(yaml_escape "$GROUP_ID")\"" >> "$OUTPUT_FILE"
echo "  ORCH_GROUP_NAME: \"$(yaml_escape "$GROUP_NAME")\"" >> "$OUTPUT_FILE"
echo "  ORCH_DRY_RUN: \"$(yaml_escape "$DRY_RUN")\"" >> "$OUTPUT_FILE"
echo "" >> "$OUTPUT_FILE"

#########################################################
# PROCESAR CADA ENVIRONMENT
#########################################################

while read -r TARGET_ENV
do
  SAFE_ENV=$(safe_name "$TARGET_ENV")

  BRANCH=$(jq -r \
    --arg env "$TARGET_ENV" \
    '.cd[] | select(.environment==$env) | .branch' \
    "$CONFIG_CICD" | head -n 1)

  if [ -z "$BRANCH" ] || [ "$BRANCH" = "null" ]; then
    print_error "environment=$TARGET_ENV no tiene branch en CONFIG_CICD"
    exit 1
  fi

  rm -f env_apps.lst
  touch env_apps.lst

  jq -r \
    --arg env "$TARGET_ENV" \
    '.cd[] | select(.environment==$env) | .apps[]?' \
    "$CONFIG_CICD" > env_apps.lst

  ENV_APPS_COUNT=$(wc -l < env_apps.lst | tr -d ' ')

  CLUSTERS=$(jq -r \
    --arg env "$TARGET_ENV" \
    '.cd[] | select(.environment==$env) | .clusters[]?.name' \
    "$CONFIG_CICD" | paste -sd ',' -)

  if [ -z "$CLUSTERS" ]; then
    CLUSTERS="N/A"
  fi

  echo ""
  echo "======================================================"
  echo "Procesando environment: $TARGET_ENV"
  echo "Branch                : $BRANCH"
  echo "Clusters              : $CLUSTERS"
  echo "Apps declaradas        : $ENV_APPS_COUNT"
  echo "======================================================"
  echo ""

  rm -f "projects_selected_${SAFE_ENV}.ndjson"
  rm -f "projects_valid_${SAFE_ENV}.ndjson"
  rm -f "projects_missing_${SAFE_ENV}.ndjson"

  touch "projects_selected_${SAFE_ENV}.ndjson"
  touch "projects_valid_${SAFE_ENV}.ndjson"
  touch "projects_missing_${SAFE_ENV}.ndjson"

  #########################################################
  # FILTRAR PROYECTOS
  #########################################################

  jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)|\(.ap_group_path)"' projects_all.json |
  while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH AP_GROUP_PATH
  do
    INCLUDE_MATCH="false"
    EXCLUDE_MATCH="false"
    ENV_APP_MATCH="true"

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

    if [ "$ENV_APPS_COUNT" != "0" ]; then
      ENV_APP_MATCH="false"

      if grep -Fxq "$PROJECT_PATH" env_apps.lst; then
        ENV_APP_MATCH="true"
      fi
    fi

    if [ "$INCLUDE_MATCH" = "true" ] && [ "$EXCLUDE_MATCH" = "false" ] && [ "$ENV_APP_MATCH" = "true" ]; then
      jq -n \
        --arg id "$PROJECT_ID" \
        --arg path "$PROJECT_PATH" \
        --arg full_path "$PROJECT_FULL_PATH" \
        --arg ap_group_path "$AP_GROUP_PATH" \
        --arg env "$TARGET_ENV" \
        --arg branch "$BRANCH" \
        '{id: $id, path: $path, path_with_namespace: $full_path, ap_group_path: $ap_group_path, environment: $env, branch: $branch}' >> "projects_selected_${SAFE_ENV}.ndjson"

      jq -n \
        --arg id "$PROJECT_ID" \
        --arg path "$PROJECT_PATH" \
        --arg full_path "$PROJECT_FULL_PATH" \
        --arg ap_group_path "$AP_GROUP_PATH" \
        --arg env "$TARGET_ENV" \
        --arg branch "$BRANCH" \
        '{id: $id, path: $path, path_with_namespace: $full_path, ap_group_path: $ap_group_path, environment: $env, branch: $branch}' >> projects_selected.ndjson
    fi
  done

  SELECTED=$(wc -l < "projects_selected_${SAFE_ENV}.ndjson" | tr -d ' ')

  echo "Proyectos seleccionados para $TARGET_ENV: $SELECTED"

  #########################################################
  # VALIDAR RAMA
  #########################################################

  BRANCH_ENC=$(urlencode_branch "$BRANCH")

  if [ "$SELECTED" != "0" ]; then
    cat "projects_selected_${SAFE_ENV}.ndjson" |
    jq -r '. | "\(.id)|\(.path)|\(.path_with_namespace)|\(.ap_group_path)"' |
    while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH AP_GROUP_PATH
    do
      echo "Validando rama $BRANCH en $PROJECT_PATH id=$PROJECT_ID"

      BRANCH_INFO=$(api_get "$CI_API_V4_URL/projects/$PROJECT_ID/repository/branches/$BRANCH_ENC")
      EXISTS=$(echo "$BRANCH_INFO" | jq -r 'if type=="object" and has("name") then "true" else "false" end')

      if [ "$EXISTS" = "true" ]; then
        echo "OK: $PROJECT_PATH"

        jq -n \
          --arg id "$PROJECT_ID" \
          --arg path "$PROJECT_PATH" \
          --arg full_path "$PROJECT_FULL_PATH" \
          --arg ap_group_path "$AP_GROUP_PATH" \
          --arg env "$TARGET_ENV" \
          --arg branch "$BRANCH" \
          '{id: $id, path: $path, path_with_namespace: $full_path, ap_group_path: $ap_group_path, environment: $env, branch: $branch}' >> "projects_valid_${SAFE_ENV}.ndjson"

        jq -n \
          --arg id "$PROJECT_ID" \
          --arg path "$PROJECT_PATH" \
          --arg full_path "$PROJECT_FULL_PATH" \
          --arg ap_group_path "$AP_GROUP_PATH" \
          --arg env "$TARGET_ENV" \
          --arg branch "$BRANCH" \
          '{id: $id, path: $path, path_with_namespace: $full_path, ap_group_path: $ap_group_path, environment: $env, branch: $branch}' >> projects_valid.ndjson
      else
        MSG=$(echo "$BRANCH_INFO" | jq -r '.message // .error // "branch_not_found"')

        echo "SKIP: $PROJECT_PATH sin rama $BRANCH detalle=$MSG"

        jq -n \
          --arg id "$PROJECT_ID" \
          --arg path "$PROJECT_PATH" \
          --arg full_path "$PROJECT_FULL_PATH" \
          --arg ap_group_path "$AP_GROUP_PATH" \
          --arg env "$TARGET_ENV" \
          --arg branch "$BRANCH" \
          --arg detail "$MSG" \
          '{id: $id, path: $path, path_with_namespace: $full_path, ap_group_path: $ap_group_path, environment: $env, branch: $branch, detail: $detail}' >> "projects_missing_${SAFE_ENV}.ndjson"

        jq -n \
          --arg id "$PROJECT_ID" \
          --arg path "$PROJECT_PATH" \
          --arg full_path "$PROJECT_FULL_PATH" \
          --arg ap_group_path "$AP_GROUP_PATH" \
          --arg env "$TARGET_ENV" \
          --arg branch "$BRANCH" \
          --arg detail "$MSG" \
          '{id: $id, path: $path, path_with_namespace: $full_path, ap_group_path: $ap_group_path, environment: $env, branch: $branch, detail: $detail}' >> projects_missing_branch.ndjson
      fi
    done
  fi

  VALID=$(wc -l < "projects_valid_${SAFE_ENV}.ndjson" | tr -d ' ')
  MISSING=$(wc -l < "projects_missing_${SAFE_ENV}.ndjson" | tr -d ' ')

  echo "Environment=$TARGET_ENV Selected=$SELECTED Valid=$VALID MissingBranch=$MISSING" >> "$SUMMARY_FILE"

  #########################################################
  # GATE POR ENVIRONMENT
  #########################################################

  echo "gate_${SAFE_ENV}:" >> "$OUTPUT_FILE"
  echo "  stage: gate_${SAFE_ENV}" >> "$OUTPUT_FILE"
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
  echo "    - echo \"Subgrupos AP         : ${AP_GROUPS_COUNT}\"" >> "$OUTPUT_FILE"
  echo "    - echo \"Proyectos encontrados: ${TOTAL_PROJECTS}\"" >> "$OUTPUT_FILE"
  echo "    - echo \"Proyectos seleccion. : ${SELECTED}\"" >> "$OUTPUT_FILE"
  echo "    - echo \"Proyectos validos    : ${VALID}\"" >> "$OUTPUT_FILE"
  echo "    - echo \"Sin rama             : ${MISSING}\"" >> "$OUTPUT_FILE"
  echo "    - echo \"Pipeline ID          : \$CI_PIPELINE_ID\"" >> "$OUTPUT_FILE"
  echo "    - echo \"URL Pipeline         : \$CI_PIPELINE_URL\"" >> "$OUTPUT_FILE"
  echo "    - echo \"======================================================\"" >> "$OUTPUT_FILE"
  echo "" >> "$OUTPUT_FILE"

  #########################################################
  # SIN PROYECTOS VALIDOS
  #########################################################

  if [ "$VALID" = "0" ]; then
    echo "no_projects_${SAFE_ENV}:" >> "$OUTPUT_FILE"
    echo "  stage: ${SAFE_ENV}" >> "$OUTPUT_FILE"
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

    cat "projects_valid_${SAFE_ENV}.ndjson" |
    jq -r '. | "\(.id)|\(.path)|\(.path_with_namespace)|\(.ap_group_path)"' |
    while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH AP_GROUP_PATH
    do
      SAFE_PROJECT=$(safe_name "$PROJECT_PATH")
      SAFE_JOB=$(safe_name "trigger_${TARGET_ENV}_${PROJECT_ID}_${SAFE_PROJECT}")

      echo "${SAFE_JOB}:" >> "$OUTPUT_FILE"
      echo "  stage: ${SAFE_ENV}" >> "$OUTPUT_FILE"
      echo "  needs:" >> "$OUTPUT_FILE"
      echo "    - gate_${SAFE_ENV}" >> "$OUTPUT_FILE"
      echo "  variables:" >> "$OUTPUT_FILE"
      echo "    ORCH_ENV: \"$(yaml_escape "$TARGET_ENV")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_BRANCH: \"$(yaml_escape "$BRANCH")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_GROUP_ID: \"$(yaml_escape "$GROUP_ID")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_GROUP_NAME: \"$(yaml_escape "$GROUP_NAME")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_AP_GROUP: \"$(yaml_escape "$AP_GROUP_PATH")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_PROJECT_ID: \"$(yaml_escape "$PROJECT_ID")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_PROJECT_NAME: \"$(yaml_escape "$PROJECT_PATH")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_PROJECT_PATH: \"$(yaml_escape "$PROJECT_FULL_PATH")\"" >> "$OUTPUT_FILE"
      echo "    ORCH_PARENT_PIPELINE_ID: \"\$CI_PIPELINE_ID\"" >> "$OUTPUT_FILE"
      echo "    ORCH_PARENT_PIPELINE_URL: \"\$CI_PIPELINE_URL\"" >> "$OUTPUT_FILE"

      append_extra_variables "$OUTPUT_FILE"

      echo "  trigger:" >> "$OUTPUT_FILE"
      echo "    project: \"$(yaml_escape "$PROJECT_FULL_PATH")\"" >> "$OUTPUT_FILE"
      echo "    branch: \"$(yaml_escape "$BRANCH")\"" >> "$OUTPUT_FILE"
      echo "    strategy: depend" >> "$OUTPUT_FILE"
      echo "" >> "$OUTPUT_FILE"

      echo "Trigger generado:"
      echo "  Proyecto    : $PROJECT_PATH"
      echo "  Rama        : $BRANCH"
      echo "  Environment : $TARGET_ENV"
      echo "  Grupo AP    : $AP_GROUP_PATH"
      echo ""
    done
  fi

done < environments.lst

#########################################################
# JSONS CONSOLIDADOS
#########################################################

if [ -s projects_selected.ndjson ]; then
  jq -s '.' projects_selected.ndjson > projects_selected.json
else
  echo "[]" > projects_selected.json
fi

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

#########################################################
# LOG FINAL
#########################################################

echo ""
echo "======================================================"
echo "CHILD.YML GENERADO"
echo "======================================================"
echo ""

cat "$OUTPUT_FILE"

echo ""
echo "======================================================"
echo "RESUMEN PRECHECK"
echo "======================================================"
echo ""

cat "$SUMMARY_FILE" || true

echo ""
echo "======================================================"
echo "ARCHIVOS GENERADOS"
echo "======================================================"
echo ""

ls -la child.yml precheck-summary.txt projects_all.json projects_selected.json projects_valid.json projects_missing_branch.json

echo ""
echo "Proceso finalizado correctamente"
echo ""
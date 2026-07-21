#!/usr/bin/env bash

set -e

TARGET_ENV="$1"
INPUT_FILE="${INPUT_FILE:-orchestrator-input.json}"
OUTPUT_FILE="environment-${TARGET_ENV}.yml"

echo ""
echo "======================================================"
echo "GENERANDO PIPELINE DE ENVIRONMENT"
echo "======================================================"
echo "Environment solicitado: $TARGET_ENV"
echo "Input file            : $INPUT_FILE"
echo "Output file           : $OUTPUT_FILE"
echo "======================================================"
echo ""

if [ -z "$TARGET_ENV" ]; then
  echo "ERROR debe indicar environment"
  echo "Uso: ./generate_environment_pipeline.sh desarrollo"
  exit 1
fi

if [ ! -f "$INPUT_FILE" ]; then
  echo "ERROR no existe $INPUT_FILE"
  exit 1
fi

if [ -z "$CONFIG_CICD" ]; then
  echo "ERROR variable CONFIG_CICD no definida"
  exit 1
fi

if [ ! -f "$CONFIG_CICD" ]; then
  echo "ERROR CONFIG_CICD debe ser variable tipo File y debe existir como archivo"
  echo "Valor recibido CONFIG_CICD=$CONFIG_CICD"
  exit 1
fi

jq empty "$INPUT_FILE" >/dev/null 2>&1 || {
  echo "ERROR $INPUT_FILE no es JSON valido"
  exit 1
}

jq empty "$CONFIG_CICD" >/dev/null 2>&1 || {
  echo "ERROR CONFIG_CICD no es JSON valido"
  exit 1
}

if [ -z "$ACCESS_TOKEN" ]; then
  echo "ERROR ACCESS_TOKEN no definido"
  exit 1
fi

if [ -z "$CI_API_V4_URL" ]; then
  echo "ERROR CI_API_V4_URL no definido"
  exit 1
fi

GROUP_ID=$(jq -r '.idGroup' "$INPUT_FILE")

if [ -z "$GROUP_ID" ] || [ "$GROUP_ID" = "null" ]; then
  echo "ERROR idGroup es obligatorio en $INPUT_FILE"
  exit 1
fi

MODE=$(jq -r '.mode // "include"' "$INPUT_FILE")
DRY_RUN=$(jq -r '.dryRun // false' "$INPUT_FILE")

echo "idGroup : $GROUP_ID"
echo "mode    : $MODE"
echo "dryRun  : $DRY_RUN"
echo ""

BRANCH=$(jq -r \
  --arg env "$TARGET_ENV" \
  '.cd[] | select(.environment==$env) | .branch' \
  "$CONFIG_CICD" | head -n 1)

if [ -z "$BRANCH" ] || [ "$BRANCH" = "null" ]; then
  echo "ERROR no existe environment=$TARGET_ENV en CONFIG_CICD"
  exit 1
fi

CLUSTERS=$(jq -r \
  --arg env "$TARGET_ENV" \
  '.cd[] | select(.environment==$env) | .clusters[].name' \
  "$CONFIG_CICD" | paste -sd "," -)

echo "Environment : $TARGET_ENV"
echo "Branch      : $BRANCH"
echo "Clusters    : $CLUSTERS"
echo ""

echo "Validando grupo en GitLab..."

GROUP_INFO=$(curl -k -s \
  --header "PRIVATE-TOKEN:$ACCESS_TOKEN" \
  "$CI_API_V4_URL/groups/$GROUP_ID")

GROUP_NAME=$(echo "$GROUP_INFO" | jq -r '.full_path')

if [ -z "$GROUP_NAME" ] || [ "$GROUP_NAME" = "null" ]; then
  echo "ERROR grupo no encontrado idGroup=$GROUP_ID"
  echo "$GROUP_INFO" | jq .
  exit 1
fi

echo "Grupo encontrado: $GROUP_NAME"
echo ""

rm -f include.lst exclude.lst
touch include.lst exclude.lst

jq -r '.projects[]?' "$INPUT_FILE" > include.lst
jq -r '.exclude[]?' "$INPUT_FILE" > exclude.lst

echo "Lista include:"
cat include.lst || true
echo ""

echo "Lista exclude:"
cat exclude.lst || true
echo ""

echo "Consultando proyectos del grupo..."

rm -f projects_all.json projects_page.json projects_tmp.json
echo "[]" > projects_all.json

PAGE=1

while true
do
  URL="$CI_API_V4_URL/groups/$GROUP_ID/projects?per_page=100&page=$PAGE&archived=false"

  echo "Consultando pagina $PAGE"

  RESPONSE=$(curl -k -s \
    --header "PRIVATE-TOKEN:$ACCESS_TOKEN" \
    "$URL")

  TYPE=$(echo "$RESPONSE" | jq -r 'type')

  if [ "$TYPE" != "array" ]; then
    echo "ERROR respuesta inesperada consultando proyectos"
    echo "$RESPONSE" | jq .
    exit 1
  fi

  COUNT=$(echo "$RESPONSE" | jq 'length')

  if [ "$COUNT" = "0" ]; then
    break
  fi

  echo "$RESPONSE" > projects_page.json

  jq -s '.[0] + .[1]' projects_all.json projects_page.json > projects_tmp.json
  mv projects_tmp.json projects_all.json

  PAGE=$((PAGE+1))
done

TOTAL=$(jq 'length' projects_all.json)

echo ""
echo "Total proyectos encontrados en grupo: $TOTAL"
echo ""

echo "Filtrando proyectos segun mode=$MODE"

rm -f projects_filtered.ndjson projects_filtered.json
touch projects_filtered.ndjson

jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)"' projects_all.json |
while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH
do
  INCLUDE_MATCH="false"
  EXCLUDE_MATCH="false"

  if [ "$MODE" = "include" ]; then
    if grep -Fxq "$PROJECT_PATH" include.lst; then
      INCLUDE_MATCH="true"
    fi
  elif [ "$MODE" = "exclude" ]; then
    INCLUDE_MATCH="true"
  elif [ "$MODE" = "all" ]; then
    INCLUDE_MATCH="true"
  else
    echo "ERROR mode invalido: $MODE"
    echo "Valores permitidos: include, exclude, all"
    exit 1
  fi

  if grep -Fxq "$PROJECT_PATH" exclude.lst; then
    EXCLUDE_MATCH="true"
  fi

  if [ "$INCLUDE_MATCH" = "true" ] && [ "$EXCLUDE_MATCH" = "false" ]; then
    echo "{\"id\":$PROJECT_ID,\"path\":\"$PROJECT_PATH\",\"path_with_namespace\":\"$PROJECT_FULL_PATH\"}" >> projects_filtered.ndjson
  fi
done

if [ -s projects_filtered.ndjson ]; then
  jq -s '.' projects_filtered.ndjson > projects_filtered.json
else
  echo "[]" > projects_filtered.json
fi

SELECTED=$(jq 'length' projects_filtered.json)

echo "Proyectos seleccionados: $SELECTED"
jq -r '.[] | "  - \(.path) id=\(.id)"' projects_filtered.json
echo ""

echo "Validando existencia de rama $BRANCH en proyectos seleccionados..."

rm -f projects_valid.ndjson projects_missing_branch.ndjson projects_valid.json projects_missing_branch.json
touch projects_valid.ndjson projects_missing_branch.ndjson

BRANCH_ENC=$(printf '%s' "$BRANCH" | jq -sRr @uri)

jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)"' projects_filtered.json |
while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH
do
  echo "Validando rama $BRANCH en $PROJECT_PATH id=$PROJECT_ID"

  BRANCH_INFO=$(curl -k -s \
    --header "PRIVATE-TOKEN:$ACCESS_TOKEN" \
    "$CI_API_V4_URL/projects/$PROJECT_ID/repository/branches/$BRANCH_ENC")

  EXISTS=$(echo "$BRANCH_INFO" | jq -r 'if type=="object" and has("name") then "true" else "false" end')

  if [ "$EXISTS" = "true" ]; then
    echo "OK $PROJECT_PATH"
    echo "{\"id\":$PROJECT_ID,\"path\":\"$PROJECT_PATH\",\"path_with_namespace\":\"$PROJECT_FULL_PATH\"}" >> projects_valid.ndjson
  else
    MSG=$(echo "$BRANCH_INFO" | jq -r '.message // .error // "branch_not_found"')
    echo "SKIP $PROJECT_PATH sin rama $BRANCH detalle=$MSG"
    echo "{\"id\":$PROJECT_ID,\"path\":\"$PROJECT_PATH\",\"path_with_namespace\":\"$PROJECT_FULL_PATH\",\"detail\":\"$MSG\"}" >> projects_missing_branch.ndjson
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
echo "Seleccionados        : $SELECTED"
echo "Con rama valida      : $VALID"
echo "Sin rama             : $MISSING"
echo "======================================================"
echo ""

echo "Generando $OUTPUT_FILE"

rm -f "$OUTPUT_FILE"

echo "stages:" > "$OUTPUT_FILE"
echo "  - gate" >> "$OUTPUT_FILE"
echo "  - trigger" >> "$OUTPUT_FILE"
echo "" >> "$OUTPUT_FILE"

echo "variables:" >> "$OUTPUT_FILE"
echo "  TARGET_ENV: \"$TARGET_ENV\"" >> "$OUTPUT_FILE"
echo "  TARGET_BRANCH: \"$BRANCH\"" >> "$OUTPUT_FILE"
echo "  TARGET_CLUSTERS: \"$CLUSTERS\"" >> "$OUTPUT_FILE"
echo "  TARGET_GROUP_ID: \"$GROUP_ID\"" >> "$OUTPUT_FILE"
echo "  TARGET_GROUP_NAME: \"$GROUP_NAME\"" >> "$OUTPUT_FILE"
echo "  ORCH_DRY_RUN: \"$DRY_RUN\"" >> "$OUTPUT_FILE"
echo "" >> "$OUTPUT_FILE"

echo "gate_${TARGET_ENV}:" >> "$OUTPUT_FILE"
echo "  stage: gate" >> "$OUTPUT_FILE"
echo "  when: manual" >> "$OUTPUT_FILE"
echo "  allow_failure: false" >> "$OUTPUT_FILE"
echo "  image: quay.ocp.banorte.com/base/cicd/jq" >> "$OUTPUT_FILE"
echo "  tags:" >> "$OUTPUT_FILE"
echo "    - qro" >> "$OUTPUT_FILE"
echo "  script:" >> "$OUTPUT_FILE"
echo "    - echo \"Aprobando ejecución masiva del environment $TARGET_ENV\"" >> "$OUTPUT_FILE"
echo "    - echo \"Branch $BRANCH\"" >> "$OUTPUT_FILE"
echo "    - echo \"Grupo $GROUP_NAME id $GROUP_ID\"" >> "$OUTPUT_FILE"
echo "    - echo \"Proyectos con rama valida $VALID\"" >> "$OUTPUT_FILE"
echo "" >> "$OUTPUT_FILE"

if [ "$VALID" = "0" ]; then
  echo "no_projects_${TARGET_ENV}:" >> "$OUTPUT_FILE"
  echo "  stage: trigger" >> "$OUTPUT_FILE"
  echo "  needs:" >> "$OUTPUT_FILE"
  echo "    - gate_${TARGET_ENV}" >> "$OUTPUT_FILE"
  echo "  image: quay.ocp.banorte.com/base/cicd/jq" >> "$OUTPUT_FILE"
  echo "  tags:" >> "$OUTPUT_FILE"
  echo "    - qro" >> "$OUTPUT_FILE"
  echo "  script:" >> "$OUTPUT_FILE"
  echo "    - echo \"No hay proyectos con rama $BRANCH para environment $TARGET_ENV\"" >> "$OUTPUT_FILE"
  echo "" >> "$OUTPUT_FILE"
else
  jq -r '.[] | "\(.id)|\(.path)|\(.path_with_namespace)"' projects_valid.json |
  while IFS='|' read -r PROJECT_ID PROJECT_PATH PROJECT_FULL_PATH
  do
    SAFE_JOB=$(echo "trigger_${TARGET_ENV}_${PROJECT_PATH}" | tr -c 'A-Za-z0-9_' '_' | cut -c1-120)

    echo "${SAFE_JOB}:" >> "$OUTPUT_FILE"
    echo "  stage: trigger" >> "$OUTPUT_FILE"
    echo "  needs:" >> "$OUTPUT_FILE"
    echo "    - gate_${TARGET_ENV}" >> "$OUTPUT_FILE"
    echo "  variables:" >> "$OUTPUT_FILE"
    echo "    ORCH_ENV: \"$TARGET_ENV\"" >> "$OUTPUT_FILE"
    echo "    ORCH_BRANCH: \"$BRANCH\"" >> "$OUTPUT_FILE"
    echo "    ORCH_GROUP_ID: \"$GROUP_ID\"" >> "$OUTPUT_FILE"
    echo "    ORCH_PROJECT_ID: \"$PROJECT_ID\"" >> "$OUTPUT_FILE"
    echo "    ORCH_PROJECT_NAME: \"$PROJECT_PATH\"" >> "$OUTPUT_FILE"
    echo "  trigger:" >> "$OUTPUT_FILE"
    echo "    project: \"$PROJECT_FULL_PATH\"" >> "$OUTPUT_FILE"
    echo "    branch: \"$BRANCH\"" >> "$OUTPUT_FILE"
    echo "    strategy: depend" >> "$OUTPUT_FILE"
    echo "" >> "$OUTPUT_FILE"
  done
fi

echo ""
echo "===== $OUTPUT_FILE generado ====="
cat "$OUTPUT_FILE"
echo ""
echo "Archivo generado correctamente: $OUTPUT_FILE"
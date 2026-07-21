#!/usr/bin/env bash

set -euo pipefail

INPUT_FILE="${INPUT_FILE:-orchestrator-input.json}"

log() {
  echo ""
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
}

fail() {
  echo ""
  echo "[ERROR] $1"
  exit 1
}

gitlab_get() {
  curl -k -s \
    --header "PRIVATE-TOKEN:$ACCESS_TOKEN" \
    "$1"
}

validate_file() {
  local file="$1"

  [ -f "$file" ] || fail "No existe archivo $file"

  jq empty "$file" >/dev/null 2>&1 || fail "JSON inválido: $file"
}

#################################################################
# VALIDACIONES
#################################################################

validate_file "$INPUT_FILE"
validate_file "$CONFIG_CICD"

GROUP_ID=$(jq -r '.idGroup' "$INPUT_FILE")
ENVIRONMENT=$(jq -r '.environment' "$INPUT_FILE")
MODE=$(jq -r '.mode // "include"' "$INPUT_FILE")
DRY_RUN=$(jq -r '.dryRun // false' "$INPUT_FILE")
WHEN=$(jq -r '.when // "manual"' "$INPUT_FILE")

[ -n "$GROUP_ID" ] || fail "idGroup es obligatorio"

#################################################################
# BRANCH DESDE CONFIG_CICD
#################################################################

BRANCH=$(jq -r \
  --arg env "$ENVIRONMENT" \
  '.cd[]
   | select(.environment==$env)
   | .branch' \
  "$CONFIG_CICD" \
  | head -n1)

[ -n "$BRANCH" ] || fail "No existe environment=$ENVIRONMENT en CONFIG_CICD"

#################################################################
# GRUPO
#################################################################

GROUP_INFO=$(gitlab_get "$CI_API_V4_URL/groups/$GROUP_ID")

GROUP_NAME=$(echo "$GROUP_INFO" | jq -r '.full_path')

[ "$GROUP_NAME" != "null" ] || fail "Grupo no encontrado"

#################################################################
# CLUSTERS DEL AMBIENTE
#################################################################

CLUSTERS=$(jq -r \
  --arg env "$ENVIRONMENT" \
  '.cd[]
   | select(.environment==$env)
   | .clusters[]
   | .name' \
  "$CONFIG_CICD" |
  paste -sd "," -)

#################################################################
# LOG INICIAL
#################################################################

log "====================================================="
log "INICIO ORQUESTADOR"
log "====================================================="
log "Proyecto      : $CI_PROJECT_PATH"
log "Pipeline      : $CI_PIPELINE_ID"
log "Group ID      : $GROUP_ID"
log "Group Name    : $GROUP_NAME"
log "Environment   : $ENVIRONMENT"
log "Branch        : $BRANCH"
log "Clusters      : $CLUSTERS"
log "Mode          : $MODE"
log "Dry Run       : $DRY_RUN"
log "====================================================="

#################################################################
# OBTENER PROYECTOS DEL GRUPO
#################################################################

echo "[]" > projects_all.json

PAGE=1

while true
do

  URL="$CI_API_V4_URL/groups/$GROUP_ID/projects?per_page=100&page=$PAGE&archived=false"

  log "Consultando página $PAGE"

  RESPONSE=$(gitlab_get "$URL")

  TYPE=$(echo "$RESPONSE" | jq -r 'type')

  [ "$TYPE" = "array" ] || fail "Respuesta inválida API GitLab"

  COUNT=$(echo "$RESPONSE" | jq 'length')

  [ "$COUNT" -gt 0 ] || break

  echo "$RESPONSE" > page.json

  jq -s '.[0] + .[1]' \
    projects_all.json \
    page.json > tmp.json

  mv tmp.json projects_all.json

  PAGE=$((PAGE+1))

done

TOTAL=$(jq length projects_all.json)

log "Total proyectos encontrados: $TOTAL"

#################################################################
# FILTRADO
#################################################################

jq '.projects // []' "$INPUT_FILE" > include.json
jq '.exclude // []' "$INPUT_FILE" > exclude.json

if [ "$MODE" = "include" ]
then

  jq \
    --slurpfile inc include.json \
    --slurpfile exc exclude.json \
    '
    [
      .[]
      | select(
          (.path as $p | $inc[0] | index($p))
          and
          (
            ($exc[0] | index(.path))
            | not
          )
      )
    ]
    ' \
    projects_all.json > projects_filtered.json

elif [ "$MODE" = "exclude" ]
then

  jq \
    --slurpfile exc exclude.json \
    '
    [
      .[]
      | select(
          ($exc[0] | index(.path))
          | not
      )
    ]
    ' \
    projects_all.json > projects_filtered.json

else

  cp projects_all.json projects_filtered.json

fi

SELECTED=$(jq length projects_filtered.json)

log "Proyectos seleccionados: $SELECTED"

#################################################################
# VALIDAR RAMAS
#################################################################

echo "[]" > projects_valid.json
echo "[]" > projects_invalid.json

BRANCH_ENC=$(printf '%s' "$BRANCH" | jq -sRr @uri)

jq -r '.[] | "\(.id)|\(.path)"' projects_filtered.json |
while IFS='|' read -r PID PNAME
do

  log "Validando rama $BRANCH en $PNAME"

  BRANCH_API="$CI_API_V4_URL/projects/$PID/repository/branches/$BRANCH_ENC"

  BRANCH_INFO=$(gitlab_get "$BRANCH_API")

  EXISTS=$(echo "$BRANCH_INFO" |
    jq -r '
      if type=="object" and has("name")
      then "true"
      else "false"
      end
    ')

  if [ "$EXISTS" = "true" ]
  then

    jq \
      --argjson id "$PID" \
      --arg path "$PNAME" \
      '. + [{
          id:$id,
          path:$path
      }]' \
      projects_valid.json > tmp.json

    mv tmp.json projects_valid.json

  else

    jq \
      --argjson id "$PID" \
      --arg path "$PNAME" \
      '. + [{
          id:$id,
          path:$path
      }]' \
      projects_invalid.json > tmp.json

    mv tmp.json projects_invalid.json

  fi

done

VALID=$(jq length projects_valid.json)
INVALID=$(jq length projects_invalid.json)

log "Con rama      : $VALID"
log "Sin rama      : $INVALID"

#################################################################
# DISPARAR PIPELINES
#################################################################

jq -r '.[] | "\(.id)|\(.path)"' projects_valid.json |
while IFS='|' read -r PID PNAME
do

  echo ""
  echo "================================================"
  echo "Proyecto   : $PNAME"
  echo "Project ID : $PID"
  echo "Branch     : $BRANCH"
  echo "================================================"

  if [ "$DRY_RUN" = "true" ]
  then

    echo "DRY RUN ACTIVADO"
    continue

  fi

  RESPONSE=$(
    curl -k -s \
      --request POST \
      --header "PRIVATE-TOKEN:$ACCESS_TOKEN" \
      --form "ref=$BRANCH" \
      "$CI_API_V4_URL/projects/$PID/pipeline"
  )

  PIPELINE_ID=$(echo "$RESPONSE" | jq -r '.id // empty')
  PIPELINE_URL=$(echo "$RESPONSE" | jq -r '.web_url // empty')

  if [ -z "$PIPELINE_ID" ]
  then
    echo "$RESPONSE" | jq .
    fail "Error disparando pipeline de $PNAME"
  fi

  echo "Pipeline ID : $PIPELINE_ID"
  echo "URL         : $PIPELINE_URL"

done

#################################################################
# RESUMEN FINAL
#################################################################

echo ""
echo "======================================================"
echo "RESUMEN FINAL"
echo "======================================================"
echo "Grupo             : $GROUP_NAME"
echo "Group ID          : $GROUP_ID"
echo "Environment       : $ENVIRONMENT"
echo "Branch            : $BRANCH"
echo "Clusters          : $CLUSTERS"
echo "Total Grupo       : $TOTAL"
echo "Seleccionados     : $SELECTED"
echo "Con Rama          : $VALID"
echo "Sin Rama          : $INVALID"
echo "======================================================"
#!/usr/bin/env bash

set -euo pipefail

TARGET_ENV="${1}"

INPUT_FILE="${INPUT_FILE:-orchestrator-input.json}"

log(){
  echo ""
  echo "[INFO] $1"
}

fail(){
  echo ""
  echo "[ERROR] $1"
  exit 1
}

gitlab_get(){
  curl -k -s \
    --header "PRIVATE-TOKEN:$ACCESS_TOKEN" \
    "$1"
}

gitlab_post(){
  curl -k -s \
    --request POST \
    --header "PRIVATE-TOKEN:$ACCESS_TOKEN" \
    "$@"
}

###################################################################
# VALIDACIONES
###################################################################

[ -n "${TARGET_ENV}" ] || fail "Debe indicar environment"

[ -f "$INPUT_FILE" ] || fail "No existe $INPUT_FILE"

[ -f "$CONFIG_CICD" ] || fail "No existe variable File CONFIG_CICD"

jq empty "$INPUT_FILE" >/dev/null
jq empty "$CONFIG_CICD" >/dev/null

###################################################################
# INPUT
###################################################################

GROUP_ID=$(jq -r '.idGroup' "$INPUT_FILE")

MODE=$(jq -r '.mode // "include"' "$INPUT_FILE")

DRY_RUN=$(jq -r '.dryRun // false' "$INPUT_FILE")

WHEN=$(jq -r '.when // "manual"' "$INPUT_FILE")

[ "$GROUP_ID" != "null" ] || fail "idGroup obligatorio"

###################################################################
# ENVIRONMENT -> BRANCH
###################################################################

BRANCH=$(jq -r \
  --arg env "$TARGET_ENV" \
  '.cd[]
   | select(.environment==$env)
   | .branch' \
   "$CONFIG_CICD" | head -n1)

[ -n "$BRANCH" ] || fail "No existe environment=$TARGET_ENV"

###################################################################
# CLUSTERS
###################################################################

CLUSTERS=$(jq -r \
  --arg env "$TARGET_ENV" \
  '.cd[]
   | select(.environment==$env)
   | .clusters[]
   | .name' \
   "$CONFIG_CICD" \
   | paste -sd "," -)

###################################################################
# GRUPO
###################################################################

GROUP_INFO=$(gitlab_get \
  "$CI_API_V4_URL/groups/$GROUP_ID")

GROUP_NAME=$(echo "$GROUP_INFO" | jq -r '.full_path')

[ "$GROUP_NAME" != "null" ] || fail "Grupo inválido"

###################################################################
# LOG
###################################################################

echo ""
echo "================================================="
echo "ENVIRONMENT ORCHESTRATOR"
echo "================================================="
echo "Environment : $TARGET_ENV"
echo "Branch      : $BRANCH"
echo "Clusters    : $CLUSTERS"
echo "Group ID    : $GROUP_ID"
echo "Group Name  : $GROUP_NAME"
echo "Dry Run     : $DRY_RUN"
echo "================================================="
echo ""

###################################################################
# PROYECTOS
###################################################################

echo "[]" > projects_all.json

PAGE=1

while true
do

  URL="$CI_API_V4_URL/groups/$GROUP_ID/projects?per_page=100&page=$PAGE&archived=false"

  RESPONSE=$(gitlab_get "$URL")

  TYPE=$(echo "$RESPONSE" | jq -r 'type')

  [ "$TYPE" = "array" ] || fail "Respuesta inválida"

  COUNT=$(echo "$RESPONSE" | jq length)

  [ "$COUNT" -gt 0 ] || break

  echo "$RESPONSE" > page.json

  jq -s '.[0] + .[1]' \
    projects_all.json \
    page.json \
    > tmp.json

  mv tmp.json projects_all.json

  PAGE=$((PAGE+1))

done

###################################################################
# FILTRADO
###################################################################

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
  projects_all.json \
  > projects_filtered.json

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
  projects_all.json \
  > projects_filtered.json

else

  cp projects_all.json projects_filtered.json

fi

TOTAL_SELECTED=$(jq length projects_filtered.json)

echo ""
echo "Proyectos seleccionados: $TOTAL_SELECTED"
echo ""

###################################################################
# PRECHECK BRANCH
###################################################################

echo "[]" > projects_valid.json

BRANCH_ENC=$(printf '%s' "$BRANCH" | jq -sRr @uri)

jq -r '.[] | "\(.id)|\(.path)"' projects_filtered.json |
while IFS='|' read -r PID PNAME
do

  BRANCH_URL="$CI_API_V4_URL/projects/$PID/repository/branches/$BRANCH_ENC"

  BRANCH_INFO=$(gitlab_get "$BRANCH_URL")

  EXISTS=$(echo "$BRANCH_INFO" | jq -r '
    if type=="object" and has("name")
    then "true"
    else "false"
    end')

  if [ "$EXISTS" = "true" ]
  then

    echo "OK  $PNAME"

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

    echo "SKIP $PNAME (sin rama $BRANCH)"

  fi

done

###################################################################
# DISPARO
###################################################################

VALID=$(jq length projects_valid.json)

echo ""
echo "================================================="
echo "PIPELINES A EJECUTAR"
echo "================================================="
echo "Environment : $TARGET_ENV"
echo "Branch      : $BRANCH"
echo "Cantidad    : $VALID"
echo "================================================="
echo ""

jq -r '.[] | "\(.id)|\(.path)"' projects_valid.json |
while IFS='|' read -r PID PNAME
do

  echo ""
  echo "-------------------------------------------"
  echo "Proyecto : $PNAME"
  echo "ProjectID: $PID"
  echo "Branch   : $BRANCH"
  echo "-------------------------------------------"

  if [ "$DRY_RUN" = "true" ]
  then
      echo "DRY RUN -> NO SE DISPARA"
      continue
  fi

  RESPONSE=$(
    gitlab_post \
      --form "ref=$BRANCH" \
      "$CI_API_V4_URL/projects/$PID/pipeline"
  )

  PIPELINE_ID=$(echo "$RESPONSE" | jq -r '.id // empty')

  PIPELINE_URL=$(echo "$RESPONSE" | jq -r '.web_url // empty')

  if [ -z "$PIPELINE_ID" ]
  then
      echo "$RESPONSE" | jq .
      fail "Error creando pipeline para $PNAME"
  fi

  echo "Pipeline ID : $PIPELINE_ID"
  echo "Pipeline URL: $PIPELINE_URL"

done

echo ""
echo "================================================="
echo "FIN ENVIRONMENT $TARGET_ENV"
echo "================================================="
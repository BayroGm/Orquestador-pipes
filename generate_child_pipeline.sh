#!/usr/bin/env bash

set -e

INPUT_FILE="${INPUT_FILE:-orchestrator-input.json}"

echo ""
echo "====================================================="
echo "GENERATING CHILD PIPELINES"
echo "====================================================="
echo ""

[ -f "$INPUT_FILE" ] || {
  echo "ERROR no existe $INPUT_FILE"
  exit 1
}

[ -f "$CONFIG_CICD" ] || {
  echo "ERROR CONFIG_CICD debe ser File Variable"
  exit 1
}

jq empty "$INPUT_FILE" >/dev/null
jq empty "$CONFIG_CICD" >/dev/null

GROUP_ID=$(jq -r '.idGroup' "$INPUT_FILE")

if [ -z "$GROUP_ID" ] || [ "$GROUP_ID" = "null" ]; then
  echo "ERROR idGroup obligatorio"
  exit 1
fi

#########################################################
# GENERAR YAML POR ENVIRONMENT
#########################################################

chmod +x generate_environment_pipeline.sh

jq -r '.cd[].environment' "$CONFIG_CICD" |
while read ENV
do

  echo ""
  echo "Generando environment-${ENV}.yml"
  echo ""

  ./generate_environment_pipeline.sh "$ENV"

done

#########################################################
# GENERAR CHILD.YML
#########################################################

rm -f child.yml

echo "stages:" > child.yml

jq -r '.cd[].environment' "$CONFIG_CICD" |
while read ENV
do
  echo "  - ${ENV}" >> child.yml
done

echo "" >> child.yml

echo "variables:" >> child.yml
echo "  ORCH_GROUP_ID: \"$GROUP_ID\"" >> child.yml
echo "" >> child.yml

#########################################################
# JOB POR ENVIRONMENT
#########################################################

jq -r '.cd[].environment' "$CONFIG_CICD" |
while read ENV
do

  BRANCH=$(jq -r \
    --arg env "$ENV" \
    '.cd[]
     | select(.environment==$env)
     | .branch' \
     "$CONFIG_CICD" | head -n1)

  echo "deploy_all_${ENV}:" >> child.yml
  echo "  stage: ${ENV}" >> child.yml
  echo "  when: manual" >> child.yml

  echo "  trigger:" >> child.yml
  echo "    include:" >> child.yml
  echo "      - artifact: environment-${ENV}.yml" >> child.yml
  echo "        job: generate-child-pipeline" >> child.yml
  echo "    strategy: depend" >> child.yml

  echo "" >> child.yml

done

echo ""
echo "====================================================="
echo "CHILD.YML GENERADO"
echo "====================================================="
cat child.yml
echo "====================================================="
echo ""

echo ""
echo "Artifacts generados:"
echo ""

ls -la environment-*.yml

echo ""
echo "Proceso finalizado correctamente"
echo ""
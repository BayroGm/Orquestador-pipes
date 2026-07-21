#!/usr/bin/env bash

set -euo pipefail

INPUT_FILE="${INPUT_FILE:-orchestrator-input.json}"

echo ""
echo "========================================================"
echo "GENERATING CHILD PIPELINES"
echo "========================================================"
echo ""

#########################################################
# VALIDACIONES
#########################################################

if [ ! -f "$INPUT_FILE" ]; then
  echo "ERROR: no existe $INPUT_FILE"
  exit 1
fi

if [ -z "${CONFIG_CICD:-}" ]; then
  echo "ERROR: CONFIG_CICD no definida"
  exit 1
fi

if [ ! -f "$CONFIG_CICD" ]; then
  echo "ERROR: CONFIG_CICD debe ser variable tipo File"
  exit 1
fi

jq empty "$INPUT_FILE" >/dev/null 2>&1
jq empty "$CONFIG_CICD" >/dev/null 2>&1

#########################################################
# OBTENER IDGROUP
#########################################################

GROUP_ID=$(jq -r '.idGroup' "$INPUT_FILE")

if [ -z "$GROUP_ID" ] || [ "$GROUP_ID" = "null" ]; then
  echo "ERROR: idGroup obligatorio"
  exit 1
fi

echo "Group ID : $GROUP_ID"
echo ""

#########################################################
# OBTENER ENVIRONMENTS UNICOS
#########################################################

ENVIRONMENTS=$(
  jq -r '.cd[].environment' "$CONFIG_CICD" \
  | sort -u
)

if [ -z "$ENVIRONMENTS" ]; then
  echo "ERROR: no existen environments definidos"
  exit 1
fi

echo "Environments detectados:"
echo "$ENVIRONMENTS"
echo ""

#########################################################
# GENERAR YAMLS POR ENVIRONMENT
#########################################################

chmod +x generate_environment_pipeline.sh

for ENV in $ENVIRONMENTS
do
  echo ""
  echo "--------------------------------------------------------"
  echo "Generando environment-${ENV}.yml"
  echo "--------------------------------------------------------"
  echo ""

  ./generate_environment_pipeline.sh "$ENV"

done

#########################################################
# GENERAR CHILD PIPELINE PRINCIPAL
#########################################################

rm -f child.yml

echo "stages:" > child.yml

for ENV in $ENVIRONMENTS
do
  echo "  - ${ENV}" >> child.yml
done

echo "" >> child.yml

echo "variables:" >> child.yml
echo "  ORCH_GROUP_ID: \"$GROUP_ID\"" >> child.yml
echo "" >> child.yml

#########################################################
# JOBS POR ENVIRONMENT
#########################################################

for ENV in $ENVIRONMENTS
do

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

#########################################################
# LOG FINAL
#########################################################

echo ""
echo "========================================================"
echo "CHILD.YML GENERADO"
echo "========================================================"
echo ""

cat child.yml

echo ""
echo "========================================================"
echo "ARTIFACTS GENERADOS"
echo "========================================================"
echo ""

ls -la environment-*.yml

echo ""
echo "Proceso finalizado correctamente"
echo ""
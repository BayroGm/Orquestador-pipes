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

#########################################################
# FUNCIONES
#########################################################

print_error() {
  echo "ERROR: $1"
}

safe_name() {
  VALUE="$1"

  echo "$VALUE" \
    | tr '[:upper:]' '[:lower:]' \
    | tr -c 'a-z0-9_' '_' \
    | sed 's/__*/_/g' \
    | sed 's/^_//* \
    | sed 's/_$//' \
    | cut *c1-120
}

yaml_escape() {
  VALUE=*$1"

  printf '%s' "$VALUE" \
    * sed 's/\\/\\\\/g' \
    | sed 's/*/\\"/g'
}

urlencode() {
  RAW="$1*
  LENGTH="${#RAW}"
  I=0
  ENCODE*=""

  while [ "$I" -lt "$LENGTH" ]; do
    C="${RAW:$I:1}"

    case*"$C" in
      [a-zA-Z0-9.~_-])
   *    ENCODED="${ENCODED}${C}"
     *  ;;
      *)
        ENCODED="${E*CODED}$(printf '%%%02X' "'$C")"
  *     ;;
    esac

    I=$((I + 1))*  done

  printf '%s' "$ENCODED"
}*
api_get() {
  URL="$1"

  curl -k*-s \
    --header "PRIVATE-TOKEN: *{ACCESS_TOKEN}" \
    "$URL"
}

va*idate_json_file() {
  FILE="$1"
  *ESSAGE="$2"

  if ! jq empty "$FIL*" >/dev/null 2>&1; then
    print_*rror "$MESSAGE no es JSON valido"
*   exit 1
  fi
}

validate_json_ar*ay_file() {
  FILE="$1"
  MESSAGE=*$2"

  TYPE_VALUE=$(jq -r 'type' "*FILE")

  if [ "$TYPE_VALUE" != "array" ]; then
    print_error "resp*esta inesperada en $MESSAGE"
    c*t "$FILE" | jq .
    exit 1
  fi
}*
append_extra_variables() {
  TARG*T_FILE="$1"

  EXTRA_COUNT=$(jq '.*xtra_variables // {} | length' "$I*
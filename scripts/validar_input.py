#!/usr/bin/env python3
"""
validar_input.py
Lee y valida el input JSON del orquestador (ORCH_INPUT).

Formato esperado:
  {
    "folio": "123456",
    "chg": "CHG0012345",
    "comentarios": "13/10/2026",
    "id_proyectos": [7146]
  }

De donde se lee el input segun la rama:
  - dev        : variable ORCH_INPUT capturada al correr el pipeline.
  - qa / main  : archivo orch_input.json del repo. Ese archivo lo escribe el job
                 create-merge en la rama anterior y llega por MR (dev -> qa -> main).
                 En estas ramas ORCH_INPUT se ignora: el flujo exige el merge.
  - otras ramas: variable ORCH_INPUT (folio y chg no son obligatorios).

Uso:
  python3 scripts/validar_input.py            # valida e imprime el input
  from validar_input import parse_input       # lista de IDs (generate_run_child.py, etc.)
  from validar_input import parse_input_full  # dict completo (crear_merge_request.py)
"""
import json
import os
import re
import sys


INPUT_FILE = os.getenv("ORCH_INPUT_FILE", "orch_input.json").strip() or "orch_input.json"

# Ramas que reciben el input por merge (archivo del repo)
BRANCHES_POR_MERGE = ("qa", "main")
# Ramas donde folio y chg son obligatorios (van en el titulo del MR)
BRANCHES_CON_CAMBIO = ("dev", "qa", "main")

FOLIO_RE = re.compile(r"^[A-Za-z0-9_-]+$")
CHG_RE = re.compile(r"^CHG\d+$")


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def current_branch():
    return os.getenv("CI_COMMIT_BRANCH", "").strip()


def read_raw():
    """Devuelve el JSON crudo segun la rama (ORCH_INPUT o archivo orch_input.json)."""
    branch = current_branch()

    if branch in BRANCHES_POR_MERGE:
        if not os.path.isfile(INPUT_FILE):
            fail(
                f"No existe {INPUT_FILE} en la rama {branch}. Esta rama solo se ejecuta "
                "despues de un merge desde la rama anterior (dev -> qa -> main)."
            )
        with open(INPUT_FILE, "r", encoding="utf-8") as file:
            print(f"Input tomado de {INPUT_FILE} (rama {branch}, recibido por merge)")
            return file.read()

    return os.getenv("ORCH_INPUT", "")


def parse_input_full(raw=None):
    """
    Retorna dict normalizado:
      {"folio": str, "chg": str, "comentarios": str, "id_proyectos": [int, ...]}
    Termina el proceso con error si el input no es valido.
    """
    if raw is None:
        raw = read_raw()
    raw = (raw or "").strip()

    if not raw:
        fail(
            "ORCH_INPUT esta vacio. Al correr el pipeline captura la variable ORCH_INPUT con el JSON: "
            '{"folio": "123456", "chg": "CHG0012345", "comentarios": "13/10/2026", "id_proyectos": [1234, 4567]}'
        )

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        fail(f"ORCH_INPUT no es JSON valido: {error}")

    if not isinstance(data, dict):
        fail('ORCH_INPUT debe ser un objeto JSON: {"folio": ..., "chg": ..., "comentarios": ..., "id_proyectos": [...]}')

    folio = str(data.get("folio") or "").strip()
    chg = str(data.get("chg") or "").strip().upper()
    comentarios = str(data.get("comentarios") or "").strip()

    if current_branch() in BRANCHES_CON_CAMBIO:
        if not folio:
            fail('Falta "folio" en ORCH_INPUT (ej: "123456")')
        if not FOLIO_RE.match(folio):
            fail(f'"folio" solo acepta letras, numeros, guion y guion bajo. Recibido: {folio!r}')
        if not chg:
            fail('Falta "chg" en ORCH_INPUT (ej: "CHG0012345")')
        if not CHG_RE.match(chg):
            fail(f'"chg" debe tener el formato CHG + numeros (ej: CHG0012345). Recibido: {chg!r}')

    ids_raw = data.get("id_proyectos")

    if not isinstance(ids_raw, list):
        fail('Falta "id_proyectos" o no es una lista')

    if not ids_raw:
        fail('"id_proyectos" esta vacio. Agrega al menos un ID de proyecto GitLab')

    ids = []
    invalid = []

    for item in ids_raw:
        if isinstance(item, bool):
            invalid.append(item)
        elif isinstance(item, int) and item > 0:
            ids.append(item)
        elif isinstance(item, str) and item.strip().isdigit() and int(item.strip()) > 0:
            ids.append(int(item.strip()))
        else:
            invalid.append(item)

    if invalid:
        fail(f'"id_proyectos" solo acepta IDs numericos de GitLab. Invalidos: {invalid}')

    return {
        "folio": folio,
        "chg": chg,
        "comentarios": comentarios,
        "id_proyectos": list(dict.fromkeys(ids)),
    }


def parse_input(raw=None):
    """
    Retorna la lista de IDs de proyecto (int, sin duplicados, en orden).
    Termina el proceso con error si el input no es valido.
    """
    return parse_input_full(raw)["id_proyectos"]


def main():
    data = parse_input_full()
    print("====================================")
    print("Input validado")
    print("====================================")
    print(f"Rama                 : {current_branch() or '(local)'}")
    print(f"Folio                : {data['folio'] or '(sin folio)'}")
    print(f"CHG                  : {data['chg'] or '(sin chg)'}")
    print(f"Comentarios          : {data['comentarios'] or '(sin comentarios)'}")
    print(f"Proyectos solicitados: {len(data['id_proyectos'])}")
    for project_id in data["id_proyectos"]:
        print(f"  - {project_id}")


if __name__ == "__main__":
    main()

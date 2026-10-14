#!/usr/bin/env python3
"""
validar_input.py
Lee y valida el input JSON del orquestador, capturado al correr el pipeline
en la variable ORCH_INPUT.

Formato esperado:
  {
    "id_proyectos": [1234, 4567, 7890]
  }

Uso:
  python3 scripts/validar_input.py            # valida e imprime los IDs
  from validar_input import parse_input       # usado por generate_run_child.py
"""
import json
import os
import sys


def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)


def parse_input(raw=None):
    """
    Retorna la lista de IDs de proyecto (int, sin duplicados, en orden).
    Termina el proceso con error si el input no es valido.
    """
    if raw is None:
        raw = os.getenv("ORCH_INPUT", "")
    raw = (raw or "").strip()

    if not raw:
        fail(
            "ORCH_INPUT esta vacio. Al correr el pipeline captura la variable "
            'ORCH_INPUT con el JSON: {"id_proyectos": [1234, 4567]}'
        )

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        fail(f"ORCH_INPUT no es JSON valido: {error}")

    if not isinstance(data, dict):
        fail('ORCH_INPUT debe ser un objeto JSON: {"id_proyectos": [...]}')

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

    return list(dict.fromkeys(ids))


def main():
    ids = parse_input()
    print("====================================")
    print("Input validado")
    print("====================================")
    print(f"Proyectos solicitados: {len(ids)}")
    for project_id in ids:
        print(f"  - {project_id}")


if __name__ == "__main__":
    main()

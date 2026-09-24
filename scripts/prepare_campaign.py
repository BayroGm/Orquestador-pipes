#!/usr/bin/env python3
"""
Entry point de la etapa PREPARE del pipeline GIR principal.

Qué hace, en orden:
  1. Lee Golden-Image-Refresh/gir.json desde datos_orquestador.
  2. Valida que sea una lista de project_id válidos (sin red).
  3. Enriquece cada project_id contra la API de GitLab.
  4. Genera el GIR_ID de la campaña.
  5. Agrupa los proyectos en chunks (ejecuciones-pendientes.json).
  6. Persiste gir.json (copia congelada) + ejecuciones-pendientes.json
     en datos_orquestador, dentro de Golden-Image-Refresh/<GIR_ID>/.
  7. Escribe un "campaign-pointer.json" en la rama golden-image-refresh-aux
     de este mismo repositorio. Ese commit dispara automáticamente el
     pipeline GIR auxiliar (Modo PREPARE_MR), que es quien crea el MR.

Si CUALQUIER cosa falla (validación, API, escritura), el job termina
con exit code != 0 y con un mensaje claro. No se hace commit parcial:
primero se persiste todo en datos_orquestador y, solo si eso tuvo
éxito, se dispara el pointer hacia gir-auxiliar.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from typing import Optional

# Permite ejecutar tanto como `python scripts/prepare_campaign.py`
# (dentro del job de CI) como en pruebas unitarias.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.lib.campaign import (
    CampaignValidationError,
    build_execution_document,
    build_groups,
    enrich_projects,
    generate_gir_id,
    validate_project_ids,
)
from scripts.lib.config import ConfigError, PrepareConfig, load_config
from scripts.lib.gitlab_client import (
    CommitCreationError,
    FileNotFoundInRepoError,
    GitLabAPIError,
    GitLabClient,
)


class PrepareFailed(Exception):
    """Error controlado: ya se imprimió el detalle, solo hay que salir con 1."""


def _print_block(title: str, lines: list) -> None:
    print(f"\n=== {title} ===")
    for line in lines:
        print(f"  - {line}")
    print()


def load_gir_json(client: GitLabClient, config: PrepareConfig) -> list:
    """Lee y parsea Golden-Image-Refresh/gir.json desde datos_orquestador."""
    try:
        raw_text = client.get_file(
            project=config.datos_orquestador_project,
            file_path=config.gir_json_path,
            ref=config.datos_orquestador_branch,
        )
    except FileNotFoundInRepoError as exc:
        raise PrepareFailed(
            f"No se encontró '{config.gir_json_path}' en la rama "
            f"'{config.datos_orquestador_branch}' de "
            f"'{config.datos_orquestador_project}'. Detalle: {exc}"
        ) from exc
    except GitLabAPIError as exc:
        raise PrepareFailed(f"Error de API leyendo gir.json: {exc}") from exc

    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise PrepareFailed(
            f"'{config.gir_json_path}' no contiene JSON válido: {exc}"
        ) from exc


def persist_campaign_in_datos_orquestador(
    client: GitLabClient,
    config: PrepareConfig,
    gir_id: str,
    project_ids: list,
    execution_document: dict,
) -> dict:
    """
    Crea, en un solo commit, los dos archivos de la campaña dentro de
    datos_orquestador. Un solo commit evita dejar la carpeta a medias
    si algo falla a mitad de camino.
    """
    folder = f"{config.gir_data_dir}/{gir_id}"
    gir_json_content = json.dumps(project_ids, indent=2, ensure_ascii=False) + "\n"
    execution_content = json.dumps(execution_document, indent=2, ensure_ascii=False) + "\n"

    actions = [
        {
            "action": "create",
            "file_path": f"{folder}/gir.json",
            "content": gir_json_content,
        },
        {
            "action": "create",
            "file_path": f"{folder}/ejecuciones-pendientes.json",
            "content": execution_content,
        },
    ]

    try:
        return client.create_commit(
            project=config.datos_orquestador_project,
            branch=config.datos_orquestador_branch,
            commit_message=f"chore(gir): preparar campaña {gir_id}",
            actions=actions,
        )
    except CommitCreationError as exc:
        # Lo más probable: colisión de GIR_ID (ya existe esa carpeta).
        # Dado el formato del ID (fecha+hora+pipeline_id) esto sería
        # anómalo, pero no debemos sobrescribir una campaña existente.
        raise PrepareFailed(
            f"No se pudo crear la campaña '{gir_id}' en datos_orquestador "
            f"(¿ya existe esa carpeta?). Detalle: {exc}"
        ) from exc
    except GitLabAPIError as exc:
        raise PrepareFailed(f"Error de API persistiendo la campaña: {exc}") from exc


def trigger_aux_pipeline(
    client: GitLabClient,
    config: PrepareConfig,
    gir_id: str,
    execution_document: dict,
    datos_orquestador_commit: dict,
) -> dict:
    """
    Escribe/actualiza el campaign-pointer.json en la rama
    golden-image-refresh-aux de ESTE repositorio. El push resultante
    dispara automáticamente el pipeline GIR auxiliar.
    """
    pointer = {
        "gir_id": gir_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "datos_orquestador_project": config.datos_orquestador_project,
        "datos_orquestador_branch": config.datos_orquestador_branch,
        "data_path": f"{config.gir_data_dir}/{gir_id}",
        "datos_orquestador_commit_sha": datos_orquestador_commit.get("id"),
        "root_pipeline": execution_document["root_pipeline"],
        "total_projects": execution_document["total_projects"],
        "total_groups": execution_document["total_groups"],
        "chunk_size": execution_document["chunk_size"],
    }
    content = json.dumps(pointer, indent=2, ensure_ascii=False) + "\n"
    commit_message = f"chore(gir): disparar preparación de MR para {gir_id}"

    # El archivo pointer puede ya existir de una campaña anterior ->
    # intentamos "create" y, si ya existe, reintentamos con "update".
    try:
        return client.create_commit(
            project=config.orchestrator_project_id,
            branch=config.aux_branch,
            commit_message=commit_message,
            actions=[
                {"action": "create", "file_path": config.aux_pointer_path, "content": content}
            ],
        )
    except CommitCreationError:
        try:
            return client.create_commit(
                project=config.orchestrator_project_id,
                branch=config.aux_branch,
                commit_message=commit_message,
                actions=[
                    {
                        "action": "update",
                        "file_path": config.aux_pointer_path,
                        "content": content,
                    }
                ],
            )
        except GitLabAPIError as exc:
            raise PrepareFailed(
                f"La campaña '{gir_id}' SÍ quedó persistida en datos_orquestador, "
                f"pero no se pudo disparar el pipeline auxiliar (rama "
                f"'{config.aux_branch}'). Detalle: {exc}. "
                f"Puedes re-disparar manualmente creando/actualizando "
                f"'{config.aux_pointer_path}' en esa rama con el contenido "
                f"de la campaña '{gir_id}'."
            ) from exc
    except GitLabAPIError as exc:
        raise PrepareFailed(
            f"La campaña '{gir_id}' SÍ quedó persistida en datos_orquestador, "
            f"pero no se pudo disparar el pipeline auxiliar. Detalle: {exc}"
        ) from exc


def run(config: PrepareConfig, client: GitLabClient, now: Optional[datetime] = None) -> dict:
    """
    Orquesta toda la etapa PREPARE. Regresa un dict-resumen (útil para
    pruebas y para imprimir en el log del job). Lanza PrepareFailed con
    un mensaje ya formateado ante cualquier error esperado.
    """
    # 1. Leer gir.json
    raw_content = load_gir_json(client, config)

    # 2. Validar estructura (sin red)
    try:
        project_ids = validate_project_ids(raw_content)
    except CampaignValidationError as exc:
        _print_block(f"gir.json inválido ({config.gir_json_path})", exc.errors)
        raise PrepareFailed(
            f"gir.json tiene {len(exc.errors)} error(es) de validación. Ver detalle arriba."
        ) from exc

    # 3. Enriquecer contra la API
    enrichment = enrich_projects(client, project_ids)
    if not enrichment.ok:
        _print_block("Proyectos con problemas", enrichment.errors)
        raise PrepareFailed(
            f"{len(enrichment.errors)} proyecto(s) no pudieron validarse contra GitLab. "
            "Ver detalle arriba."
        )

    # 4. Generar GIR_ID
    gir_id = generate_gir_id(root_pipeline_id=config.root_pipeline_id, now=now)

    # 5. Agrupar en chunks
    groups = build_groups(enrichment.projects, chunk_size=config.chunk_size)
    execution_document = build_execution_document(
        gir_id=gir_id,
        root_pipeline_id=config.root_pipeline_id,
        root_pipeline_url=config.root_pipeline_url,
        chunk_size=config.chunk_size,
        groups=groups,
        created_at=now,
    )

    # 6. Persistir en datos_orquestador (un solo commit, todo o nada)
    datos_commit = persist_campaign_in_datos_orquestador(
        client, config, gir_id, project_ids, execution_document
    )

    # 7. Disparar el pipeline auxiliar (Modo PREPARE_MR)
    aux_commit = trigger_aux_pipeline(
        client, config, gir_id, execution_document, datos_commit
    )

    summary = {
        "gir_id": gir_id,
        "total_projects": execution_document["total_projects"],
        "total_groups": execution_document["total_groups"],
        "chunk_size": config.chunk_size,
        "datos_orquestador_commit": datos_commit.get("id"),
        "aux_trigger_commit": aux_commit.get("id"),
        "data_path": f"{config.gir_data_dir}/{gir_id}",
    }

    _print_block(
        "Campaña preparada exitosamente",
        [
            f"GIR_ID: {summary['gir_id']}",
            f"Proyectos: {summary['total_projects']} en {summary['total_groups']} grupo(s) "
            f"(chunk_size={summary['chunk_size']})",
            f"Datos: {config.datos_orquestador_project}:{summary['data_path']}",
            f"Commit datos_orquestador: {summary['datos_orquestador_commit']}",
            f"Commit disparador ({config.aux_branch}): {summary['aux_trigger_commit']}",
        ],
    )
    return summary


def main() -> int:
    try:
        config = load_config(dict(os.environ))
    except ConfigError as exc:
        print(f"ERROR de configuración: {exc}", file=sys.stderr)
        return 1

    client = GitLabClient(base_url=config.gitlab_base_url, token=config.gitlab_token)

    try:
        run(config, client)
    except PrepareFailed as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())

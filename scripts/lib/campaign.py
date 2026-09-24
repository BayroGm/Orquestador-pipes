"""
Lógica de negocio de la etapa PREPARE de una campaña Golden Image Refresh.

Esta capa NO sabe nada de GitLab CI, variables de entorno ni de cómo se
persisten los archivos. Solo recibe datos y produce estructuras de datos
(dicts) listas para serializar a JSON. Esto permite probarla con datos
simulados (sin red) y reutilizarla igual desde la CLI o desde la CI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, List, Optional

from .gitlab_client import (
    GitLabClient,
    ProjectInfo,
    ProjectNotFoundError,
    GitLabAPIError,
)


# --------------------------------------------------------------------- #
# Errores de validación
# --------------------------------------------------------------------- #
class CampaignValidationError(Exception):
    """
    Error de validación de gir.json. Contiene la lista completa de
    problemas encontrados (no solo el primero), para que el job de CI
    pueda mostrar todos los errores de una sola vez.
    """

    def __init__(self, errors: List[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


# --------------------------------------------------------------------- #
# Validación del gir.json editado por developers
# --------------------------------------------------------------------- #
def validate_project_ids(raw_content) -> List[int]:
    """
    Valida la estructura mínima de Golden-Image-Refresh/gir.json.

    Reglas:
      - Debe ser una lista (arreglo JSON).
      - No debe estar vacía.
      - Cada elemento debe ser un entero positivo (project_id).
      - No se permiten IDs duplicados (se reporta como error, no se
        deduplica en silencio, para que el developer lo corrija).

    Retorna la lista de project_ids si todo es válido.
    Lanza CampaignValidationError con TODOS los errores encontrados.
    """
    errors: List[str] = []

    if not isinstance(raw_content, list):
        raise CampaignValidationError(
            [f"gir.json debe ser un arreglo JSON, se recibió: {type(raw_content).__name__}"]
        )

    if len(raw_content) == 0:
        raise CampaignValidationError(["gir.json está vacío: no hay proyectos que procesar"])

    seen = set()
    duplicates = set()
    valid_ids: List[int] = []

    for index, value in enumerate(raw_content):
        # bool es subclase de int en Python -> lo excluimos explícitamente
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append(
                f"Elemento en posición {index} no es un project_id entero válido: {value!r}"
            )
            continue

        if value <= 0:
            errors.append(f"Elemento en posición {index} debe ser positivo: {value}")
            continue

        if value in seen:
            duplicates.add(value)
        seen.add(value)
        valid_ids.append(value)

    if duplicates:
        errors.append(
            "gir.json contiene project_id duplicados: "
            + ", ".join(str(d) for d in sorted(duplicates))
        )

    if errors:
        raise CampaignValidationError(errors)

    return valid_ids


# --------------------------------------------------------------------- #
# Enriquecimiento vía API de GitLab
# --------------------------------------------------------------------- #
@dataclass
class EnrichmentResult:
    projects: List[ProjectInfo] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0


def enrich_projects(client: GitLabClient, project_ids: Iterable[int]) -> EnrichmentResult:
    """
    Consulta cada project_id contra la API de GitLab y regresa la
    metadata real (nombre, path, url, default_branch).

    No lanza excepción ante un proyecto inválido individual: acumula
    el error para poder reportar TODOS los proyectos con problema en
    un solo fallo del job, en vez de fallar en el primero.
    """
    result = EnrichmentResult()

    for project_id in project_ids:
        try:
            info = client.get_project(project_id)
        except ProjectNotFoundError:
            result.errors.append(
                f"project_id {project_id}: no existe o el token no tiene acceso (404)"
            )
            continue
        except GitLabAPIError as exc:
            result.errors.append(f"project_id {project_id}: error de API - {exc}")
            continue

        if not info.default_branch:
            result.errors.append(
                f"project_id {project_id} ({info.path_with_namespace}): "
                "no tiene default_branch definida (¿repositorio vacío?)"
            )
            continue

        result.projects.append(info)

    return result


# --------------------------------------------------------------------- #
# Generación del GIR_ID
# --------------------------------------------------------------------- #
def generate_gir_id(root_pipeline_id: int, now: Optional[datetime] = None) -> str:
    """
    Formato: GIR-YYYYMMDD-HHMMSS-P<root_pipeline_id>

    Ejemplo: GIR-20260923-170530-P528251

    - Fecha/hora: momento de creación de la campaña (para lectura humana
      y para ordenar campañas cronológicamente por nombre de carpeta).
    - root_pipeline_id: CI_PIPELINE_ID del pipeline GIR principal que
      originó la campaña -> permite ir directo al pipeline real de
      GitLab sin tener que buscarlo.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y%m%d-%H%M%S")
    return f"GIR-{timestamp}-P{root_pipeline_id}"


# --------------------------------------------------------------------- #
# Agrupamiento en chunks
# --------------------------------------------------------------------- #
def build_groups(projects: List[ProjectInfo], chunk_size: int) -> List[dict]:
    """
    Divide la lista de proyectos ya enriquecidos en grupos (chunks) de
    tamaño configurable y arma la estructura de cada proyecto dentro
    del grupo, con todos los campos operativos en null/pending, listos
    para que las siguientes etapas los vayan actualizando.
    """
    if chunk_size <= 0:
        raise ValueError(f"chunk_size debe ser mayor a 0, se recibió: {chunk_size}")

    groups: List[dict] = []
    for group_index, start in enumerate(range(0, len(projects), chunk_size), start=1):
        chunk = projects[start : start + chunk_size]
        group_id = f"G{group_index:02d}"
        groups.append(
            {
                "group_id": group_id,
                "status": "pending",
                "projects": [_new_project_entry(p) for p in chunk],
            }
        )
    return groups


def _new_project_entry(info: ProjectInfo) -> dict:
    return {
        "project_id": info.project_id,
        "project_name": info.name,
        "project_path": info.path_with_namespace,
        "project_url": info.web_url,
        "default_branch": info.default_branch,
        "status": "pending",
        "gir_branch": {
            "name": "golden-image-refresh",
            "existed_before": None,
            "created_by_campaign": None,
        },
        "gir_pipeline": {
            "pipeline_id": None,
            "pipeline_url": None,
            "status": None,
            "attempt": 0,
        },
        "merge_request": {
            "iid": None,
            "reference": None,
            "url": None,
            "state": None,
            "merge_commit_sha": None,
        },
        "main_pipeline": {
            "pipeline_id": None,
            "pipeline_url": None,
            "status": None,
        },
        "retry_count": 0,
        "error": None,
        "updated_at": None,
    }


# --------------------------------------------------------------------- #
# Construcción del documento completo de ejecución
# --------------------------------------------------------------------- #
def build_execution_document(
    gir_id: str,
    root_pipeline_id: int,
    root_pipeline_url: str,
    chunk_size: int,
    groups: List[dict],
    created_at: Optional[datetime] = None,
) -> dict:
    if created_at is None:
        created_at = datetime.now(timezone.utc)

    total_projects = sum(len(g["projects"]) for g in groups)

    return {
        "schema_version": 1,
        "gir_id": gir_id,
        "status": "prepared",
        "created_at": created_at.isoformat(),
        "chunk_size": chunk_size,
        "total_projects": total_projects,
        "total_groups": len(groups),
        "root_pipeline": {
            "pipeline_id": root_pipeline_id,
            "pipeline_url": root_pipeline_url,
        },
        "campaign_merge_request": {
            "project_id": None,
            "iid": None,
            "reference": None,
            "url": None,
            "source_branch": "golden-image-refresh-aux",
            "target_branch": "golden-image-refresh",
            "head_sha": None,
            "merge_commit_sha": None,
            "state": None,
        },
        "groups": groups,
    }

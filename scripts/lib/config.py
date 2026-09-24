"""
Lectura y validación de la configuración (variables de entorno) que
necesita la etapa PREPARE. Aislar esto en un solo lugar permite:

  - Fallar rápido y con un mensaje claro si falta una variable, en vez
    de un traceback confuso a medio proceso.
  - Probar prepare_campaign.run() sin depender de os.environ real.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(Exception):
    """Falta o es inválida una variable de entorno requerida."""


@dataclass
class PrepareConfig:
    # Conexión a GitLab
    gitlab_base_url: str
    gitlab_token: str

    # Repositorio de datos (datos_orquestador)
    datos_orquestador_project: str  # project_id o "grupo/datos_orquestador"
    datos_orquestador_branch: str
    gir_json_path: str
    gir_data_dir: str

    # Repositorio orquestador (este mismo repo, el que corre el pipeline)
    orchestrator_project_id: str
    aux_branch: str
    aux_pointer_path: str

    # Pipeline raíz que originó la campaña
    root_pipeline_id: int
    root_pipeline_url: str

    # Parámetros de la campaña
    chunk_size: int


def _require(env: dict, name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"Falta la variable de entorno requerida: {name}")
    return value


def load_config(env: dict) -> PrepareConfig:
    """
    Construye PrepareConfig a partir de un diccionario tipo os.environ.
    Se recibe `env` explícito (no se lee os.environ aquí) para que sea
    trivial de probar con un dict simulado.
    """
    errors = []

    def safe_require(name: str) -> str:
        try:
            return _require(env, name)
        except ConfigError as exc:
            errors.append(str(exc))
            return ""

    gitlab_base_url = safe_require("CI_SERVER_URL")
    gitlab_token = safe_require("GITLAB_TOKEN")
    datos_orquestador_project = safe_require("DATOS_ORQUESTADOR_PROJECT")
    orchestrator_project_id = safe_require("CI_PROJECT_ID")
    root_pipeline_id_raw = safe_require("CI_PIPELINE_ID")
    root_pipeline_url = safe_require("CI_PIPELINE_URL")

    datos_orquestador_branch = env.get("DATOS_ORQUESTADOR_BRANCH", "main").strip() or "main"
    gir_json_path = (
        env.get("GIR_JSON_PATH", "Golden-Image-Refresh/gir.json").strip()
        or "Golden-Image-Refresh/gir.json"
    )
    gir_data_dir = env.get("GIR_DATA_DIR", "Golden-Image-Refresh").strip() or "Golden-Image-Refresh"
    aux_branch = (
        env.get("AUX_BRANCH", "golden-image-refresh-aux").strip() or "golden-image-refresh-aux"
    )
    aux_pointer_path = (
        env.get("AUX_POINTER_PATH", ".gir/campaign-pointer.json").strip()
        or ".gir/campaign-pointer.json"
    )

    chunk_size_raw = env.get("CHUNK_SIZE", "20").strip() or "20"

    root_pipeline_id = 0
    if root_pipeline_id_raw:
        try:
            root_pipeline_id = int(root_pipeline_id_raw)
        except ValueError:
            errors.append(f"CI_PIPELINE_ID no es un entero válido: {root_pipeline_id_raw!r}")

    chunk_size = 20
    try:
        chunk_size = int(chunk_size_raw)
        if chunk_size <= 0:
            errors.append(f"CHUNK_SIZE debe ser mayor a 0, se recibió: {chunk_size}")
    except ValueError:
        errors.append(f"CHUNK_SIZE no es un entero válido: {chunk_size_raw!r}")

    if errors:
        raise ConfigError("; ".join(errors))

    return PrepareConfig(
        gitlab_base_url=gitlab_base_url,
        gitlab_token=gitlab_token,
        datos_orquestador_project=datos_orquestador_project,
        datos_orquestador_branch=datos_orquestador_branch,
        gir_json_path=gir_json_path,
        gir_data_dir=gir_data_dir,
        orchestrator_project_id=orchestrator_project_id,
        aux_branch=aux_branch,
        aux_pointer_path=aux_pointer_path,
        root_pipeline_id=root_pipeline_id,
        root_pipeline_url=root_pipeline_url,
        chunk_size=chunk_size,
    )

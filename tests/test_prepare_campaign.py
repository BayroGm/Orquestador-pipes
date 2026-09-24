"""
Pruebas de integración (sin red) del orquestador de la etapa PREPARE.

Se usa un FakeGitLabClient que implementa la misma interfaz que
GitLabClient (get_project, get_file, create_commit) pero en memoria,
simulando el estado real de datos_orquestador y del repo orquestador.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.config import PrepareConfig
from scripts.lib.gitlab_client import (
    CommitCreationError,
    FileNotFoundInRepoError,
    ProjectInfo,
    ProjectNotFoundError,
)
from scripts.prepare_campaign import PrepareFailed, run


class FakeGitLabClient:
    """
    Simula:
      - Un "proyecto" datos_orquestador con archivos por rama.
      - Metadata de proyectos de aplicación (para enrich_projects).
      - El repo orquestador donde se escribe el pointer.
    """

    def __init__(self):
        # files[project][branch][path] = content
        self.files = {}
        self.projects_metadata = {}
        self.commits = []  # historial de todos los commits creados

    # --- helpers de setup para las pruebas ---
    def seed_file(self, project, branch, path, content):
        self.files.setdefault(project, {}).setdefault(branch, {})[path] = content

    def seed_project(self, project_id, name, path_with_namespace, web_url, default_branch="main"):
        self.projects_metadata[project_id] = ProjectInfo(
            project_id=project_id,
            name=name,
            path_with_namespace=path_with_namespace,
            web_url=web_url,
            default_branch=default_branch,
        )

    # --- interfaz compatible con GitLabClient ---
    def get_project(self, project):
        if project not in self.projects_metadata:
            raise ProjectNotFoundError(f"{project} no existe", status_code=404)
        return self.projects_metadata[project]

    def get_file(self, project, file_path, ref):
        branch_files = self.files.get(project, {}).get(ref, {})
        if file_path not in branch_files:
            raise FileNotFoundInRepoError(
                f"{file_path} no existe en {project}@{ref}", status_code=404
            )
        return branch_files[file_path]

    def create_commit(self, project, branch, commit_message, actions):
        branch_files = self.files.setdefault(project, {}).setdefault(branch, {})
        for action in actions:
            path = action["file_path"]
            if action["action"] == "create" and path in branch_files:
                raise CommitCreationError(
                    f"A file with this name already exists ({path})", status_code=400
                )
            branch_files[path] = action["content"]
        commit_id = f"fake-sha-{len(self.commits) + 1}"
        record = {"id": commit_id, "project": project, "branch": branch, "actions": actions}
        self.commits.append(record)
        return record


def _base_config(**overrides) -> PrepareConfig:
    defaults = dict(
        gitlab_base_url="https://gitlab.example.com",
        ACCESS_TOKEN="fake-token",
        datos_orquestador_project="grupo/datos_orquestador",
        datos_orquestador_branch="main",
        gir_json_path="Golden-Image-Refresh/gir.json",
        gir_data_dir="Golden-Image-Refresh",
        orchestrator_project_id="1200",
        aux_branch="golden-image-refresh-aux",
        aux_pointer_path=".gir/campaign-pointer.json",
        root_pipeline_id=528251,
        root_pipeline_url="https://gitlab.example.com/grupo/gir-orchestrator/-/pipelines/528251",
        chunk_size=2,
    )
    defaults.update(overrides)
    return PrepareConfig(**defaults)


FIXED_NOW = datetime(2026, 9, 23, 17, 5, 30, tzinfo=timezone.utc)


class TestRunHappyPath:
    def setup_method(self):
        self.client = FakeGitLabClient()
        self.config = _base_config()
        self.client.seed_file(
            "grupo/datos_orquestador", "main", "Golden-Image-Refresh/gir.json",
            json.dumps([101, 205, 384]),
        )
        self.client.seed_project(101, "app1", "grupo/app1", "https://x/app1")
        self.client.seed_project(205, "app2", "grupo/app2", "https://x/app2")
        self.client.seed_project(384, "app3", "grupo/app3", "https://x/app3")

    def test_generates_expected_gir_id(self):
        summary = run(self.config, self.client, now=FIXED_NOW)
        assert summary["gir_id"] == "GIR-20260923-170530-P528251"

    def test_groups_respect_chunk_size(self):
        summary = run(self.config, self.client, now=FIXED_NOW)
        assert summary["total_projects"] == 3
        assert summary["total_groups"] == 2  # chunk_size=2 -> [2, 1]

    def test_persists_two_files_in_datos_orquestador(self):
        run(self.config, self.client, now=FIXED_NOW)
        folder = "Golden-Image-Refresh/GIR-20260923-170530-P528251"
        branch_files = self.client.files["grupo/datos_orquestador"]["main"]
        assert f"{folder}/gir.json" in branch_files
        assert f"{folder}/ejecuciones-pendientes.json" in branch_files

        saved_ids = json.loads(branch_files[f"{folder}/gir.json"])
        assert saved_ids == [101, 205, 384]

        execution_doc = json.loads(branch_files[f"{folder}/ejecuciones-pendientes.json"])
        assert execution_doc["gir_id"] == "GIR-20260923-170530-P528251"
        assert execution_doc["total_groups"] == 2

    def test_writes_pointer_file_on_aux_branch(self):
        run(self.config, self.client, now=FIXED_NOW)
        aux_files = self.client.files["1200"]["golden-image-refresh-aux"]
        assert ".gir/campaign-pointer.json" in aux_files
        pointer = json.loads(aux_files[".gir/campaign-pointer.json"])
        assert pointer["gir_id"] == "GIR-20260923-170530-P528251"
        assert pointer["total_projects"] == 3

    def test_pointer_update_when_already_exists(self):
        # Primera campaña
        run(self.config, self.client, now=FIXED_NOW)
        # Segunda campaña (otro pipeline_id) -> el pointer debe actualizarse,
        # no fallar por "ya existe"
        config2 = _base_config(root_pipeline_id=528999)
        later = datetime(2026, 9, 23, 18, 0, 0, tzinfo=timezone.utc)
        summary2 = run(config2, self.client, now=later)
        assert summary2["gir_id"] == "GIR-20260923-180000-P528999"

        aux_files = self.client.files["1200"]["golden-image-refresh-aux"]
        pointer = json.loads(aux_files[".gir/campaign-pointer.json"])
        assert pointer["gir_id"] == "GIR-20260923-180000-P528999"


class TestRunValidationFailures:
    def test_missing_gir_json_fails_clearly(self):
        client = FakeGitLabClient()  # sin seed_file
        config = _base_config()
        with pytest.raises(PrepareFailed, match="No se encontró"):
            run(config, client, now=FIXED_NOW)

    def test_invalid_json_fails_clearly(self):
        client = FakeGitLabClient()
        client.seed_file(
            "grupo/datos_orquestador", "main", "Golden-Image-Refresh/gir.json", "{not valid json"
        )
        config = _base_config()
        with pytest.raises(PrepareFailed, match="JSON válido"):
            run(config, client, now=FIXED_NOW)

    def test_empty_array_fails_clearly(self):
        client = FakeGitLabClient()
        client.seed_file(
            "grupo/datos_orquestador", "main", "Golden-Image-Refresh/gir.json", "[]"
        )
        config = _base_config()
        with pytest.raises(PrepareFailed, match="error"):
            run(config, client, now=FIXED_NOW)

    def test_nonexistent_project_id_fails_clearly(self):
        client = FakeGitLabClient()
        client.seed_file(
            "grupo/datos_orquestador", "main", "Golden-Image-Refresh/gir.json",
            json.dumps([101, 999]),
        )
        client.seed_project(101, "app1", "grupo/app1", "https://x/app1")
        # 999 NO se registra -> simula project_id inexistente
        config = _base_config()
        with pytest.raises(PrepareFailed, match="no pudieron validarse"):
            run(config, client, now=FIXED_NOW)

    def test_does_not_write_anything_when_validation_fails(self):
        client = FakeGitLabClient()
        client.seed_file(
            "grupo/datos_orquestador", "main", "Golden-Image-Refresh/gir.json", "[]"
        )
        config = _base_config()
        with pytest.raises(PrepareFailed):
            run(config, client, now=FIXED_NOW)
        # No debió haberse creado ningún commit
        assert client.commits == []

    def test_duplicate_gir_id_collision_fails_clearly(self):
        client = FakeGitLabClient()
        client.seed_file(
            "grupo/datos_orquestador", "main", "Golden-Image-Refresh/gir.json",
            json.dumps([101]),
        )
        client.seed_project(101, "app1", "grupo/app1", "https://x/app1")
        config = _base_config()

        # Pre-sembramos el archivo que "ya existiría" por una colisión de GIR_ID
        folder = "Golden-Image-Refresh/GIR-20260923-170530-P528251"
        client.seed_file("grupo/datos_orquestador", "main", f"{folder}/gir.json", "[999]")

        with pytest.raises(PrepareFailed, match="ya existe esa carpeta"):
            run(config, client, now=FIXED_NOW)

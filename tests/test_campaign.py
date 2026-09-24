"""
Pruebas unitarias de la etapa PREPARE.

No requieren red: GitLabClient se sustituye por un stub en memoria.
Ejecutar con:
    cd gir-orchestrator
    python -m pytest tests/ -v
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.campaign import (
    CampaignValidationError,
    build_execution_document,
    build_groups,
    enrich_projects,
    generate_gir_id,
    validate_project_ids,
)
from scripts.lib.gitlab_client import GitLabAPIError, ProjectInfo, ProjectNotFoundError


# --------------------------------------------------------------------- #
# Stub de GitLabClient para pruebas (sin red)
# --------------------------------------------------------------------- #
class FakeGitLabClient:
    def __init__(self, projects_by_id: dict):
        self._projects_by_id = projects_by_id

    def get_project(self, project_id: int) -> ProjectInfo:
        if project_id not in self._projects_by_id:
            raise ProjectNotFoundError(f"{project_id} no existe", status_code=404)
        data = self._projects_by_id[project_id]
        if data.get("_raise_api_error"):
            raise GitLabAPIError("boom", status_code=500)
        return ProjectInfo(
            project_id=project_id,
            name=data["name"],
            path_with_namespace=data["path_with_namespace"],
            web_url=data["web_url"],
            default_branch=data.get("default_branch", "main"),
        )


# --------------------------------------------------------------------- #
# validate_project_ids
# --------------------------------------------------------------------- #
class TestValidateProjectIds:
    def test_valid_list(self):
        assert validate_project_ids([101, 205, 384]) == [101, 205, 384]

    def test_not_a_list(self):
        with pytest.raises(CampaignValidationError) as exc:
            validate_project_ids({"101": True})
        assert "arreglo JSON" in exc.value.errors[0]

    def test_empty_list(self):
        with pytest.raises(CampaignValidationError) as exc:
            validate_project_ids([])
        assert "vacío" in exc.value.errors[0]

    def test_non_integer_elements(self):
        with pytest.raises(CampaignValidationError) as exc:
            validate_project_ids([101, "205", 384.5, None])
        # Debe reportar los 3 elementos inválidos, no solo el primero
        assert len(exc.value.errors) == 3

    def test_booleans_rejected(self):
        # bool es subclase de int en Python; debe rechazarse explícitamente
        with pytest.raises(CampaignValidationError) as exc:
            validate_project_ids([101, True])
        assert "posición 1" in exc.value.errors[0]

    def test_negative_or_zero_rejected(self):
        with pytest.raises(CampaignValidationError) as exc:
            validate_project_ids([101, 0, -5])
        assert len(exc.value.errors) == 2

    def test_duplicates_reported(self):
        with pytest.raises(CampaignValidationError) as exc:
            validate_project_ids([101, 205, 101])
        assert any("duplicad" in e for e in exc.value.errors)

    def test_all_errors_reported_together(self):
        # Mezcla de varios tipos de error en una sola pasada
        with pytest.raises(CampaignValidationError) as exc:
            validate_project_ids([101, 101, "x", -1])
        # 1 duplicado + 1 no-entero + 1 negativo = 3 errores
        assert len(exc.value.errors) == 3


# --------------------------------------------------------------------- #
# enrich_projects
# --------------------------------------------------------------------- #
class TestEnrichProjects:
    def test_all_valid(self):
        client = FakeGitLabClient(
            {
                101: {"name": "app1", "path_with_namespace": "grupo/app1", "web_url": "https://x/app1"},
                205: {"name": "app2", "path_with_namespace": "grupo/app2", "web_url": "https://x/app2"},
            }
        )
        result = enrich_projects(client, [101, 205])
        assert result.ok
        assert len(result.projects) == 2
        assert result.projects[0].name == "app1"

    def test_missing_project_accumulates_error_not_raises(self):
        client = FakeGitLabClient(
            {101: {"name": "app1", "path_with_namespace": "grupo/app1", "web_url": "https://x/app1"}}
        )
        result = enrich_projects(client, [101, 999])
        assert not result.ok
        assert len(result.projects) == 1
        assert "999" in result.errors[0]

    def test_missing_default_branch_is_error(self):
        client = FakeGitLabClient(
            {
                101: {
                    "name": "empty-repo",
                    "path_with_namespace": "grupo/empty-repo",
                    "web_url": "https://x/empty-repo",
                    "default_branch": None,
                }
            }
        )
        result = enrich_projects(client, [101])
        assert not result.ok
        assert "default_branch" in result.errors[0]

    def test_api_error_accumulates(self):
        client = FakeGitLabClient({101: {"name": "a", "path_with_namespace": "g/a", "web_url": "u", "_raise_api_error": True}})
        result = enrich_projects(client, [101])
        assert not result.ok
        assert "error de API" in result.errors[0]


# --------------------------------------------------------------------- #
# generate_gir_id
# --------------------------------------------------------------------- #
class TestGenerateGirId:
    def test_format(self):
        fixed_now = datetime(2026, 9, 23, 17, 5, 30, tzinfo=timezone.utc)
        gir_id = generate_gir_id(root_pipeline_id=528251, now=fixed_now)
        assert gir_id == "GIR-20260923-170530-P528251"

    def test_different_pipelines_produce_different_ids(self):
        fixed_now = datetime(2026, 9, 23, 17, 5, 30, tzinfo=timezone.utc)
        a = generate_gir_id(root_pipeline_id=1, now=fixed_now)
        b = generate_gir_id(root_pipeline_id=2, now=fixed_now)
        assert a != b


# --------------------------------------------------------------------- #
# build_groups
# --------------------------------------------------------------------- #
def _fake_projects(n: int):
    return [
        ProjectInfo(
            project_id=100 + i,
            name=f"app{i}",
            path_with_namespace=f"grupo/app{i}",
            web_url=f"https://x/app{i}",
            default_branch="main",
        )
        for i in range(n)
    ]


class TestBuildGroups:
    def test_exact_multiple(self):
        groups = build_groups(_fake_projects(40), chunk_size=20)
        assert len(groups) == 2
        assert len(groups[0]["projects"]) == 20
        assert len(groups[1]["projects"]) == 20

    def test_remainder_chunk(self):
        groups = build_groups(_fake_projects(47), chunk_size=20)
        assert len(groups) == 3
        assert [len(g["projects"]) for g in groups] == [20, 20, 7]

    def test_group_ids_are_sequential_and_padded(self):
        groups = build_groups(_fake_projects(45), chunk_size=20)
        assert [g["group_id"] for g in groups] == ["G01", "G02", "G03"]

    def test_project_entry_initial_state(self):
        groups = build_groups(_fake_projects(1), chunk_size=20)
        entry = groups[0]["projects"][0]
        assert entry["status"] == "pending"
        assert entry["project_id"] == 100
        assert entry["gir_pipeline"]["pipeline_id"] is None
        assert entry["merge_request"]["iid"] is None
        assert entry["retry_count"] == 0

    def test_chunk_size_smaller_than_one_raises(self):
        with pytest.raises(ValueError):
            build_groups(_fake_projects(5), chunk_size=0)

    def test_fewer_projects_than_chunk_size(self):
        groups = build_groups(_fake_projects(3), chunk_size=20)
        assert len(groups) == 1
        assert len(groups[0]["projects"]) == 3


# --------------------------------------------------------------------- #
# build_execution_document
# --------------------------------------------------------------------- #
class TestBuildExecutionDocument:
    def test_document_shape(self):
        groups = build_groups(_fake_projects(25), chunk_size=20)
        doc = build_execution_document(
            gir_id="GIR-20260923-170530-P528251",
            root_pipeline_id=528251,
            root_pipeline_url="https://gitlab.example/pipelines/528251",
            chunk_size=20,
            groups=groups,
            created_at=datetime(2026, 9, 23, 17, 5, 30, tzinfo=timezone.utc),
        )
        assert doc["gir_id"] == "GIR-20260923-170530-P528251"
        assert doc["status"] == "prepared"
        assert doc["total_projects"] == 25
        assert doc["total_groups"] == 2
        assert doc["root_pipeline"]["pipeline_id"] == 528251
        assert doc["campaign_merge_request"]["iid"] is None
        assert doc["created_at"] == "2026-09-23T17:05:30+00:00"

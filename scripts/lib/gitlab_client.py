"""
Cliente delgado sobre la API REST de GitLab (v4).

Solo implementa lo que la etapa PREPARE necesita:
  - Obtener metadata de un proyecto por su project_id.

Se irá extendiendo en etapas posteriores (crear ramas, crear MRs,
comentarios, disparar pipelines, etc.) sin tocar la lógica de negocio
que ya vive en campaign.py.
"""

from __future__ import annotations

import time
import urllib.parse
from dataclasses import dataclass
from typing import List, Optional, Union

import requests


class GitLabAPIError(Exception):
    """Error genérico al hablar con la API de GitLab."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class ProjectNotFoundError(GitLabAPIError):
    """El project_id no existe o el token no tiene acceso a él (404)."""


class FileNotFoundInRepoError(GitLabAPIError):
    """El archivo solicitado no existe en esa rama del repositorio (404)."""


class BranchNotFoundError(GitLabAPIError):
    """La rama solicitada no existe en el repositorio (404)."""


class CommitCreationError(GitLabAPIError):
    """No se pudo crear el commit (por ejemplo: el archivo ya existe)."""


ProjectRef = Union[int, str]  # int (project_id) o "namespace%2Fpath" (string)


def _encode_project_ref(project: ProjectRef) -> str:
    if isinstance(project, int):
        return str(project)
    # Si viene como "grupo/subgrupo/proyecto", lo codificamos para la URL
    return urllib.parse.quote(str(project), safe="")


@dataclass
class ProjectInfo:
    project_id: int
    name: str
    path_with_namespace: str
    web_url: str
    default_branch: Optional[str]

    def to_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "name": self.name,
            "path_with_namespace": self.path_with_namespace,
            "web_url": self.web_url,
            "default_branch": self.default_branch,
        }


class GitLabClient:
    """
    Uso:
        client = GitLabClient(base_url="https://gitlab.example.com", token="xxxx")
        info = client.get_project(101)
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: int = 15,
        max_retries: int = 3,
        retry_backoff_seconds: float = 1.5,
        session: Optional[requests.Session] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_url = f"{self.base_url}/api/v4"
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.session = session or requests.Session()
        self.session.headers.update({"PRIVATE-TOKEN": token})

    # ------------------------------------------------------------------ #
    # Métodos internos
    # ------------------------------------------------------------------ #
    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        url = f"{self.api_url}{path}"
        last_exc: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self.session.request(
                    method, url, timeout=self.timeout, **kwargs
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    raise GitLabAPIError(
                        f"Fallo de red al llamar {method} {url}: {exc}"
                    ) from exc
                time.sleep(self.retry_backoff_seconds * attempt)
                continue

            # Reintentar solo en errores transitorios del servidor / rate limit
            if response.status_code in (429, 502, 503, 504):
                if attempt == self.max_retries:
                    raise GitLabAPIError(
                        f"GitLab respondió {response.status_code} tras "
                        f"{self.max_retries} intentos en {method} {url}",
                        status_code=response.status_code,
                    )
                time.sleep(self.retry_backoff_seconds * attempt)
                continue

            return response

        # No debería llegar aquí, pero por completitud:
        raise GitLabAPIError(f"No se pudo completar la solicitud: {last_exc}")

    # ------------------------------------------------------------------ #
    # API pública
    # ------------------------------------------------------------------ #
    def get_project(self, project: ProjectRef) -> ProjectInfo:
        """
        Obtiene metadata de un proyecto. `project` puede ser el project_id
        numérico o la ruta completa "grupo/subgrupo/proyecto".

        Lanza ProjectNotFoundError si el proyecto no existe o el token
        no tiene acceso (GitLab regresa 404 en ambos casos, por diseño,
        para no filtrar existencia de proyectos privados).
        """
        ref = _encode_project_ref(project)
        response = self._request("GET", f"/projects/{ref}")

        if response.status_code == 404:
            raise ProjectNotFoundError(
                f"Proyecto {project} no existe o no hay acceso (404)",
                status_code=404,
            )

        if response.status_code != 200:
            raise GitLabAPIError(
                f"Error inesperado consultando proyecto {project}: "
                f"HTTP {response.status_code} - {response.text[:300]}",
                status_code=response.status_code,
            )

        data = response.json()
        return ProjectInfo(
            project_id=data["id"],
            name=data.get("name", ""),
            path_with_namespace=data.get("path_with_namespace", ""),
            web_url=data.get("web_url", ""),
            default_branch=data.get("default_branch"),
        )

    def get_file(self, project: ProjectRef, file_path: str, ref: str) -> str:
        """
        Obtiene el contenido RAW (texto plano) de un archivo en una rama
        específica. Usado para leer gir.json desde datos_orquestador.

        Lanza FileNotFoundInRepoError si el archivo o la rama no existen.
        """
        project_ref = _encode_project_ref(project)
        encoded_path = urllib.parse.quote(file_path, safe="")
        response = self._request(
            "GET",
            f"/projects/{project_ref}/repository/files/{encoded_path}/raw",
            params={"ref": ref},
        )

        if response.status_code == 404:
            raise FileNotFoundInRepoError(
                f"No se encontró '{file_path}' en rama '{ref}' del proyecto {project} (404)",
                status_code=404,
            )

        if response.status_code != 200:
            raise GitLabAPIError(
                f"Error leyendo '{file_path}' en '{project}'@{ref}: "
                f"HTTP {response.status_code} - {response.text[:300]}",
                status_code=response.status_code,
            )

        return response.text

    def get_branch(self, project: ProjectRef, branch: str) -> dict:
        """
        Verifica que una rama exista y regresa su metadata (incluye el
        commit HEAD actual). Lanza BranchNotFoundError si no existe.
        """
        project_ref = _encode_project_ref(project)
        encoded_branch = urllib.parse.quote(branch, safe="")
        response = self._request(
            "GET", f"/projects/{project_ref}/repository/branches/{encoded_branch}"
        )

        if response.status_code == 404:
            raise BranchNotFoundError(
                f"La rama '{branch}' no existe en el proyecto {project} (404)",
                status_code=404,
            )

        if response.status_code != 200:
            raise GitLabAPIError(
                f"Error consultando rama '{branch}' en '{project}': "
                f"HTTP {response.status_code} - {response.text[:300]}",
                status_code=response.status_code,
            )

        return response.json()

    def create_commit(
        self,
        project: ProjectRef,
        branch: str,
        commit_message: str,
        actions: List[dict],
    ) -> dict:
        """
        Crea un commit con una o varias acciones de archivo (create,
        update, delete, move) usando la Commits API de GitLab. Esto evita
        tener que hacer `git clone` dentro del job: todo se hace vía API.

        `actions` sigue el formato exacto de la API, por ejemplo:
            [{"action": "create", "file_path": "a.json", "content": "..."}]

        Lanza CommitCreationError si GitLab rechaza el commit (por
        ejemplo: 'A file with this name already exists' al usar
        action=create sobre un archivo ya existente).
        """
        project_ref = _encode_project_ref(project)
        payload = {
            "branch": branch,
            "commit_message": commit_message,
            "actions": actions,
        }
        response = self._request(
            "POST", f"/projects/{project_ref}/repository/commits", json=payload
        )

        if response.status_code == 201:
            return response.json()

        if response.status_code == 400:
            raise CommitCreationError(
                f"GitLab rechazó el commit en '{project}'@{branch}: {response.text[:500]}",
                status_code=400,
            )

        raise GitLabAPIError(
            f"Error creando commit en '{project}'@{branch}: "
            f"HTTP {response.status_code} - {response.text[:300]}",
            status_code=response.status_code,
        )

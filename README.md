# GIR Orchestrator — Etapa 1: PREPARE

Implementación de la primera etapa del pipeline masivo de **Golden Image
Refresh (GIR)**. Por ahora **solo** cubre:

```
gir.json (datos_orquestador)
        │
        ▼
  validar + enriquecer (API GitLab)
        │
        ▼
  generar GIR_ID + agrupar en chunks
        │
        ▼
  persistir campaña en datos_orquestador
        │
        ▼
  disparar pipeline GIR auxiliar (commit en golden-image-refresh-aux)
```

No incluye todavía: creación del MR (eso lo hace el pipeline auxiliar
al recibir el pointer), job manual de aprobación, disparo de los
pipelines GIR por proyecto, ni reintentos. Esas son las siguientes
iteraciones.

## Estructura

```
.
├── .gitlab-ci.yml                 # stage "prepare": unit tests + job manual
├── requirements.txt
├── scripts/
│   ├── prepare_campaign.py        # entrypoint (main) del job de CI
│   └── lib/
│       ├── gitlab_client.py       # wrapper delgado sobre la API REST v4
│       ├── campaign.py            # lógica de negocio (validar/agrupar/generar ID)
│       └── config.py              # lectura y validación de variables de entorno
└── tests/
    ├── test_campaign.py           # pruebas de la lógica de negocio
    └── test_prepare_campaign.py   # pruebas de integración con cliente falso
```

## Cómo correr las pruebas localmente

```bash
pip install -r requirements.txt
python -m pytest tests/ -v
```

32 pruebas, 0 dependencias de red (se usa un `FakeGitLabClient` en memoria).

## Variables de entorno que necesita el job real (`prepare:campaign`)

| Variable | Obligatoria | Default | Descripción |
|---|---|---|---|
| `GITLAB_TOKEN` | Sí | — | Token con scope `api`. Debe tener acceso de escritura a `datos_orquestador` y a este repo. **Configúrala como variable protegida y enmascarada** en Settings > CI/CD > Variables (a nivel grupo, para reutilizarla en ambos repos). |
| `DATOS_ORQUESTADOR_PROJECT` | Sí | — | Path del proyecto, ej. `grupo/datos_orquestador`. Puede ser el `project_id` numérico también. |
| `DATOS_ORQUESTADOR_BRANCH` | No | `main` | Rama donde vive `gir.json` y donde se persisten las campañas. |
| `GIR_JSON_PATH` | No | `Golden-Image-Refresh/gir.json` | Ruta del archivo que editan los developers. |
| `GIR_DATA_DIR` | No | `Golden-Image-Refresh` | Carpeta raíz donde se crean las subcarpetas `GIR-<id>/`. |
| `AUX_BRANCH` | No | `golden-image-refresh-aux` | Rama de este repo que se usa como disparador del pipeline auxiliar. **Debe existir de antemano.** |
| `AUX_POINTER_PATH` | No | `.gir/campaign-pointer.json` | Archivo que el pipeline auxiliar leerá para saber qué campaña procesar. |
| `CHUNK_SIZE` | No | `20` | Tamaño de cada grupo. |

Variables predefinidas de GitLab usadas automáticamente: `CI_SERVER_URL`,
`CI_PROJECT_ID`, `CI_PIPELINE_ID`, `CI_PIPELINE_URL`.

## Requisitos previos en GitLab (antes de correr el job real)

1. Crear la rama `golden-image-refresh-aux` en este repositorio (aunque
   sea vacía / igual a `main`). El job falla con un error claro si no
   existe.
2. Confirmar que `GITLAB_TOKEN` tenga acceso de escritura (mínimo
   Developer) tanto a este repo como a `datos_orquestador`.
3. Confirmar que `Golden-Image-Refresh/gir.json` ya exista en
   `datos_orquestador` (aunque sea con un solo `project_id` de prueba).
4. Ajustar `DATOS_ORQUESTADOR_PROJECT` en `.gitlab-ci.yml` con el path
   real del repositorio (está marcado con `# <-- AJUSTAR`).

## Qué hace exactamente `prepare_campaign.py`

1. **Lee** `gir.json` desde `datos_orquestador` (vía API, `GET
   /projects/:id/repository/files/:path/raw`).
2. **Valida sin red**: debe ser un arreglo no vacío de enteros
   positivos, sin duplicados. Si hay errores, se reportan **todos**
   juntos (no solo el primero) y el job falla.
3. **Enriquece cada `project_id`** contra `GET /projects/:id` para
   obtener nombre, path, URL y `default_branch` reales. Si algún
   proyecto no existe, no hay acceso, o no tiene `default_branch`
   (repo vacío), se reporta y el job falla — **no se crea nada a
   medias**.
4. **Genera `GIR_ID`**: `GIR-YYYYMMDD-HHMMSS-P<CI_PIPELINE_ID>`.
5. **Agrupa** los proyectos en chunks de `CHUNK_SIZE`, inicializando
   por cada proyecto los campos `status`, `gir_branch`,
   `gir_pipeline`, `merge_request`, `main_pipeline`, `retry_count`,
   `error` — todos en su estado inicial (`pending` / `null`), listos
   para que las siguientes etapas los actualicen.
6. **Persiste en un solo commit** (todo o nada) dos archivos en
   `datos_orquestador`:
   - `Golden-Image-Refresh/<GIR_ID>/gir.json` (copia congelada de los
     IDs usados — ya no se debe editar después de esto).
   - `Golden-Image-Refresh/<GIR_ID>/ejecuciones-pendientes.json` (los
     grupos con toda su metadata operativa).
7. **Dispara el pipeline auxiliar**: crea o actualiza
   `.gir/campaign-pointer.json` en la rama `golden-image-refresh-aux`
   de este mismo repo. Ese push es lo que GitLab detecta para
   arrancar automáticamente el pipeline de esa rama.

## Ejemplo de `ejecuciones-pendientes.json` generado

```json
{
  "schema_version": 1,
  "gir_id": "GIR-20260923-170530-P528251",
  "status": "prepared",
  "created_at": "2026-09-23T17:05:30+00:00",
  "chunk_size": 20,
  "total_projects": 3,
  "total_groups": 1,
  "root_pipeline": {
    "pipeline_id": 528251,
    "pipeline_url": "https://gitlab.example.com/grupo/gir-orchestrator/-/pipelines/528251"
  },
  "campaign_merge_request": {
    "project_id": null,
    "iid": null,
    "reference": null,
    "url": null,
    "source_branch": "golden-image-refresh-aux",
    "target_branch": "golden-image-refresh",
    "head_sha": null,
    "merge_commit_sha": null,
    "state": null
  },
  "groups": [
    {
      "group_id": "G01",
      "status": "pending",
      "projects": [
        {
          "project_id": 101,
          "project_name": "app1",
          "project_path": "grupo/app1",
          "project_url": "https://gitlab.example.com/grupo/app1",
          "default_branch": "main",
          "status": "pending",
          "gir_branch": {"name": "golden-image-refresh", "existed_before": null, "created_by_campaign": null},
          "gir_pipeline": {"pipeline_id": null, "pipeline_url": null, "status": null, "attempt": 0},
          "merge_request": {"iid": null, "reference": null, "url": null, "state": null, "merge_commit_sha": null},
          "main_pipeline": {"pipeline_id": null, "pipeline_url": null, "status": null},
          "retry_count": 0,
          "error": null,
          "updated_at": null
        }
      ]
    }
  ]
}
```

## Ejemplo de `campaign-pointer.json` (lo que dispara el pipeline auxiliar)

```json
{
  "gir_id": "GIR-20260923-170530-P528251",
  "created_at": "2026-09-23T17:05:31+00:00",
  "datos_orquestador_project": "grupo/datos_orquestador",
  "datos_orquestador_branch": "main",
  "data_path": "Golden-Image-Refresh/GIR-20260923-170530-P528251",
  "datos_orquestador_commit_sha": "a1b2c3d4...",
  "root_pipeline": {
    "pipeline_id": 528251,
    "pipeline_url": "https://gitlab.example.com/grupo/gir-orchestrator/-/pipelines/528251"
  },
  "total_projects": 3,
  "total_groups": 1,
  "chunk_size": 20
}
```

## Manejo de errores implementado

- `gir.json` no existe / no es JSON / no es arreglo / vacío / IDs
  inválidos o duplicados → el job falla **antes** de tocar la API de
  proyectos, con el listado completo de errores.
- `project_id` inexistente, sin acceso, o sin `default_branch` → se
  acumulan **todos** los proyectos con problema y se reporta junto,
  para que el developer corrija `gir.json` de una sola vez.
- Colisión de `GIR_ID` (la carpeta ya existiría en
  `datos_orquestador`) → falla explícitamente, nunca sobrescribe una
  campaña existente.
- Si la campaña se persistió correctamente en `datos_orquestador` pero
  falla el commit del pointer (por ejemplo, la rama
  `golden-image-refresh-aux` no existe) → el mensaje de error indica
  que la campaña ya quedó guardada y da instrucciones para re-disparar
  manualmente, evitando duplicar la carpeta de la campaña.

## Siguiente iteración (no incluida aún)

Pipeline **GIR auxiliar**, con el `if` que distingue:

- **Modo `PREPARE_MR`** (disparado por el commit del pointer): lee
  `campaign-pointer.json`, busca si ya existe un MR abierto para ese
  `GIR_ID`; si no existe lo crea (`golden-image-refresh-aux` →
  `golden-image-refresh`) y publica el comentario con los grupos.
- **Modo `EXECUTE_CAMPAIGN`** (disparado por el merge de ese MR): lee
  `ejecuciones-pendientes.json`, reconcilia el estado real de cada
  proyecto (rama / pipeline / MR existentes) y dispara únicamente lo
  que falte, grupo por grupo.

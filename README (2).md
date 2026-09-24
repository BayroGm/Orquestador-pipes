# GIR Orchestrator — Etapa 1: PREPARE

Reestructurado para seguir el mismo patron que ya usan en sus pipelines
(`generate_run_child.py`): un solo script plano, sin librerias externas
(`urllib.request` en vez de `requests`), sin unit tests en el pipeline,
mismos nombres de variables (`ACCESS_TOKEN`, `GIT_SSL_NO_VERIFY`), misma
imagen (`quay.ocp.banorte.com/base/helm:git`) y mismos tags (`qro`).

## Que hace

```
Golden-Image-Refresh/gir.json (datos_orquestador)
        |
        v
  validar + enriquecer (API GitLab via urllib)
        |
        v
  generar GIR_ID + agrupar en chunks
        |
        v
  persistir campania en datos_orquestador (1 commit)
        |
        v
  disparar pipeline GIR auxiliar
  (commit en golden-image-refresh-aux -> .gir/campaign-pointer.json)
```

## Estructura

```
.
├── .gitlab-ci.yml
└── scripts/
    └── preparar_campania_gir.py     # todo en un solo archivo, sin dependencias
```

## Variables de entorno

| Variable | Obligatoria | Default | Descripcion |
|---|---|---|---|
| `ACCESS_TOKEN` | Si | - | Token scope `api`, acceso de escritura en datos_orquestador y en este repo. Configurar como protegida+enmascarada (igual que en sus otros pipelines). |
| `DATOS_ORQUESTADOR_PROJECT_ID` | Si | - | **project_id numerico** de datos_orquestador (no el path). Ya viene en el `.gitlab-ci.yml` como placeholder `"7126"` — hay que ajustarlo al real. |
| `DATOS_ORQUESTADOR_BRANCH` | No | `main` | |
| `GIR_JSON_PATH` | No | `Golden-Image-Refresh/gir.json` | |
| `GIR_DATA_DIR` | No | `Golden-Image-Refresh` | |
| `AUX_BRANCH` | No | `golden-image-refresh-aux` | Debe existir de antemano en este repo. |
| `AUX_POINTER_PATH` | No | `.gir/campaign-pointer.json` | |
| `CHUNK_SIZE` | No | `20` | |
| `GIT_SSL_NO_VERIFY` | No | `true` (ya viene asi) | Igual que en sus otros pipelines. |

Variables predefinidas usadas (las inyecta GitLab automaticamente):
`CI_API_V4_URL`, `CI_PROJECT_ID`, `CI_PIPELINE_ID`, `CI_PIPELINE_URL`.

## Por que ya no falla por "No module named requests/pytest"

El script usa exclusivamente `json`, `os`, `ssl`, `sys`, `time`,
`urllib.parse`, `urllib.request`, `urllib.error`, `datetime` — todos son
parte de la libreria estandar de Python. La imagen
`quay.ocp.banorte.com/base/helm:git` ya trae Python 3, asi que no hace
falta ningun `pip install`.

## Como se prueba (sin GitLab real)

No se incluye pytest en el pipeline, pero localmente si quieres validar
cambios antes de subirlos, puedes simular las 3 funciones de red
(`get_project`, `get_file`, `create_commit`) con `unittest.mock.patch`
para no depender de conexion real. Ejemplo minimo:

```python
from unittest.mock import patch
import preparar_campania_gir as m

with patch.object(m, "get_project", side_effect=...), \
     patch.object(m, "get_file", side_effect=...), \
     patch.object(m, "create_commit", side_effect=...):
    m.main()
```

## Requisitos previos en GitLab

1. Crear la rama `golden-image-refresh-aux` en este repositorio (vacia
   o igual a `main`).
2. Confirmar que `ACCESS_TOKEN` tenga acceso de escritura (Developer+)
   a este repo y a datos_orquestador.
3. Confirmar que `Golden-Image-Refresh/gir.json` ya exista en
   datos_orquestador, con al menos un `project_id` real, por ejemplo:

   ```json
   [101]
   ```

4. Obtener el **project_id numerico** de datos_orquestador (aparece en
   la pagina principal del proyecto en GitLab, debajo del nombre:
   "Project ID: XXXX") y ponerlo en `DATOS_ORQUESTADOR_PROJECT_ID`.

## Manejo de errores implementado

- `gir.json` invalido (no arreglo, vacio, IDs no numericos o
  duplicados) -> falla con el listado completo de errores.
- `project_id` inexistente / sin acceso / sin `default_branch` -> se
  acumulan todos y se reportan juntos.
- Colision de `GIR_ID` (carpeta ya existente en datos_orquestador) ->
  falla explicitamente, nunca sobrescribe una campania.
- Si la campania se persiste pero falla el disparo del pointer (rama
  aux no existe, por ejemplo) -> mensaje indica que la campania ya
  quedo guardada.

## Siguiente iteracion (no incluida aun)

Pipeline **GIR auxiliar**, mismo estilo (un script plano con urllib),
con el `if` que distingue:

- **Modo PREPARE_MR**: lee `campaign-pointer.json`, crea o reutiliza
  el MR (`golden-image-refresh-aux` -> `golden-image-refresh`) y
  publica el comentario con los grupos.
- **Modo EXECUTE_CAMPAIGN**: disparado por el merge de ese MR, lee
  `ejecuciones-pendientes.json`, reconcilia el estado real de cada
  proyecto y dispara unicamente lo que falte, grupo por grupo.

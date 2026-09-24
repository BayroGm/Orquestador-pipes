# GIR Orchestrator

Pipeline unificado de **Golden Image Refresh (GIR)** masivo. Diseño
actual (reestructurado tras varias iteraciones):

- **Ya no hay un pipeline "auxiliar" separado ni creacion automatica
  del MR.** El MR de campania (`golden-image-refresh-aux` ->
  `golden-image-refresh`) lo crea un humano manualmente desde la UI de
  GitLab.
- `Golden-Image-Refresh/gir.json` vive **solo en este repositorio**
  (`orchestator`), en la rama `golden-image-refresh-aux`. Formato:

  ```json
  {
    "comentarios": "texto libre, informativo, no se usa en la logica",
    "apps": [102, 100, 205]
  }
  ```

- **Todo lo demas** (agrupacion en chunks, status por proyecto,
  pipeline_id, MR individual de cada app, reintentos) vive en el
  repositorio **`datos_orquestador`**, carpeta `Golden-Image-Refresh/`.

## Flujo completo

```
1. Un developer edita Golden-Image-Refresh/gir.json en la rama
   golden-image-refresh-aux (agrega/quita project_id en "apps").

2. Crea manualmente (UI de GitLab) el MR:
     golden-image-refresh-aux -> golden-image-refresh

3. Corre manualmente el pipeline en la rama golden-image-refresh.
   Job "preparar-grupos-gir" (automatico dentro del pipeline):
     - Si NO hay MR abierto -> avisa y termina (exit 0).
     - Si SI hay MR -> lee gir.json desde la rama aux, arma/actualiza
       los grupos (chunks de CHUNK_SIZE) en datos_orquestador, y
       publica un COMENTARIO en el MR con el detalle.

4. Alguien revisa el comentario del MR y corre manualmente el job
   "ejecutar-grupos-gir". Por cada proyecto pendiente:
     - Crea la rama "golden-image-refresh" si no existe (desde el
       default_branch real del proyecto).
     - Dispara un pipeline en esa rama (o reutiliza uno activo si ya
       hay uno corriendo, para no duplicar).
     - En corridas posteriores: revisa si el proyecto ya generó su MR
       individual (golden-image-refresh -> su rama principal), si
       sigue abierto, si se mergeó, o si se cerró sin merge.
     - Si algo falla, reintenta automaticamente hasta GIR_MAX_RETRIES.
     - Publica un comentario de resumen en el MR de campania.

5. Este mismo job (ejecutar-grupos-gir) se debe volver a correr
   manualmente las veces que haga falta para seguir el avance (patron
   de reconciliacion: cada corrida revisa el estado real y avanza un
   paso, sin quedarse bloqueado esperando).

6. Si se "rechaza" la campania (se quiere agregar/quitar apps):
   el developer edita gir.json de nuevo y se vuelve a correr el
   pipeline. El job "preparar-grupos-gir" CONCILIA: agrega solo los
   project_id nuevos (en un grupo nuevo), sin tocar el progreso de los
   proyectos que ya se habian procesado.
```

## Identidad de la campaña

```
GIR_ID = GIR-MR<iid_del_mr>
```

Es estable mientras el MR de campaña siga abierto, sin importar
cuántas veces se corra el pipeline. Esto evita crear carpetas
duplicadas en `datos_orquestador` en cada rerun.

## Estructura

```
.
├── .gitlab-ci.yml
└── scripts/
    ├── gir_preparar_grupos.py     # arma/actualiza grupos + comenta en MR
    └── gir_ejecutar_grupos.py     # dispara/reconcilia proyectos (job manual)
```

Ambos scripts son autocontenidos, solo usan la librería estándar de
Python (`urllib`, `json`, `ssl`) — no requieren `pip install`.

## Variables de entorno

| Variable | Obligatoria | Default | Descripción |
|---|---|---|---|
| `ACCESS_TOKEN` | Sí | — | Token scope `api`, con escritura en este repo y en `datos_orquestador`. |
| `DATOS_ORQUESTADOR_PROJECT_ID` | Sí | — | project_id numérico de `datos_orquestador`. **Ajustar el placeholder `7126`** por el real. |
| `AUX_BRANCH` | No | `golden-image-refresh-aux` | Rama origen del MR, donde se edita `gir.json`. |
| `TARGET_BRANCH` | No | `golden-image-refresh` | Rama destino del MR; también es donde corre el pipeline. |
| `GIR_JSON_PATH` | No | `Golden-Image-Refresh/gir.json` | |
| `GIR_BRANCH_NAME` | No | `golden-image-refresh` | Nombre de la rama que se crea/reutiliza en cada proyecto de aplicación. |
| `GIR_DATA_DIR` | No | `Golden-Image-Refresh` | Carpeta raíz en `datos_orquestador`. |
| `DATOS_ORQUESTADOR_BRANCH` | No | `main` | |
| `CHUNK_SIZE` | No | `20` | |
| `GIR_MAX_RETRIES` | No | `2` | Reintentos automáticos por proyecto antes de requerir intervención manual. |
| `GIT_SSL_NO_VERIFY` | No | `true` | |
| `GIR_ID_OVERRIDE` | No | — | Solo para `gir_ejecutar_grupos.py`: fuerza un GIR_ID específico si por alguna razón hubiera más de un MR de campaña abierto simultáneamente. |

## Estados por proyecto

```
pending          -> aún no se ha creado rama/pipeline GIR
gir_running      -> pipeline GIR corriendo, esperando que genere su MR individual
waiting_approval -> el MR individual (golden-image-refresh -> rama principal) está abierto
merged           -> el MR individual ya se mergeó (proceso completo para ese proyecto)
failed           -> el pipeline GIR falló, o el MR individual se cerró sin merge
```

`failed` se reintenta automáticamente (hasta `GIR_MAX_RETRIES`); al
agotar los reintentos, requiere revisión manual.

## Validación realizada

Ambos scripts fueron validados con smoke tests simulando la API de
GitLab (sin tocar red real, usando `unittest.mock`):

- `gir_preparar_grupos.py`: creación de campaña desde cero, y
  conciliación al agregar proyectos nuevos tras un "rechazo" (sin
  afectar el progreso de los proyectos ya existentes en la campaña).
- `gir_ejecutar_grupos.py`: ciclo de vida completo por proyecto
  (`pending -> gir_running -> waiting_approval -> merged`), no
  duplicación de pipelines activos, detección de MR cerrado sin
  merge, reintento automático, y detección del pipeline en la rama
  principal tras el merge (vía `merge_commit_sha`).

## Requisitos previos en GitLab

1. Confirmar que `ACCESS_TOKEN` tenga acceso de escritura (Developer+)
   a este repo y a `datos_orquestador`, y también a **todos los
   proyectos de aplicación** que se vayan a incluir en `apps` (para
   poder crear ramas, disparar pipelines y leer sus MRs).
2. Ajustar `DATOS_ORQUESTADOR_PROJECT_ID` con el project_id real.
3. Crear manualmente `Golden-Image-Refresh/gir.json` en la rama
   `golden-image-refresh-aux` de este repo, con al menos un
   `project_id` real en `apps`.
4. Crear manualmente el MR `golden-image-refresh-aux ->
   golden-image-refresh` desde la UI de GitLab.

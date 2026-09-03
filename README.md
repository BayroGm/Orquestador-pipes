# Orquestador de Pipelines GitLab CI/CD

Solución de orquestación masiva de despliegues sobre GitLab CI/CD mediante **Parent Pipelines** y **Dynamic Child Pipelines**. Permite ejecutar despliegues coordinados de cientos de aplicaciones agrupadas por ambiente, con trazabilidad, visibilidad y gobierno centralizado.

---

## Tabla de Contenidos

1. [Problema que resuelve](#problema-que-resuelve)
2. [Arquitectura General](#arquitectura-general)
3. [Flujo del Pipeline](#flujo-del-pipeline)
4. [Archivos del Repositorio](#archivos-del-repositorio)
5. [Variables Requeridas](#variables-requeridas)
6. [Archivo de Configuración orchestrator-input.json](#archivo-de-configuración-orchestrator-inputjson)
7. [Archivo de Configuración CONFIG_CICD](#archivo-de-configuración-config_cicd)
8. [Modos de Selección de Proyectos](#modos-de-selección-de-proyectos)
9. [Stages y Jobs del Pipeline Principal](#stages-y-jobs-del-pipeline-principal)
10. [Child Pipeline Dinámico](#child-pipeline-dinámico)
11. [Variables Inyectadas a Proyectos Destino](#variables-inyectadas-a-proyectos-destino)
12. [Comportamiento en Rama dev](#comportamiento-en-rama-dev)
13. [Scripts Auxiliares](#scripts-auxiliares)
14. [Validaciones Automáticas](#validaciones-automáticas)
15. [Diagrama de Flujo](#diagrama-de-flujo)

---

## Problema que resuelve

En entornos con cientos de aplicaciones distribuidas en múltiples grupos y subgrupos de GitLab:

- Cada proyecto tiene su propio pipeline independiente.
- No existe visibilidad unificada por ambiente.
- Es difícil saber qué aplicaciones forman parte de un environment.
- Los despliegues masivos generan cientos de pipelines sin coordinación.
- No existe agrupamiento visual por ambiente ni gobierno centralizado.
- Coordinar liberaciones simultáneas es complejo y propenso a errores.

Esta solución permite que un usuario seleccione un **ambiente completo** (Desarrollo, QA, Certificación, Producción, etc.) y ejecute todos los despliegues de forma coordinada desde un único pipeline orquestador.

---

## Arquitectura General

```
Pipeline Principal (orquestador-d)
│
├── Stage: build
│   ├── sync-config          → Sincroniza configuración
│   ├── build                → Construye datos de ejecución
│   └── generate-run-job     → Genera run-child.yml dinámicamente
│
└── Stage: run
    └── trigger-run-environment  → Lanza el Child Pipeline
                                    │
                                    ├── run-{rama}-environment  (automático)
                                    ├── rerun-pendings          (manual)
                                    ├── report-creates          (manual)
                                    └── reports-status          (manual)
```

El **Child Pipeline** generado dinámicamente contiene a su vez **Trigger Jobs** que lanzan los pipelines reales de cada repositorio de aplicación.

---

## Flujo del Pipeline

### 1. Stage `build` — Preparación

| Job | Descripción |
|-----|-------------|
| `sync-config` | Sincroniza la configuración centralizada desde el grupo GitLab. |
| `build` | Construye el archivo `datos_ejecucion.json` con el estado actual de los proyectos. |
| `generate-run-job` | Ejecuta `scripts/generate_run_child.py` y genera el archivo `run-child.yml` como artefacto. |

### 2. Stage `run` — Orquestación

| Job | Descripción |
|-----|-------------|
| `trigger-run-environment` | Consume el artefacto `run-child.yml` y lanza el Child Pipeline con `strategy: depend`. |

### 3. Child Pipeline (`run-child.yml`)

Generado dinámicamente por `generate_run_child.py`. Contiene:

| Job | Cuándo | Descripción |
|-----|--------|-------------|
| `run-{rama}-environment` | `on_success` | Ejecuta `ejecucion_ambientes_prev.py`: lanza pipelines en todos los proyectos del ambiente. |
| `rerun-pendings` | `manual` | Reintenta pipelines que quedaron pendientes. |
| `report-creates` | `manual` | Genera reporte de pipelines creados. |
| `reports-status` | `manual` | Genera reporte de estado actual de todos los pipelines. |

---

## Archivos del Repositorio

```
orquestador-d/
├── .gitlab-ci.yml                    # Pipeline principal
├── .gitlab-ci-2.yml                  # Pipeline alternativo (modo grupo, vía generate_orchestrator_from_group.py)
├── .gitlab-ci-3.yml                  # Pipeline alternativo adicional
├── orchestrator-input.json           # Configuración de entrada del orquestador
├── generate_child_pipeline.sh        # Genera child.yml por environment y cluster
├── generate_environment_pipeline.sh  # Genera pipeline para un environment específico
├── generate_orchestrator_from_group.py # Genera child pipeline leyendo CONFIG_CICD de cada proyecto
├── scripts/
│   ├── generate_run_child.py         # Genera run-child.yml (usado por .gitlab-ci.yml)
│   ├── ejecucion_ambientes_prev.py   # Lanza pipelines en proyectos del ambiente
│   ├── reejecutar_pipelines_pendientes.py # Reintenta pipelines pendientes
│   ├── reporte_ejecucion_ambientes_prev.py # Reporte de ejecuciones
│   ├── generar_reporte_status.py     # Reporte de estado de pipelines
│   ├── build_datos_ejecucion.py      # Construye datos de ejecución
│   └── find_leaf_projects.py         # Descubre proyectos hoja en el grupo
└── README.md
```

---

## Variables Requeridas

Deben configurarse como **variables de CI/CD en GitLab** (Settings → CI/CD → Variables):

| Variable | Tipo | Descripción |
|----------|------|-------------|
| `ACCESS_TOKEN` | Variable | Personal Access Token con permisos `api` y `read_repository`. |
| `CONFIG_CICD` | **File** | JSON con la configuración de ambientes, ramas, clusters y aplicaciones. |
| `GROUP_ID_SEARCH` | Variable | ID del grupo GitLab padre donde se buscan subgrupos `AP*`. Default: `480`. |
| `DATA_PROJECT_ID` | Variable | ID del proyecto donde se almacenan los datos de ejecución. Default: `7126`. |
| `DATA_PROJECT_BRANCH` | Variable | Rama del proyecto de datos. Default: `main`. |
| `CI_API_V4_URL` | Automática | URL base de la API GitLab (provista automáticamente por GitLab CI). |

### Variables opcionales

| Variable | Default | Descripción |
|----------|---------|-------------|
| `ORCH_DRY_RUN` | `true` | Si es `true`, simula la ejecución sin lanzar pipelines reales. |
| `ORCH_PROJECT_LIMIT` | `10` | Límite de proyectos a procesar. |
| `ORCH_PROJECT_OFFSET` | `0` | Offset para paginación de proyectos. |
| `ORCH_ENVIRONMENTS` | `` | Filtro de ambientes (CSV). |
| `ORCH_CLUSTERS` | `` | Filtro de clusters (CSV). |
| `ORCH_PROJECT_INCLUDE` | `` | Proyectos a incluir (CSV). |
| `ORCH_PROJECT_EXCLUDE` | `` | Proyectos a excluir (CSV). |
| `WAIT_PIPELINE` | `true` | Espera el resultado del pipeline destino. |
| `AUTO_PLAY_LAST_MANUAL_JOB` | `false` | Ejecuta automáticamente el último job manual del pipeline destino. |
| `POLL_SECONDS` | `10` | Segundos entre cada consulta de estado. |
| `POLL_RETRIES` | `90` | Número máximo de reintentos de polling. |
| `MANUAL_JOB_REGEX` | `` | Regex para seleccionar el job manual a ejecutar automáticamente. |

---

## Archivo de Configuración `orchestrator-input.json`

Ubicado en la raíz del repositorio. Define qué proyectos orquestar y con qué parámetros.

```json
{
  "idGroup": 480,
  "mode": "include",
  "dryRun": false,
  "projects": [
    "cre05-b316-consulta-saldos-movimientos-apolo-rest",
    "cre17-dispa-disposicion-lineas-credito-rest",
    "tar98-mw328-operaciones-tdc-rest",
    "pds30-bgix-operaciones-ide-rest"
  ],
  "exclude": [
    "legacy-app-old"
  ],
  "strategy": "depend",
  "extra_variables": {
    "DEPLOY_FT": "false",
    "NOTES": "Despliegue quincenal"
  }
}
```

| Campo | Tipo | Descripción |
|-------|------|-------------|
| `idGroup` | número | ID del grupo GitLab padre. **Obligatorio.** |
| `mode` | string | Modo de selección: `include`, `exclude` o `all`. |
| `dryRun` | boolean | Si `true`, no lanza pipelines reales. |
| `projects` | array | Lista de proyectos a incluir (usado con `mode: include`). |
| `exclude` | array | Lista de proyectos a excluir siempre. |
| `strategy` | string | Estrategia del trigger. Solo se acepta `depend`. |
| `extra_variables` | objeto | Variables adicionales inyectadas a cada pipeline destino. |

---

## Archivo de Configuración `CONFIG_CICD`

Variable de tipo **File** en GitLab CI. Contiene la definición de ambientes, ramas, clusters y aplicaciones.

```json
{
  "cd": [
    {
      "environment": "desarrollo",
      "branch": "dev",
      "clusters": [
        { "name": "cluster-qro" }
      ],
      "apps": [
        "app1",
        "app2"
      ]
    },
    {
      "environment": "qa",
      "branch": "qa",
      "clusters": [
        { "name": "cluster-qro" }
      ],
      "apps": [
        "app1",
        "app2",
        "app3"
      ]
    },
    {
      "environment": "produccion",
      "branch": "main",
      "clusters": [
        { "name": "cluster-cdmx" }
      ],
      "apps": [
        "app1"
      ]
    }
  ]
}
```

| Campo | Descripción |
|-------|-------------|
| `environment` | Nombre del ambiente (desarrollo, qa, produccion, etc.). |
| `branch` | Rama del repositorio de cada aplicación que se desplegará en este ambiente. |
| `clusters` | Lista de clusters destino. Cada cluster genera un stage independiente en el child pipeline. |
| `apps` | Lista de proyectos (por `path`) que pertenecen a este ambiente. Si está vacío, se toman todos los proyectos del grupo. |

---

## Modos de Selección de Proyectos

El campo `mode` en `orchestrator-input.json` controla qué proyectos se incluyen:

| Modo | Comportamiento |
|------|----------------|
| `include` | Solo se procesan los proyectos listados en `projects`. |
| `exclude` | Se procesan todos los proyectos **excepto** los listados en `exclude`. |
| `all` | Se procesan todos los proyectos encontrados en los subgrupos `AP*`. |

Además, si el ambiente tiene `apps` definidas en `CONFIG_CICD`, solo se procesan los proyectos que aparezcan en esa lista **y** cumplan el filtro de `mode`.

---

## Stages y Jobs del Pipeline Principal

### `.gitlab-ci.yml` (pipeline principal)

```
stages:
  - build
  - run
```

**Reglas generales:** Los jobs no se ejecutan en eventos de Merge Request (`CI_PIPELINE_SOURCE == "merge_request_event"`).

| Job | Stage | Condición | Descripción |
|-----|-------|-----------|-------------|
| `sync-config` | build | Siempre | Sincroniza configuración. |
| `build` | build | Siempre (necesita `sync-config`) | Construye datos de ejecución. |
| `generate-run-job` | build | Solo en ramas distintas a `main` (necesita `build`) | Genera `run-child.yml`. |
| `trigger-run-environment` | run | `dev`: automático / otras ramas: manual | Lanza el child pipeline. |

---

## Child Pipeline Dinámico

El script `scripts/generate_run_child.py` genera `run-child.yml` con la siguiente lógica:

### Modo completo (ramas distintas a `dev`, o `dev` sin MR activo)

```
stages:
  - run
  - reports

run-{rama}-environment   → on_success
rerun-pendings           → manual (necesita run-{rama}-environment)
report-creates           → manual (necesita run-{rama}-environment)
reports-status           → manual (necesita run-{rama}-environment)
```

### Modo reducido (rama `dev` con MR activo)

Cuando existe un Merge Request abierto con `dev` como rama origen, el child pipeline se reduce para evitar despliegues no deseados:

```
stages:
  - reports
  - run

reports-status   → on_success (automático)
rerun-pendings   → manual (necesita reports-status)
```

---

## Variables Inyectadas a Proyectos Destino

Cada pipeline de aplicación destino recibe las siguientes variables al ser disparado:

| Variable | Descripción |
|----------|-------------|
| `ORCH_ENV` | Nombre del ambiente. |
| `ORCH_CLUSTER` | Nombre del cluster. |
| `ORCH_BRANCH` | Rama desplegada. |
| `ORCH_GROUP_ID` | ID del grupo padre. |
| `ORCH_GROUP_NAME` | Nombre completo del grupo padre. |
| `ORCH_AP_GROUP` | Path del subgrupo AP al que pertenece el proyecto. |
| `ORCH_PROJECT_ID` | ID del proyecto destino. |
| `ORCH_PROJECT_NAME` | Nombre (path) del proyecto destino. |
| `ORCH_PROJECT_PATH` | Path completo del proyecto destino. |
| `ORCH_PARENT_PIPELINE_ID` | ID del pipeline orquestador padre. |
| `ORCH_PARENT_PIPELINE_URL` | URL del pipeline orquestador padre. |
| `ORCH_DRY_RUN` | Indica si es una ejecución de prueba. |

Además se inyectan las variables definidas en `extra_variables` del `orchestrator-input.json`.

---

## Comportamiento en Rama `dev`

La rama `dev` tiene un comportamiento especial:

1. El job `trigger-run-environment` se ejecuta **automáticamente** (`when: always`).
2. El script `generate_run_child.py` consulta la API de GitLab para detectar si existe un **MR abierto** con `dev` como rama origen.
   - **Sin MR activo:** genera el child pipeline completo (4 jobs).
   - **Con MR activo:** genera el child pipeline reducido (solo `reports-status` automático y `rerun-pendings` manual), evitando despliegues durante revisiones de código.

---

## Scripts Auxiliares

### `generate_child_pipeline.sh`

Genera `child.yml` dinámicamente consultando la API de GitLab. Proceso:

1. Valida variables de entorno (`CONFIG_CICD`, `ACCESS_TOKEN`, `CI_API_V4_URL`).
2. Lee `orchestrator-input.json` para obtener `idGroup`, `mode`, `dryRun` y listas de proyectos.
3. Consulta la API para obtener todos los subgrupos cuyo nombre o path comience con `AP`.
4. Consulta todos los proyectos dentro de esos subgrupos (paginado, 100 por página).
5. Filtra proyectos según `mode`, lista `include`, lista `exclude` y apps del ambiente.
6. Valida que la rama del ambiente exista en cada proyecto seleccionado.
7. Genera `child.yml` con:
   - Un stage `control` con un job `gate_{ambiente}` (manual) por cada ambiente.
   - Un stage `{ambiente}_{cluster}` con un trigger job por cada proyecto válido.
8. Genera archivos de resumen: `projects_selected.json`, `projects_valid.json`, `projects_missing_branch.json`, `precheck-summary.txt`.

### `generate_environment_pipeline.sh`

Genera `environment-{ambiente}.yml` para un ambiente específico. Uso:

```bash
./generate_environment_pipeline.sh desarrollo
```

Sigue el mismo proceso que `generate_child_pipeline.sh` pero para un solo ambiente. Genera:
- Un job `gate_{ambiente}` (manual, `allow_failure: false`) en stage `gate`.
- Un trigger job por proyecto válido en stage `trigger`, todos dependientes del gate.

### `generate_orchestrator_from_group.py`

Script Python alternativo (usado por `.gitlab-ci-2.yml`). Lee la variable `CONFIG_CICD` de cada proyecto del grupo vía API y genera un child pipeline con un trigger job por cada combinación `ambiente/cluster/proyecto`. Soporta:

- Filtros por ambiente, cluster, proyecto (include/exclude).
- Paginación automática.
- Modo `ORCH_DRY_RUN` para simulación.
- Polling del pipeline destino con reintentos configurables.
- Ejecución automática del último job manual del pipeline destino (`AUTO_PLAY_LAST_MANUAL_JOB`).

---

## Validaciones Automáticas

El orquestador realiza las siguientes validaciones antes de generar el child pipeline:

| Validación | Descripción |
|------------|-------------|
| `ACCESS_TOKEN` presente | Falla si no está definido. |
| `CONFIG_CICD` presente y válido | Debe ser variable tipo File con JSON válido. |
| `idGroup` presente | Obligatorio en `orchestrator-input.json`. |
| Grupo padre existe en GitLab | Consulta la API y falla si no se encuentra. |
| Subgrupos `AP*` existen | Debe haber al menos un subgrupo cuyo nombre o path comience con `AP`. |
| Proyectos en subgrupos `AP*` | Debe haber al menos un proyecto en los subgrupos encontrados. |
| Rama existe en cada proyecto | Valida vía API que la rama del ambiente exista antes de generar el trigger. |
| `mode` válido | Solo acepta `include`, `exclude` o `all`. |
| `strategy` válida | Solo acepta `depend`. |

---

## Diagrama de Flujo

```mermaid
flowchart TD
    A([Push / Trigger Manual]) --> B[sync-config]
    B --> C[build]
    C --> D[generate-run-job]
    D --> E{Rama dev con MR activo?}
    E -- No --> F[run-child.yml completo]
    E -- Sí --> G[run-child.yml reducido]
    F --> H[trigger-run-environment]
    G --> H
    H --> I[Child Pipeline]
    I --> J[run-rama-environment]
    J --> K[rerun-pendings]
    J --> L[report-creates]
    J --> M[reports-status]
    J --> N{Trigger por proyecto}
    N --> O[Pipeline App 1]
    N --> P[Pipeline App 2]
    N --> Q[Pipeline App N]
```

```mermaid
sequenceDiagram
    participant CI as GitLab CI
    participant API as GitLab API
    participant Child as Child Pipeline
    participant App as Pipeline Aplicación

    CI->>CI: sync-config
    CI->>CI: build
    CI->>CI: generate-run-job (genera run-child.yml)
    CI->>API: ¿Existe MR abierto en dev?
    API-->>CI: Sí / No
    CI->>Child: trigger-run-environment (strategy: depend)
    Child->>API: Consulta proyectos del grupo AP*
    API-->>Child: Lista de proyectos
    Child->>API: Valida rama en cada proyecto
    API-->>Child: OK / Sin rama
    Child->>App: Trigger pipeline (por cada proyecto válido)
    App-->>Child: Estado final (success / failed)
    Child-->>CI: Estado consolidado
```

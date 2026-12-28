# Plan Maestro: Plataforma de Inteligencia Macro-Financiera y Sectorial (Argentina)

## 1. Visión y Objetivo del Proyecto
Construir una plataforma cuantitativa y automatizada basada en datos públicos argentinos y agentes de IA, capaz de replicar la infraestructura analítica central de una consultora económica y de mercados:
1. **Módulo Macro y Carry Trade:** Monitoreo diario de variables monetarias, cambiarias y de tasas para generar señales cuantitativas de entrada y salida de *carry trade* (con *backtesting* histórico).
2. **Módulo de Bonos y Curvas:** Valuación automatizada de curvas soberanas (USD) y en pesos (tasa fija / CER / Dollar-Linked), cálculo de inflación implícita (*breakeven*) y seguimiento de licitaciones.
3. **Módulo Sectorial (Fase posterior):** *Nowcasting* de actividad por sector combinando datos oficiales (INDEC, CAMMESA) y extracción automatizada de balances (CNV/SEC) mediante agentes LLM.

---

## 2. Protocolo de Trabajo para Agentes (Antigravity)

> **INSTRUCCIÓN CRÍTICA PARA EL ORQUESTADOR Y SUB-AGENTES:**
> Este repositorio opera bajo un esquema de **auditoría externa por hitos**. No debés avanzar de una Fase a la siguiente sin aprobación explícita del usuario.

### 2.1. Archivo de Memoria Obligatorio (`PROGRESS_LOG.md`)
Al iniciar el proyecto, se debe crear un archivo `PROGRESS_LOG.md` en la raíz del repositorio. Cada vez que se complete una tarea o sub-módulo, el agente responsable debe registrar:
- **Fecha y Fase/Tarea completada.**
- **Decisiones técnicas tomadas** (librerías, esquemas de base de datos, manejo de datos faltantes o feriados).
- **Fuentes de datos validadas** (endpoints exactos que funcionan y cuáles fallaron o requirieron *workaround*).
- **Resultados de pruebas y métricas** (cobertura de tests, resultados preliminares de backtesting, ejemplos de outputs).
- **Riesgos, bloqueos o supuestos financieros** que requieran validación humana.

### 2.2. Regla de Pausa en Checkpoints (Hitos de Auditoría)
Al finalizar cada fase marcada con **[CHECKPOINT DE AUDITORÍA EXTERNA]**:
1. Consolidar todo el estado actual, métricas y dudas en `PROGRESS_LOG.md`.
2. Verificar que todos los tests de la fase pasen en verde.
3. **Detener la ejecución** y enviar al usuario el siguiente aviso exacto:
   > *"Checkpoint [N] completado. El archivo `PROGRESS_LOG.md` está actualizado. Por favor, compartilo con tu auditor externo para validar el avance antes de pasar a la siguiente fase."*

---

## 3. Arquitectura Técnica Sugerida
- **Lenguaje:** Python 3.11+
- **Procesamiento de datos:** `pandas` / `polars`, `numpy`, `scipy`
- **Almacenamiento local (MVP):** `DuckDB` o `SQLite` (almacenado en `/data`, excluido de git si supera límites, con scripts reproducibles de ingesta).
- **Visualización:** `Streamlit` + `Plotly` (para iteración rápida y tableros interactivos).
- **Calidad y Testing:** `pytest` (tests unitarios para cálculos financieros y validación de esquemas de datos).
- **Estructura de carpetas inicial:**
  ```text
  ├── data/               # Base de datos local y archivos crudos/procesados (.gitignore)
  ├── src/
  │   ├── ingestion/      # Scripts de descarga de APIs (BCRA, INDEC, mercado)
  │   ├── models/         # Motor de curvas, carry trade, backtesting
  │   ├── agents/         # Pipelines de extracción de PDFs/normativas (Fase 3)
  │   └── utils/          # Manejo de fechas, feriados argentinos, logging
  ├── app/                # Dashboard en Streamlit
  ├── tests/              # Tests unitarios y de integridad de datos
  ├── MASTER_PLAN.md      # Este documento
  └── PROGRESS_LOG.md     # Registro vivo de avances para auditoría externa
  ```

---

## 4. Roadmap, Módulos y Chequeables

### Fase 0: Setup del Repositorio y Entorno
**Objetivo:** Dejar lista la estructura base, dependencias y el protocolo de memoria.
- [ ] Inicializar estructura de carpetas según la Sección 3.
- [ ] Configurar entorno virtual (`pyproject.toml` o `requirements.txt`) y `.gitignore`.
- [ ] Crear `PROGRESS_LOG.md` con la plantilla de registro.
- [ ] Implementar utilidad de calendario financiero argentino (días hábiles y feriados locales) en `src/utils/`.
- [ ] Configurar `pytest` y correr un test de humo (*smoke test*).

*(No requiere pausa larga; confirmar setup y pasar a Fase 1).*

---

### Fase 1: Ingesta de Datos Públicos (Macro y Mercado)
**Objetivo:** Construir *pipelines* automatizados, idempotentes y limpios hacia la base de datos local.
- [ ] **Conector API BCRA:** Descargar y normalizar series históricas diarias de:
  - Reservas Internacionales, Base Monetaria, Tipo de Cambio Mayorista (A3500), ITCRM, CER, TAMAR / tasas de referencia.
- [ ] **Conector de Mercado (Bonos y Dólar):** Integrar fuentes públicas/abiertas para precios diarios de:
  - Dólar MEP y CCL (brecha cambiaria).
  - Curva de Lecaps / Boncaps (tasa fija en pesos) y Boncer (CER).
  - Bonos soberanos en USD (AL30, GD30, etc.) y Riesgo País.
  - Futuros de dólar (Matba Rofex) o proxy de devaluación implícita si el acceso directo requiere credenciales.
- [ ] **Validación de Datos:** Crear tests automáticos que verifiquen ausencia de duplicados, consistencia de fechas y alertas ante valores nulos o quiebres atípicos.

> **[CHECKPOINT 1 — AUDITORÍA EXTERNA]**
> *Qué se va a auditar:* Calidad de las series descargadas, cobertura histórica, manejo de feriados y viabilidad de las fuentes de mercado elegidas.

---

### Fase 2: Motor Cuantitativo — Curvas de Bonos y Carry Trade (MVP Core)
**Objetivo:** Transformar los datos crudos en métricas financieras accionables y un sistema de reglas testeado históricamente.
- [ ] **Módulo de Curvas (`src/models/curves.py`):**
  - Calcular TIR, *Modified Duration* y paridad de bonos en pesos y USD.
  - Calcular inflación implícita (*breakeven*) comparando rendimientos de tasa fija (Lecap) vs. curva CER a plazos equivalentes.
- [ ] **Monitor de Carry Trade (`src/models/carry.py`):**
  - Construir tasa de *carry* esperada (tasa en pesos vs. devaluación implícita en futuros / *crawling peg*).
  - Construir un **Índice de Tensión Cambiaria (Early Warning)** combinando: nivel de ITCRM (atraso cambiario), variación de reservas netas/brutas, brecha cambiaria y pendiente de futuros.
- [ ] **Motor de Backtesting (`src/models/backtest.py`):**
  - Simular reglas objetivas de entrada/salida de *carry trade* (ej. pasar de pesos a USD MEP/CCL cuando el indicador de tensión supera un umbral).
  - **Regla estricta:** Evitar *look-ahead bias* (las decisiones del día $t$ solo pueden usar datos disponibles al cierre del día $t-1$).
  - Calcular métricas de desempeño: retorno acumulado en USD, *Sharpe ratio*, *Max Drawdown* y comparación contra *Buy & Hold* en USD.

> **[CHECKPOINT 2 — AUDITORÍA EXTERNA]**
> *Qué se va a auditar:* Rigor de las fórmulas financieras, ausencia de sesgo futuro (*look-ahead bias*) en el backtest y solidez económica de las señales de entrada/salida.

---

### Fase 3: Módulo Sectorial y Agentes de Datos No Estructurados
**Objetivo:** Incorporar seguimiento de economía real y extracción automatizada de documentos.
- [ ] **Ingesta Sectorial Estructurada:** Conectores para INDEC (EMAE, IPI manufacturero) y CAMMESA (demanda eléctrica por rubro/región) para 2 o 3 sectores piloto (ej. Energía, Construcción, Consumo).
- [ ] **Pipeline de Extracción con LLM (`src/agents/`):**
  - Diseñar un script que tome PDFs de balances (CNV / reportes 6-K de ADRs) o Comunicaciones del BCRA y extraiga a formato JSON estructurado: ingresos, EBITDA, deuda neta, *capex* y menciones a riesgos cambiarios/tarifarios.
  - Exigir que cada dato extraído incluya la cita textual o número de página de origen para evitar alucinaciones.

> **[CHECKPOINT 3 — AUDITORÍA EXTERNA]**
> *Qué se va a auditar:* Precisión de la extracción de los agentes sobre documentos reales y relevancia de los indicadores sectoriales elegidos.

---

### Fase 4: Dashboard Interactivo y Automatización
**Objetivo:** Consolidar todo en una interfaz usable diariamente y automatizar la actualización.
- [ ] **Tablero en Streamlit (`app/dashboard.py`):**
  - Pestaña 1: **Monitor de Carry Trade** (semáforo de riesgo, tasa vs. devaluación implícita, resultados del backtest).
  - Pestaña 2: **Curvas de Bonos** (gráficos interactivos de curvas USD, CER, tasa fija e inflación *breakeven*).
  - Pestaña 3: **Pulso Sectorial** (evolución de indicadores de actividad y resumen de balances/normativas).
- [ ] **Automatización:** Script maestro (`run_daily.py`) y configuración opcional de GitHub Actions para correr la ingesta y actualizar la base de forma programada.

> **[CHECKPOINT 4 — AUDITORÍA FINAL]**
> *Qué se va a auditar:* Funcionamiento de punta a punta, tiempos de ejecución, claridad visual y documentación final del repositorio.
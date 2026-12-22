# Copilot de experiencia del cliente (Olist)

Agente basado en LLM que responde preguntas de negocio sobre por qué se quejan los clientes de un marketplace, cruzando datos logísticos (SQL) con el texto de las reseñas (RAG).

> 🚧 En construcción.

## Componentes

- **Datos**: dataset público [Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) (~100k pedidos, ~41k reseñas con texto en portugués), modelado en DuckDB.
- **Servidor MCP** propio con tools de consulta: SQL de solo lectura con guardrails y métricas de nota y atraso por segmento.
- **RAG** sobre el texto de las reseñas.
- **Evals**: correctitud, fidelidad al contexto, seguridad (prompt injection, SQL destructivo), latencia y costo.
- **Observabilidad**: cada ejecución guarda su traza en JSON, con monitoreo en SQL.

## Cómo correrlo

Requiere Python 3.12 y [uv](https://docs.astral.sh/uv/).

```bash
uv sync
# Descargar los CSV de Olist en data/raw/olist/ y cargarlos en DuckDB
# (también carga las quejas ya clasificadas desde data/etiquetado/*.parquet):
uv run python -m copilot_pricing.cargar_olist
```

Para explorar la base: `duckdb -ui data/olist.duckdb` (ver `sql/00_guia_duckdb.sql`).

Para usar el copiloto (requiere `GEMINI_API_KEY` en `.env`, ver `.env.example`):

```bash
uv run streamlit run app/app.py                 # app de chat en http://localhost:8501
uv run python -m copilot_pricing.agente_mcp     # chat en la terminal
```

Las tools viven en un servidor MCP (`mcp_server/servidor.py`): el agente las descubre y las
llama por el protocolo, y cualquier otro cliente MCP (Claude Desktop, Claude Code, Cursor)
puede usarlas igual. Para probarlas a mano:

```bash
npx @modelcontextprotocol/inspector uv run python mcp_server/servidor.py
```

### Trazas y evals del agente

Cada pregunta deja una línea JSON en `trazas/AAAA-MM-DD.jsonl` con la pregunta, cada llamada
al modelo (incluidos los reintentos por saturación), los tokens, cada tool con sus argumentos,
resultado y latencia, y la respuesta final. Las consultas de monitoreo están en SQL:

```bash
duckdb < sql/02_monitoreo_trazas.sql
```

Los evals del agente (`evals/agente/casos.yaml`) son preguntas con chequeos deterministas
sobre la traza: qué tools usó y con qué argumentos, qué cifras dio, y reglas globales como
"si habla de correlación, tiene que haberla calculado". Corren sobre una copia de la base:

```bash
uv run python evals/agente/correr.py
```

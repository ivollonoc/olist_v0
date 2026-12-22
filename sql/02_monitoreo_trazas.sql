-- Monitoreo del agente a partir de sus trazas (trazas/*.jsonl, una línea por pregunta).
-- Se corre en memoria, sin tocar la base, desde la raíz del repo:  duckdb < sql/02_monitoreo_trazas.sql
-- (o pegando cada consulta en una sesión de `duckdb`).

CREATE OR REPLACE TEMP VIEW trazas AS
SELECT * FROM read_json_auto('trazas/*.jsonl', format = 'newline_delimited', union_by_name = true);

-- 1. Resumen por día y origen: volumen, errores, latencia y tokens.
SELECT CAST(inicio AS DATE)                      AS dia,
       origen,
       count(*)                                 AS preguntas,
       count(*) FILTER (error IS NOT NULL)      AS con_error,
       count(*) FILTER (tope_pasos)             AS llegaron_al_tope,
       round(avg(pasos), 1)                     AS pasos_prom,
       round(median(segundos), 1)               AS seg_p50,
       round(quantile_cont(segundos, 0.95), 1)  AS seg_p95,
       round(avg(tokens_total))                 AS tokens_prom
FROM trazas
GROUP BY ALL
ORDER BY dia DESC, origen;

-- 2. Qué tools se usan, cuánto fallan y cuánto tardan.
SELECT t.tool,
       count(*)                                  AS llamadas,
       count(*) FILTER (NOT t.ok)                AS errores,
       round(100.0 * count(*) FILTER (NOT t.ok) / count(*), 1) AS pct_error,
       round(avg(t.segundos), 3)                 AS seg_prom
FROM trazas, unnest(tools) AS u(t)
GROUP BY ALL
ORDER BY llamadas DESC;

-- 3. Disponibilidad de modelos: cuántos intentos dieron 503 y cuánto tarda cada uno.
SELECT i.modelo,
       count(*)                              AS intentos,
       count(*) FILTER (NOT i.ok)            AS saturado,
       round(avg(i.segundos) FILTER (i.ok), 2) AS seg_prom_ok
FROM trazas, unnest(llamadas) AS l(ll), unnest(ll.intentos) AS x(i)
GROUP BY ALL
ORDER BY intentos DESC;

-- 4. Preguntas que resolvió con SQL libre: candidatas a una tool fija nueva.
SELECT inicio, pregunta, count(*) AS consultas_sql
FROM trazas, unnest(tools) AS u(t)
WHERE t.tool = 'consultar_sql'
GROUP BY ALL
ORDER BY consultas_sql DESC, inicio DESC
LIMIT 20;

-- 5. Las 10 preguntas más lentas, con su cantidad de pasos.
SELECT inicio, origen, segundos, pasos, tokens_total, pregunta
FROM trazas
ORDER BY segundos DESC
LIMIT 10;

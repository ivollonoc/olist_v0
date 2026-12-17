-- =====================================================================
-- Guía rápida de DuckDB para alguien que viene de Presto/Trino
-- =====================================================================
-- Cómo correr esto:
--   duckdb -ui data/olist.duckdb       -> abre un editor web local (recomendado)
--   duckdb data/olist.duckdb           -> consola en la terminal
--   duckdb data/olist.duckdb < sql/00_guia_duckdb.sql   -> corre el archivo entero
--
-- Diferencia clave con Trino: DuckDB no es un servidor. Es una librería que
-- lee un archivo (.duckdb) en tu máquina. Sin cluster, sin colas, sin costo.
-- Ojo: mientras una sesión escribe en el archivo, otra no puede abrirlo para
-- escribir. Para solo mirar, abrilo con:  duckdb -readonly data/olist.duckdb
-- =====================================================================


-- ---------------------------------------------------------------------
-- 1. Explorar: qué hay en la base
-- ---------------------------------------------------------------------
SHOW ALL TABLES;                 -- todas las tablas de todos los schemas
DESCRIBE raw.reviews;            -- columnas y tipos
SUMMARIZE raw.order_items;       -- min, max, nulos, distintos, promedio... de cada columna


-- ---------------------------------------------------------------------
-- 2. Atajos de sintaxis que Trino no tiene
-- ---------------------------------------------------------------------

-- FROM primero: si querés "SELECT *", podés omitirlo
FROM raw.orders LIMIT 5;

-- EXCLUDE: todas las columnas menos algunas
SELECT * EXCLUDE (review_comment_title, review_answer_timestamp)
FROM raw.reviews LIMIT 5;

-- GROUP BY ALL: agrupa por todas las columnas que no son agregaciones
SELECT order_status, count(*) AS pedidos
FROM raw.orders
GROUP BY ALL
ORDER BY pedidos DESC;

-- Alias reutilizables en el mismo SELECT y en el WHERE
SELECT price, freight_value,
       freight_value / price AS flete_sobre_precio
FROM raw.order_items
WHERE flete_sobre_precio > 1      -- en Trino esto da error
LIMIT 5;

-- QUALIFY: filtrar por una window function sin subquery
-- (el ítem más caro de cada pedido)
SELECT order_id, product_id, price
FROM raw.order_items
QUALIFY row_number() OVER (PARTITION BY order_id ORDER BY price DESC) = 1
LIMIT 5;


-- ---------------------------------------------------------------------
-- 3. Fechas (lo que más vas a usar para atrasos)
-- ---------------------------------------------------------------------
SELECT
    order_purchase_timestamp,
    date_trunc('month', order_purchase_timestamp)       AS mes,
    strftime(order_purchase_timestamp, '%Y-%m')          AS mes_texto,
    order_delivered_customer_date::DATE                  AS entregado,   -- cast con ::
    date_diff('day', order_estimated_delivery_date,
                     order_delivered_customer_date)      AS dias_vs_estimado
FROM raw.orders
WHERE order_status = 'delivered'
LIMIT 5;


-- ---------------------------------------------------------------------
-- 4. Agregaciones útiles
-- ---------------------------------------------------------------------
SELECT
    review_score,
    count(*)                                      AS reviews,
    count(review_comment_message)                 AS con_texto,   -- count(col) ignora NULL
    count(*) FILTER (WHERE review_comment_title IS NOT NULL) AS con_titulo,
    round(100.0 * count(review_comment_message) / count(*), 1) AS pct_con_texto
FROM raw.reviews
GROUP BY ALL
ORDER BY review_score;

-- Percentiles (te van a servir para latencias p50/p95 en la Fase 4)
SELECT
    quantile_cont(price, 0.5)  AS p50,
    quantile_cont(price, 0.95) AS p95
FROM raw.order_items;


-- ---------------------------------------------------------------------
-- 5. Texto
-- ---------------------------------------------------------------------
-- ILIKE = LIKE sin distinguir mayúsculas
SELECT review_score, review_comment_message
FROM raw.reviews
WHERE review_comment_message ILIKE '%não recebi%'
LIMIT 5;

-- ¿Cuántas quejas mencionan la entrega?
SELECT count(*) AS menciona_entrega
FROM raw.reviews
WHERE regexp_matches(lower(review_comment_message), 'entreg|prazo|atras');


-- ---------------------------------------------------------------------
-- 6. Leer archivos directamente, sin cargarlos antes
-- ---------------------------------------------------------------------
SELECT count(*) FROM 'data/raw/olist/olist_sellers_dataset.csv';


-- ---------------------------------------------------------------------
-- 7. JSON (clave para las trazas de la Fase 4)
-- ---------------------------------------------------------------------
-- Armar JSON a partir de filas
SELECT json_object('order_id', order_id, 'status', order_status) AS traza
FROM raw.orders LIMIT 3;

-- Leer campos de un JSON con -> (devuelve JSON) y ->> (devuelve texto)
WITH t AS (
    SELECT '{"tool": "consultar_sql", "latencia_ms": 230, "args": {"limite": 100}}'::JSON AS traza
)
SELECT traza->>'tool'                      AS tool,
       (traza->>'latencia_ms')::INT        AS latencia_ms,
       traza->'args'->>'limite'            AS limite
FROM t;


-- ---------------------------------------------------------------------
-- EJERCICIO (para vos): ¿los pedidos que llegan tarde tienen peor nota?
-- ---------------------------------------------------------------------
-- Pistas:
--   * raw.orders y raw.reviews se unen por order_id
--   * "tarde" = order_delivered_customer_date > order_estimated_delivery_date
--   * quedate solo con order_status = 'delivered'
--   * calculá: pedidos, nota promedio y % de notas 1-2 para tarde vs a tiempo
--   * bonus: agrupá por días de atraso (0, 1-3, 4-7, 8+) y mirá cómo cae la nota

-- ¿Cómo cambia la nota según si la entrega le ganó, empató o perdió contra la fecha estimada?
--
-- beat = entregado antes del día estimado
-- meet = entregado el mismo día estimado
-- lose = entregado después del día estimado (atraso)
--
-- Se compara a nivel DÍA (::DATE) porque la fecha estimada viene sin hora (00:00:00):
-- si comparáramos timestamps, casi ninguna entrega "empataría".
-- Solo pedidos entregados (order_status = 'delivered') con fecha de entrega cargada.

WITH pedidos AS (
    SELECT
        order_id,
        CASE
            WHEN order_delivered_customer_date::DATE < order_estimated_delivery_date::DATE THEN '1_beat'
            WHEN order_delivered_customer_date::DATE = order_estimated_delivery_date::DATE THEN '2_meet'
            ELSE '3_lose'
        END AS vs_estimado
    FROM raw.orders
    WHERE order_status = 'delivered'
      AND order_delivered_customer_date IS NOT NULL
)
SELECT
    p.vs_estimado,
    count(*)                                                            AS reviews,
    round(100.0 * count(*) / sum(count(*)) OVER (), 1)                  AS pct_reviews,
    round(avg(r.review_score), 2)                                       AS nota_prom,
    round(100.0 * count(*) FILTER (WHERE r.review_score = 1) / count(*), 1) AS pct_1,
    round(100.0 * count(*) FILTER (WHERE r.review_score = 2) / count(*), 1) AS pct_2,
    round(100.0 * count(*) FILTER (WHERE r.review_score = 3) / count(*), 1) AS pct_3,
    round(100.0 * count(*) FILTER (WHERE r.review_score = 4) / count(*), 1) AS pct_4,
    round(100.0 * count(*) FILTER (WHERE r.review_score = 5) / count(*), 1) AS pct_5
FROM pedidos AS p
JOIN raw.reviews AS r USING (order_id)
GROUP BY ALL
ORDER BY p.vs_estimado;

-- Resultado (2026-12-17):
-- vs_estimado | reviews | pct_reviews | nota_prom | pct_1 | pct_2 | pct_3 | pct_4 | pct_5
-- 1_beat      |  88.653 |        92,7 |      4,29 |   6,6 |   2,6 |   8,0 |  20,3 |  62,4
-- 2_meet      |   1.291 |         1,3 |      4,03 |   8,5 |   3,9 |  13,8 |  23,4 |  50,4
-- 3_lose      |   6.409 |         6,7 |      2,27 |  53,7 |   8,7 |  10,9 |  10,2 |  16,5

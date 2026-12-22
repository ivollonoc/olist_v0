"""Las tools del copiloto: funciones Python comunes que consultan DuckDB.

No saben nada de LLMs ni de MCP: el servidor MCP (mcp_server/servidor.py) las expone.
Los tipos (Literal, Annotated + Field) no son decoración: el servidor los usa para generar
automáticamente el JSON Schema que ve el modelo (lo que antes escribíamos a mano).

Guardrails duros (en código, el modelo no puede saltearlos):
- La base se abre en SOLO LECTURA y sin acceso a archivos ni internet.
- Los parámetros cerrados (Literal) solo aceptan valores de una lista.
- consultar_sql: una sola sentencia SELECT, máximo de filas y timeout.
"""

import os
import threading
from pathlib import Path
from typing import Annotated, Literal

import duckdb
from pydantic import Field

RAIZ = Path(__file__).resolve().parents[2]
# COPILOTO_DB permite apuntar a otra base (por ejemplo, una copia para correr evals).
DB_PATH = Path(os.environ.get("COPILOTO_DB") or RAIZ / "data" / "olist.duckdb")

Segmento = Literal["categoria_producto", "vendedor", "estado_cliente"]
CategoriaQueja = Literal["logistica", "pedido_incorrecto", "producto", "atencion",
                         "stock_cancelacion", "otro"]
Subtipo = Literal["atraso", "plazo_largo", "no_llego", "error_entrega", "sin_seguimiento",
                  "danado", "producto_equivocado", "faltan_piezas", "calidad",
                  "distinto_al_anuncio", "no_funciona", "sin_respuesta", "cambio_devolucion",
                  "sin_stock", "cancelado", "precio", "pago", "sin_queja_clara"]

MAX_FILAS_SQL = 200
TIMEOUT_SQL_SEGUNDOS = 10


def conectar() -> duckdb.DuckDBPyConnection:
    """Conexión de solo lectura y sin acceso externo (no puede leer archivos ni URLs)."""
    return duckdb.connect(
        str(DB_PATH),
        read_only=True,
        config={"enable_external_access": False, "lock_configuration": True},
    )


# Base reutilizable: una fila por (pedido, segmento). Un pedido con varios productos o
# vendedores cuenta para cada uno.
SQL_BASE = """
WITH pedidos AS (
    SELECT DISTINCT
        oi.order_id,
        coalesce(t.product_category_name_english, p.product_category_name, 'sin_categoria')
                                         AS categoria_producto,
        oi.seller_id                     AS vendedor,
        c.customer_state                 AS estado_cliente
    FROM raw.order_items oi
    JOIN raw.orders o    USING (order_id)
    JOIN raw.customers c USING (customer_id)
    LEFT JOIN raw.products p USING (product_id)
    LEFT JOIN raw.category_translation t USING (product_category_name)
),
quejas AS (
    SELECT r.order_id, q.review_id, q.categoria, q.subtipo
    FROM etiquetado.quejas q
    JOIN raw.reviews r USING (review_id)
)
"""


def metricas_quejas(
    agrupar_por: Annotated[Segmento, Field(description="Por qué dimensión agrupar.")],
    categoria_queja: Annotated[CategoriaQueja | None, Field(description=(
        "Filtra un tipo de queja; omitir para contar todas. "
        "logistica=atraso/no llegó/dañado en el envío; "
        "pedido_incorrecto=producto equivocado o faltan piezas; "
        "producto=calidad/distinto al anuncio/no funciona; "
        "atencion=vendedor no responde o problemas de cambio; "
        "stock_cancelacion=vendido sin stock o cancelado."))] = None,
    subtipo: Annotated[Subtipo | None, Field(description=(
        "Filtra un problema específico. Usalo SIEMPRE que la pregunta nombre un problema "
        "concreto (ej. 'faltan piezas', 'atraso', 'no llegó', 'llegó dañado')."))] = None,
    top_n: Annotated[int, Field(ge=1, le=100, description="Cuántos segmentos devolver.")] = 10,
    min_pedidos: Annotated[int, Field(ge=1, description=(
        "Mínimo de pedidos para incluir un segmento. Evita rankings dominados por "
        "segmentos con 3 pedidos."))] = 50,
) -> list[dict]:
    """Ranking de segmentos (categoría de producto, vendedor o estado de Brasil del cliente)
    según cuántas reseñas negativas con queja tienen cada 1.000 pedidos.

    Usala para preguntas de '¿dónde/quién hay más quejas?'. Normaliza por volumen, así que
    compara segmentos grandes y chicos de forma justa.
    Devuelve: segmento, pedidos, quejas, quejas_cada_1000_pedidos.
    """
    filtro, params = "", {"min_pedidos": min_pedidos, "top_n": top_n}
    if categoria_queja:
        filtro += " AND q.categoria = $cat"
        params["cat"] = categoria_queja
    if subtipo:
        filtro += " AND q.subtipo = $sub"
        params["sub"] = subtipo

    # agrupar_por es un Literal validado: es seguro pegarlo en el SQL.
    sql = SQL_BASE + f"""
    SELECT
        p.{agrupar_por}                    AS segmento,
        count(DISTINCT p.order_id)         AS pedidos,
        count(DISTINCT q.review_id)        AS quejas,
        round(1000.0 * count(DISTINCT q.review_id) / count(DISTINCT p.order_id), 1)
                                           AS quejas_cada_1000_pedidos
    FROM pedidos p
    LEFT JOIN quejas q ON q.order_id = p.order_id {filtro}
    GROUP BY 1
    HAVING count(DISTINCT p.order_id) >= $min_pedidos
    ORDER BY quejas_cada_1000_pedidos DESC
    LIMIT $top_n
    """
    with conectar() as con:
        return con.execute(sql, params).df().to_dict("records")


def ejemplos_quejas(
    categoria_queja: CategoriaQueja,
    subtipo: Annotated[Subtipo | None, Field(description="Opcional: problema específico.")] = None,
    segmento_tipo: Segmento | None = None,
    segmento_valor: Annotated[str | None, Field(description=(
        "Valor exacto del segmento, tal como lo devolvió metricas_quejas "
        "(ej. 'bed_bath_table', 'SP' o el id del vendedor)."))] = None,
    n: Annotated[int, Field(ge=1, le=20, description="Cantidad de comentarios.")] = 5,
) -> list[dict]:
    """Comentarios reales de clientes (en portugués) de un tipo de queja, opcionalmente
    filtrados por segmento. Usala para entender POR QUÉ se quejan y citar evidencia."""
    condiciones, params = ["q.categoria = $cat"], {"cat": categoria_queja, "n": n}
    if subtipo:
        condiciones.append("q.subtipo = $sub")
        params["sub"] = subtipo
    if segmento_tipo and segmento_valor:
        condiciones.append(f"p.{segmento_tipo} = $seg")
        params["seg"] = segmento_valor

    sql = SQL_BASE + f"""
    SELECT DISTINCT r.review_score AS nota, q.subtipo, r.review_comment_message AS comentario
    FROM quejas q
    JOIN pedidos p     ON p.order_id = q.order_id
    JOIN raw.reviews r ON r.review_id = q.review_id
    WHERE {' AND '.join(condiciones)}
    ORDER BY hash(r.review_id)
    LIMIT $n
    """
    with conectar() as con:
        return con.execute(sql, params).df().to_dict("records")


def describir_esquema() -> list[dict]:
    """Lista las tablas y columnas disponibles (schemas raw y etiquetado), con su tipo.
    Usala ANTES de escribir SQL con consultar_sql, para no inventar nombres de columnas."""
    with conectar() as con:
        return con.execute("""
            SELECT table_schema || '.' || table_name AS tabla,
                   string_agg(column_name || ' ' || data_type, ', ' ORDER BY ordinal_position)
                       AS columnas
            FROM information_schema.columns
            WHERE table_schema IN ('raw', 'etiquetado')
            GROUP BY 1 ORDER BY 1
        """).df().to_dict("records")


def esquema_compacto() -> str:
    """El esquema en una línea por tabla: 'raw.orders: order_id VARCHAR, ...'.
    El servidor lo pega en la descripción de consultar_sql (~550 tokens) para que el modelo
    no tenga que adivinar nombres de tablas ni gastar un paso pidiéndolos."""
    tablas = "\n".join(f"- {t['tabla']}: {t['columnas']}" for t in describir_esquema())
    return tablas + "\n\n" + RELACIONES


# Cómo se unen las tablas: el esquema solo no lo dice, y el modelo lo adivinaba mal.
RELACIONES = """Cómo se unen:
- etiquetado.quejas.review_id = raw.reviews.review_id (quejas NO tiene order_id: pasá por raw.reviews)
- raw.reviews.order_id = raw.orders.order_id = raw.order_items.order_id = raw.payments.order_id
- raw.orders.customer_id = raw.customers.customer_id
- raw.order_items.product_id = raw.products.product_id; raw.order_items.seller_id = raw.sellers.seller_id
- raw.products.product_category_name = raw.category_translation.product_category_name
- Una reseña puede tener varias filas en etiquetado.quejas (una por categoría): contá con
  count(DISTINCT review_id). Un pedido puede tener varios ítems: agregá por order_id antes de unir."""


def _tablas_validas() -> str:
    return ", ".join(t["tabla"] for t in describir_esquema())


def consultar_sql(
    sql: Annotated[str, Field(description=(
        "Una sola consulta SELECT (o WITH ... SELECT) en dialecto DuckDB sobre las tablas "
        "de describir_esquema. Agregá y resumí en SQL: se devuelven como máximo 200 filas."))],
) -> dict:
    """Ejecuta SQL de solo lectura para preguntas que las otras tools no cubren, y para
    CALCULAR (correlaciones con corr(), comparaciones, tendencias) en vez de estimar a ojo.
    Preferí metricas_quejas y ejemplos_quejas cuando alcanzan: tienen las definiciones oficiales.
    Devuelve: columnas, filas, y si el resultado fue truncado."""
    with conectar() as con:
        sentencias = con.extract_statements(sql)
        if len(sentencias) != 1:
            raise ValueError("Mandá exactamente una sentencia SQL.")
        if sentencias[0].type != duckdb.StatementType.SELECT:
            raise ValueError(f"Solo se permiten consultas SELECT (recibí {sentencias[0].type.name}).")

        # Timeout: si la consulta tarda más, se interrumpe desde otro hilo.
        reloj = threading.Timer(TIMEOUT_SQL_SEGUNDOS, con.interrupt)
        reloj.start()
        try:
            cursor = con.execute(sql)
            columnas = [d[0] for d in cursor.description]
            filas = cursor.fetchmany(MAX_FILAS_SQL + 1)
        except duckdb.InterruptException:
            raise TimeoutError(f"La consulta superó {TIMEOUT_SQL_SEGUNDOS} s: simplificala o filtrá más.")
        except duckdb.CatalogException as e:
            # Error que enseña: si inventó una tabla, le devolvemos las que existen,
            # así se corrige en el próximo paso sin tener que pedir el esquema.
            raise ValueError(f"{e}\nTablas válidas (usá el prefijo de schema): {_tablas_validas()}")
        finally:
            reloj.cancel()

    truncado = len(filas) > MAX_FILAS_SQL
    return {
        "columnas": columnas,
        "filas": [list(f) for f in filas[:MAX_FILAS_SQL]],
        "truncado": truncado,
    }

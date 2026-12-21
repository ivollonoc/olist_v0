"""Agente mínimo: Gemini + 2 tools sobre DuckDB, con el loop de tool use escrito a mano.

Uso:
    uv run python 01_tool_use/agente_minimo.py "¿Qué categoría de producto tiene más quejas por faltan piezas?"
    uv run python 01_tool_use/agente_minimo.py --modelo gemini-3.8-flash "..."

Estructura del archivo (leelo en este orden):
    1. Las tools: funciones Python comunes que consultan DuckDB.
    2. Las declaraciones: la "ficha" de cada tool que ve el modelo (JSON Schema).
    3. El loop del agente: pregunta -> el modelo pide tools -> las ejecutamos -> responde.

Sin frameworks a propósito: esto es lo que LangChain, MCP, etc. hacen por debajo.
"""

import argparse
import json
import time
from pathlib import Path

import duckdb
from dotenv import load_dotenv
from google import genai
from google.genai import types

RAIZ = Path(__file__).resolve().parents[1]
DB_PATH = RAIZ / "data" / "olist.duckdb"
MODELO_DEFAULT = "gemini-3.5-flash-lite"  # el más disponible en el plan gratis (dic-2026)
MODELOS_RESPALDO = ["gemini-3.1-flash-lite", "gemini-3.8-flash"]
MAX_PASOS = 6  # tope de vueltas del loop: evita que el agente quede pidiendo tools para siempre

CATEGORIAS_QUEJA = ["logistica", "pedido_incorrecto", "producto", "atencion",
                    "stock_cancelacion", "otro"]
SUBTIPOS = ["atraso", "plazo_largo", "no_llego", "error_entrega", "sin_seguimiento", "danado",
            "producto_equivocado", "faltan_piezas", "calidad", "distinto_al_anuncio",
            "no_funciona", "sin_respuesta", "cambio_devolucion", "sin_stock", "cancelado",
            "precio", "pago", "sin_queja_clara"]


# =============================================================================
# 1. TOOLS: funciones comunes. El modelo nunca las ve, solo ve sus declaraciones.
# =============================================================================

# Base reutilizable: una fila por (reseña negativa etiquetada, pedido, segmento).
# Un pedido puede tener varios productos/vendedores: cuenta para cada uno.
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


def conectar() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(DB_PATH), read_only=True)


def metricas_quejas(agrupar_por: str, categoria_queja: str | None = None,
                    subtipo: str | None = None,
                    top_n: int = 10, min_pedidos: int = 50) -> list[dict]:
    """Ranking de segmentos por tasa de quejas (cada 1.000 pedidos)."""
    if agrupar_por not in ("categoria_producto", "vendedor", "estado_cliente"):
        raise ValueError(f"agrupar_por inválido: {agrupar_por}")
    if categoria_queja is not None and categoria_queja not in CATEGORIAS_QUEJA:
        raise ValueError(f"categoria_queja inválida: {categoria_queja}")
    if subtipo is not None and subtipo not in SUBTIPOS:
        raise ValueError(f"subtipo inválido: {subtipo}")

    # Los filtros se suman: categoría sola, subtipo solo, o los dos.
    filtro = ""
    if categoria_queja:
        filtro += " AND q.categoria = $cat"
    if subtipo:
        filtro += " AND q.subtipo = $sub"
    sql = SQL_BASE + f"""
    SELECT
        p.{agrupar_por}                                   AS segmento,
        count(DISTINCT p.order_id)                        AS pedidos,
        count(DISTINCT q.review_id)                       AS quejas,
        round(1000.0 * count(DISTINCT q.review_id) / count(DISTINCT p.order_id), 1)
                                                          AS quejas_cada_1000_pedidos
    FROM pedidos p
    LEFT JOIN quejas q ON q.order_id = p.order_id {filtro}
    GROUP BY 1
    HAVING count(DISTINCT p.order_id) >= $min_pedidos
    ORDER BY quejas_cada_1000_pedidos DESC
    LIMIT $top_n
    """
    params = {"min_pedidos": min_pedidos, "top_n": top_n}
    if categoria_queja:
        params["cat"] = categoria_queja
    if subtipo:
        params["sub"] = subtipo
    with conectar() as con:
        return con.execute(sql, params).df().to_dict("records")


def ejemplos_quejas(categoria_queja: str, subtipo: str | None = None,
                    segmento_tipo: str | None = None, segmento_valor: str | None = None,
                    n: int = 5) -> list[dict]:
    """Comentarios reales (en portugués) de un tipo de queja, opcionalmente de un segmento."""
    if categoria_queja not in CATEGORIAS_QUEJA:
        raise ValueError(f"categoria_queja inválida: {categoria_queja}")
    if segmento_tipo not in (None, "categoria_producto", "vendedor", "estado_cliente"):
        raise ValueError(f"segmento_tipo inválido: {segmento_tipo}")

    condiciones = ["q.categoria = $cat"]
    params: dict = {"cat": categoria_queja, "n": min(n, 20)}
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
    ORDER BY hash(r.review_id)   -- "al azar" pero reproducible
    LIMIT $n
    """
    with conectar() as con:
        return con.execute(sql, params).df().to_dict("records")


TOOLS = {"metricas_quejas": metricas_quejas, "ejemplos_quejas": ejemplos_quejas}


# =============================================================================
# 2. DECLARACIONES: lo único que el modelo sabe de cada tool.
#    Si la descripción es ambigua, el modelo elige mal. Escribirlas bien es diseño.
# =============================================================================

DECLARACIONES = [
    {
        "name": "metricas_quejas",
        "description": (
            "Ranking de segmentos (categoría de producto, vendedor o estado de Brasil del cliente) "
            "según cuántas reseñas negativas con queja tienen cada 1.000 pedidos. "
            "Usala para preguntas de '¿dónde/quién hay más quejas?'. Normaliza por volumen, "
            "así que compara segmentos grandes y chicos de forma justa. "
            "Devuelve: segmento, pedidos, quejas, quejas_cada_1000_pedidos."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agrupar_por": {
                    "type": "string",
                    "enum": ["categoria_producto", "vendedor", "estado_cliente"],
                    "description": "Por qué dimensión agrupar.",
                },
                "categoria_queja": {
                    "type": "string",
                    "enum": CATEGORIAS_QUEJA,
                    "description": (
                        "Filtra un tipo de queja. Omitir para contar todas. "
                        "logistica=atraso/no llegó/dañado en el envío; "
                        "pedido_incorrecto=producto equivocado o faltan piezas; "
                        "producto=calidad/distinto al anuncio/no funciona; "
                        "atencion=vendedor no responde o problemas de cambio; "
                        "stock_cancelacion=vendido sin stock o cancelado."
                    ),
                },
                "subtipo": {
                    "type": "string",
                    "enum": SUBTIPOS,
                    "description": (
                        "Filtra un problema específico dentro de la categoría. Usalo SIEMPRE que "
                        "la pregunta nombre un problema concreto (ej. 'faltan piezas', 'atraso', "
                        "'no llegó', 'llegó dañado') en vez de contar toda la categoría."
                    ),
                },
                "top_n": {"type": "integer", "description": "Cuántos segmentos devolver (default 10)."},
                "min_pedidos": {
                    "type": "integer",
                    "description": "Mínimo de pedidos para incluir un segmento (default 50). "
                                   "Evita rankings dominados por segmentos con 3 pedidos.",
                },
            },
            "required": ["agrupar_por"],
        },
    },
    {
        "name": "ejemplos_quejas",
        "description": (
            "Devuelve comentarios reales de clientes (en portugués) de un tipo de queja, "
            "opcionalmente filtrados por segmento. Usala para entender POR QUÉ se quejan "
            "y para citar evidencia concreta en la respuesta."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "categoria_queja": {"type": "string", "enum": CATEGORIAS_QUEJA},
                "subtipo": {
                    "type": "string",
                    "enum": SUBTIPOS,
                    "description": "Opcional: un problema específico dentro de la categoría.",
                },
                "segmento_tipo": {
                    "type": "string",
                    "enum": ["categoria_producto", "vendedor", "estado_cliente"],
                },
                "segmento_valor": {
                    "type": "string",
                    "description": "Valor exacto del segmento, tal como lo devolvió metricas_quejas "
                                   "(ej. 'bed_bath_table', 'SP' o el id del vendedor).",
                },
                "n": {"type": "integer", "description": "Cantidad de comentarios (máx. 20, default 5)."},
            },
            "required": ["categoria_queja"],
        },
    },
]

INSTRUCCIONES = """Sos un copiloto de experiencia del cliente para un marketplace brasileño (datos Olist 2016-2018).
Respondés en castellano rioplatense, breve y con números concretos.
- Usá las tools para obtener datos: nunca inventes cifras.
- Si citás comentarios, traducilos al castellano.
- Si la pregunta no se puede responder con las tools disponibles, decilo.
- No afirmes correlaciones ni tendencias que no hayas calculado con una tool. Si el usuario
  trae una hipótesis, mostrá también los datos que la contradicen, no solo los que la apoyan.
- Distinguí lo que sale de los datos de lo que es conocimiento general tuyo (aclaralo).
"""


# =============================================================================
# 3. EL LOOP DEL AGENTE
# =============================================================================

def ejecutar_tool(nombre: str, args: dict) -> dict:
    """Corre la función pedida. Los errores se devuelven al modelo (no se rompe el loop),
    así puede corregir los argumentos y reintentar."""
    if nombre not in TOOLS:
        return {"error": f"La tool '{nombre}' no existe."}
    try:
        return {"resultado": TOOLS[nombre](**args)}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


SATURADO_SEGUNDOS = 120
_saturados: dict[str, float] = {}  # modelo -> momento en que dio 503 (se saltea por 2 minutos)


def llamar_modelo(cliente, modelo, historial, config, rondas: int = 2):
    """generate_content con respaldo ante 503 (modelo saturado, frecuente en el plan gratis).
    Un modelo que da 503 se saltea durante SATURADO_SEGUNDOS y se usa el siguiente;
    si fallan todos, espera unos segundos y hace una ronda más."""
    candidatos = [modelo] + [m for m in MODELOS_RESPALDO if m != modelo]
    for ronda in range(rondas):
        ahora = time.time()
        disponibles = [m for m in candidatos
                       if ahora - _saturados.get(m, 0) > SATURADO_SEGUNDOS] or candidatos
        for m in disponibles:
            try:
                return cliente.models.generate_content(model=m, contents=historial, config=config)
            except genai.errors.ServerError as e:
                _saturados[m] = time.time()
                print(f"  ({m} saturado, error {e.code}; paso al siguiente modelo)", flush=True)
        if ronda < rondas - 1:
            time.sleep(5)
    raise RuntimeError("Todos los modelos están saturados: probá en unos minutos.")


def preguntar(pregunta: str, modelo: str = MODELO_DEFAULT, verbose: bool = True,
              historial: list | None = None, pasos: list | None = None) -> str:
    """Responde una pregunta. Si se pasa `historial`, lo usa y lo agranda en el lugar:
    así el modo chat "recuerda" las preguntas anteriores (la memoria es solo esta lista)."""
    cliente = genai.Client()
    config = types.GenerateContentConfig(
        system_instruction=INSTRUCCIONES,
        tools=[types.Tool(function_declarations=DECLARACIONES)],
        temperature=0,
        # Razonamiento bajo: para elegir tools alcanza, y los modelos "flash" con razonamiento
        # alto pueden tardar minutos en el plan gratis.
        thinking_config=types.ThinkingConfig(thinking_level="low"),
    )
    # La "conversación" es una lista de mensajes que vamos agrandando en cada vuelta.
    if historial is None:
        historial = []
    historial.append(types.Content(role="user", parts=[types.Part(text=pregunta)]))

    for paso in range(1, MAX_PASOS + 1):
        respuesta = llamar_modelo(cliente, modelo, historial, config)
        pedidos = respuesta.function_calls or []

        if not pedidos:  # el modelo respondió con texto: terminamos
            historial.append(respuesta.candidates[0].content)
            return respuesta.text

        # Guardamos el turno del modelo tal cual (incluye su pedido de tools).
        historial.append(respuesta.candidates[0].content)

        # Ejecutamos cada tool pedida y le devolvemos el resultado.
        partes = []
        for fc in pedidos:
            args = dict(fc.args or {})
            resultado = ejecutar_tool(fc.name, args)
            if pasos is not None:  # para que una interfaz (ej. la app) muestre qué hizo el agente
                pasos.append({"paso": paso, "tool": fc.name, "args": args, "resultado": resultado})
            if verbose:
                filas = len(resultado.get("resultado", [])) if "resultado" in resultado else "ERROR"
                print(f"  [paso {paso}] {fc.name}({json.dumps(args, ensure_ascii=False)}) -> {filas} filas")
            partes.append(types.Part.from_function_response(
                name=fc.name, response=json.loads(json.dumps(resultado, default=str))))
        historial.append(types.Content(role="user", parts=partes))

    return "No llegué a una respuesta en el máximo de pasos permitido."


def chat(modelo: str) -> None:
    """Modo conversación en la terminal: escribís, responde, y recuerda lo anterior."""
    print(f"Copiloto de quejas (modelo {modelo}). Escribí tu pregunta; 'salir' para terminar, "
          "'nuevo' para empezar una conversación de cero.\n")
    historial: list = []
    while True:
        try:
            pregunta = input("vos> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not pregunta:
            continue
        if pregunta.lower() in ("salir", "exit", "quit"):
            break
        if pregunta.lower() == "nuevo":
            historial = []
            print("(conversación nueva)\n")
            continue
        try:
            print("\ncopiloto> " + preguntar(pregunta, modelo=modelo, historial=historial) + "\n")
        except Exception as e:
            print(f"\n(error: {e})\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pregunta", nargs="?", help="Si la omitís, entra en modo chat.")
    parser.add_argument("--modelo", default=MODELO_DEFAULT)
    args = parser.parse_args()
    load_dotenv(RAIZ / ".env")
    if args.pregunta is None:
        chat(args.modelo)
        return
    print(f"\n{args.pregunta}\n")
    print("\n" + preguntar(args.pregunta, modelo=args.modelo))


if __name__ == "__main__":
    main()

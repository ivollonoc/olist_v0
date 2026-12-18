"""Clasifica reseñas negativas de Olist según la taxonomía de quejas, usando Gemini.

Uso (muestra para revisión humana, con traducción):
    uv run python -m copilot_pricing.clasificar_quejas --n 50

El núcleo es `clasificar_lote`, que reutilizan la validación de modelos y la
clasificación masiva. Requiere GEMINI_API_KEY en .env y que la base no esté
abierta en otro programa.
"""

import argparse
import csv
import random
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import duckdb
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

RAIZ = Path(__file__).resolve().parents[2]
DB_PATH = RAIZ / "data" / "olist.duckdb"
SALIDA_DIR = RAIZ / "evals" / "etiquetas"
MODELO_DEFAULT = "gemini-3.8-flash"

# Al modelo le mandamos la taxonomía sin la sección de historial (no le aporta).
TAXONOMIA = (
    (RAIZ / "docs" / "taxonomia_quejas.md").read_text(encoding="utf-8").split("## Historial")[0].strip()
)


# --- Formato de respuesta que le exigimos al modelo (structured output) -------
# Gemini recibe este esquema y está obligado a responder un JSON que lo cumpla.
# Los Enum restringen los valores posibles: el modelo no puede inventar categorías.

class Categoria(str, Enum):
    logistica = "logistica"
    pedido_incorrecto = "pedido_incorrecto"
    producto = "producto"
    atencion = "atencion"
    stock_cancelacion = "stock_cancelacion"
    otro = "otro"


class Etiqueta(BaseModel):
    categoria: Categoria
    subtipo: str  # ej. "atraso"; vacío si el texto no lo especifica


class Clasificacion(BaseModel):
    id: int  # número corto (1, 2, 3...) en vez del review_id: ahorra tokens y errores
    etiquetas: list[Etiqueta]


class ClasificacionConTraduccion(Clasificacion):
    traduccion_es: str


PROMPT = """Sos un analista de experiencia del cliente de un marketplace brasileño.
Vas a clasificar reseñas negativas (en portugués) según esta taxonomía:

{taxonomia}

Para cada reseña devolvé:
- id: el mismo número que recibiste
- etiquetas: una o más (categoria, subtipo). Usá solo subtipos de la tabla,
  o "" si el texto no permite precisarlo. No agregues etiquetas que el texto no sostenga.
{extra}
Devolvé exactamente una entrada por reseña, sin saltear ninguna.

Reseñas:
{resenas}
"""


@dataclass
class ResultadoLote:
    etiquetas: dict[str, str]  # review_id -> "categoria/subtipo; categoria/subtipo"
    traducciones: dict[str, str]
    tokens_entrada: int
    tokens_salida: int
    tokens_pensamiento: int
    segundos: float


_cliente: genai.Client | None = None


def cliente() -> genai.Client:
    """Un solo cliente para todo el proceso (si se crea y descarta en cada llamada,
    Python lo cierra antes de que termine el request)."""
    global _cliente
    if _cliente is None:
        _cliente = genai.Client()
    return _cliente


def formatear(etiquetas: list[Etiqueta]) -> str:
    return "; ".join(f"{e.categoria.value}/{e.subtipo}".rstrip("/") for e in etiquetas)


def clasificar_lote(
    resenas: list[dict],
    modelo: str = MODELO_DEFAULT,
    traducir: bool = False,
    pensamiento: str | None = "low",
) -> ResultadoLote:
    """Clasifica una lista de reseñas en UNA llamada al modelo.

    resenas: dicts con review_id y comentario.
    pensamiento: nivel de razonamiento ("minimal", "low", ...) o None para el default del modelo.
    """
    texto = "\n".join(f"{i}. {r['comentario']}" for i, r in enumerate(resenas, start=1))
    extra = "- traduccion_es: traducción fiel al castellano rioplatense, breve\n" if traducir else ""
    esquema = ClasificacionConTraduccion if traducir else Clasificacion

    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=list[esquema],
        temperature=0,
    )
    if pensamiento:
        config.thinking_config = types.ThinkingConfig(thinking_level=pensamiento)

    inicio = time.perf_counter()
    respuesta = cliente().models.generate_content(
        model=modelo,
        contents=PROMPT.format(taxonomia=TAXONOMIA, extra=extra, resenas=texto),
        config=config,
    )
    segundos = time.perf_counter() - inicio

    etiquetas, traducciones = {}, {}
    for c in respuesta.parsed or []:
        if 1 <= c.id <= len(resenas):  # descartamos ids inventados
            rid = resenas[c.id - 1]["review_id"]
            etiquetas[rid] = formatear(c.etiquetas)
            if traducir:
                traducciones[rid] = c.traduccion_es

    uso = respuesta.usage_metadata
    return ResultadoLote(
        etiquetas=etiquetas,
        traducciones=traducciones,
        tokens_entrada=uso.prompt_token_count or 0,
        tokens_salida=uso.candidates_token_count or 0,
        tokens_pensamiento=uso.thoughts_token_count or 0,
        segundos=segundos,
    )


def leer_resenas(review_ids: list[str] | None = None, con=None) -> list[dict]:
    """Reseñas con nota 1 a 3 y comentario, ordenadas por review_id (orden fijo).

    con: conexión abierta a reutilizar (DuckDB no deja abrir el mismo archivo dos veces
    con configuraciones distintas). Si no se pasa, abre una de solo lectura.
    """
    propia = con is None
    if propia:
        con = duckdb.connect(str(DB_PATH), read_only=True)
    filas = con.execute(
        """
        SELECT review_id, review_score, review_comment_message
        FROM raw.reviews
        WHERE review_score <= 3
          AND trim(coalesce(review_comment_message, '')) <> ''
        ORDER BY review_id
        """
    ).fetchall()
    if propia:
        con.close()
    resenas = [
        {"review_id": r[0], "nota": r[1], "comentario": " ".join(r[2].split())} for r in filas
    ]
    if review_ids is not None:
        por_id = {r["review_id"]: r for r in resenas}
        resenas = [por_id[i] for i in review_ids if i in por_id]
    return resenas


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=50)
    parser.add_argument("--semilla", type=int, default=42)
    parser.add_argument("--modelo", default=MODELO_DEFAULT)
    args = parser.parse_args()

    destino = SALIDA_DIR / f"quejas_muestra_{args.n}.csv"
    if destino.exists():
        raise SystemExit(f"{destino.relative_to(RAIZ)} ya existe (puede tener revisión humana). "
                         "Borralo o renombralo a mano si querés regenerarlo.")

    load_dotenv(RAIZ / ".env")
    resenas = random.Random(args.semilla).sample(leer_resenas(), args.n)
    res = clasificar_lote(resenas, modelo=args.modelo, traducir=True, pensamiento=None)
    print(f"Tokens: entrada={res.tokens_entrada} salida={res.tokens_salida} "
          f"pensamiento={res.tokens_pensamiento}")

    SALIDA_DIR.mkdir(parents=True, exist_ok=True)
    with destino.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["review_id", "nota", "comentario_pt", "traduccion_es",
                    "etiquetas_gemini", "ok", "correccion"])
        for r in resenas:
            rid = r["review_id"]
            w.writerow([rid, r["nota"], r["comentario"], res.traducciones.get(rid, ""),
                        res.etiquetas.get(rid, "FALTA"), "", ""])

    faltan = sum(1 for r in resenas if r["review_id"] not in res.etiquetas)
    print(f"Planilla: {destino.relative_to(RAIZ)}  ({len(resenas)} reseñas, {faltan} sin respuesta)")


if __name__ == "__main__":
    main()

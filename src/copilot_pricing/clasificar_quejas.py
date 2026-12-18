"""Clasifica reseñas negativas de Olist según la taxonomía de quejas, usando Gemini.

Uso:
    uv run python -m copilot_pricing.clasificar_quejas --n 50

Toma una muestra al azar (reproducible) de reseñas con nota 1 a 3 y comentario,
le pide a Gemini la categoría, el subtipo y una traducción al castellano,
y guarda una planilla CSV para revisión humana en evals/etiquetas/.

Requiere GEMINI_API_KEY en .env y que la base no esté abierta en otro programa.
"""

import argparse
import csv
import random
from enum import Enum
from pathlib import Path

import duckdb
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

RAIZ = Path(__file__).resolve().parents[2]
DB_PATH = RAIZ / "data" / "olist.duckdb"
TAXONOMIA = (RAIZ / "docs" / "taxonomia_quejas.md").read_text(encoding="utf-8")
SALIDA_DIR = RAIZ / "evals" / "etiquetas"

MODELO = "gemini-3.8-flash"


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
    review_id: str
    traduccion_es: str
    etiquetas: list[Etiqueta]


PROMPT = """Sos un analista de experiencia del cliente de un marketplace brasileño.
Vas a clasificar reseñas negativas (en portugués) según esta taxonomía:

{taxonomia}

Para cada reseña devolvé:
- review_id: el mismo id que recibiste
- traduccion_es: traducción fiel al castellano rioplatense, breve
- etiquetas: una o más (categoria, subtipo). Usá solo subtipos de la tabla,
  o "" si el texto no permite precisarlo. No agregues etiquetas que el texto no sostenga.

Reseñas:
{resenas}
"""


def muestrear(n: int, semilla: int) -> list[dict]:
    con = duckdb.connect(str(DB_PATH), read_only=True)
    filas = con.execute(
        """
        SELECT review_id, review_score, review_comment_message
        FROM raw.reviews
        WHERE review_score <= 3
          AND trim(coalesce(review_comment_message, '')) <> ''
        ORDER BY review_id   -- orden fijo: con la misma semilla, siempre la misma muestra
        """
    ).fetchall()
    con.close()
    elegidas = random.Random(semilla).sample(filas, n)
    return [
        {"review_id": r[0], "nota": r[1], "comentario": " ".join(r[2].split())}
        for r in elegidas
    ]


def clasificar(resenas: list[dict]) -> list[Clasificacion]:
    texto = "\n".join(f"- [{r['review_id']}] {r['comentario']}" for r in resenas)
    cliente = genai.Client()
    respuesta = cliente.models.generate_content(
        model=MODELO,
        contents=PROMPT.format(taxonomia=TAXONOMIA, resenas=texto),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=list[Clasificacion],
            temperature=0,
        ),
    )
    uso = respuesta.usage_metadata
    print(f"Tokens: entrada={uso.prompt_token_count} salida={uso.candidates_token_count} "
          f"total={uso.total_token_count}")
    return respuesta.parsed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=50)
    parser.add_argument("--semilla", type=int, default=42)
    args = parser.parse_args()

    load_dotenv(RAIZ / ".env")
    resenas = muestrear(args.n, args.semilla)
    resultado = {c.review_id: c for c in clasificar(resenas)}

    SALIDA_DIR.mkdir(parents=True, exist_ok=True)
    destino = SALIDA_DIR / f"quejas_muestra_{args.n}.csv"
    with destino.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["review_id", "nota", "comentario_pt", "traduccion_es",
                    "etiquetas_gemini", "ok", "correccion"])
        for r in resenas:
            c = resultado.get(r["review_id"])
            etiquetas = (
                "; ".join(f"{e.categoria.value}/{e.subtipo}".rstrip("/") for e in c.etiquetas)
                if c else "FALTA"
            )
            w.writerow([r["review_id"], r["nota"], r["comentario"],
                        c.traduccion_es if c else "", etiquetas, "", ""])

    faltan = sum(1 for r in resenas if r["review_id"] not in resultado)
    print(f"Planilla: {destino.relative_to(RAIZ)}  ({len(resenas)} reseñas, {faltan} sin respuesta)")


if __name__ == "__main__":
    main()

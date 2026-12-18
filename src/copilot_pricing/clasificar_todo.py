"""Clasifica TODAS las reseñas negativas con comentario y guarda las etiquetas en DuckDB.

Uso:
    uv run python -m copilot_pricing.clasificar_todo
    uv run python -m copilot_pricing.clasificar_todo --lote 500 --max-requests 10

- Es reanudable: salta las reseñas que ya tienen etiquetas, así que si se corta
  (límite diario, error de red) se vuelve a correr y sigue desde donde quedó.
- El primer lote incluye las 50 reseñas revisadas a mano (control de calidad):
  al terminarlo imprime el acierto, para confirmar que con lotes grandes no se degrada.

Tablas que escribe (schema `etiquetado`):
- quejas: una fila por (reseña, categoría, subtipo). Ver docs/taxonomia_quejas.md.
- lotes:  una fila por request al modelo (tokens, tiempo, cuántas devolvió).
"""

import argparse
import random
import time
from datetime import datetime

import duckdb
from dotenv import load_dotenv

from copilot_pricing.clasificar_quejas import DB_PATH, RAIZ, clasificar_lote, leer_resenas
from copilot_pricing.validar_modelos import a_conjunto, cargar_gold, categorias

MODELO = "gemini-3.1-flash-lite"
VERSION_TAXONOMIA = "v1"

DDL = """
CREATE SCHEMA IF NOT EXISTS etiquetado;
CREATE TABLE IF NOT EXISTS etiquetado.quejas (
    review_id         VARCHAR,
    categoria         VARCHAR,
    subtipo           VARCHAR,   -- '' si el texto no lo precisa
    modelo            VARCHAR,
    version_taxonomia VARCHAR,
    lote_id           INTEGER,
    fecha             TIMESTAMP
);
CREATE TABLE IF NOT EXISTS etiquetado.lotes (
    lote_id            INTEGER,
    modelo             VARCHAR,
    resenas_enviadas   INTEGER,
    resenas_devueltas  INTEGER,
    tokens_entrada     INTEGER,
    tokens_salida      INTEGER,
    tokens_pensamiento INTEGER,
    segundos           DOUBLE,
    error              VARCHAR,
    fecha              TIMESTAMP
);
"""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lote", type=int, default=500, help="reseñas por request")
    parser.add_argument("--max-requests", type=int, default=40)
    parser.add_argument("--modelo", default=MODELO)
    args = parser.parse_args()
    load_dotenv(RAIZ / ".env")

    con = duckdb.connect(str(DB_PATH))
    con.execute(DDL)
    hechas = {r[0] for r in con.execute("SELECT DISTINCT review_id FROM etiquetado.quejas").fetchall()}
    proximo_lote = con.execute("SELECT coalesce(max(lote_id), 0) + 1 FROM etiquetado.lotes").fetchone()[0]

    gold = cargar_gold()
    pendientes = [r for r in leer_resenas(con=con) if r["review_id"] not in hechas]
    # Control primero: las 50 revisadas van mezcladas en el primer lote.
    control = [r for r in pendientes if r["review_id"] in gold]
    resto = [r for r in pendientes if r["review_id"] not in gold]
    random.Random(42).shuffle(resto)
    primer = control + resto[: max(0, args.lote - len(control))]
    random.Random(7).shuffle(primer)
    cola = primer + resto[len(primer) - len(control):]

    print(f"Ya etiquetadas: {len(hechas):,} | pendientes: {len(cola):,} | lote: {args.lote}")

    for n_req in range(args.max_requests):
        lote = cola[n_req * args.lote:(n_req + 1) * args.lote]
        if not lote:
            break
        lote_id = proximo_lote + n_req
        ahora = datetime.now()
        try:
            res = clasificar_lote(lote, modelo=args.modelo, pensamiento="low")
        except Exception as e:
            msg = str(e)[:300]
            print(f"Lote {lote_id}: ERROR {msg[:120]}")
            con.execute("INSERT INTO etiquetado.lotes VALUES (?, ?, ?, 0, 0, 0, 0, 0, ?, ?)",
                        [lote_id, args.modelo, len(lote), msg, ahora])
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                print("Límite de cuota alcanzado: volvé a correr más tarde y sigue desde acá.")
                break
            time.sleep(15)
            continue

        filas = []
        for rid, etiquetas in res.etiquetas.items():
            for e in a_conjunto(etiquetas):
                cat, _, sub = e.partition("/")
                filas.append([rid, cat, sub, args.modelo, VERSION_TAXONOMIA, lote_id, ahora])
        if filas:
            con.executemany("INSERT INTO etiquetado.quejas VALUES (?, ?, ?, ?, ?, ?, ?)", filas)
        con.execute("INSERT INTO etiquetado.lotes VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                    [lote_id, args.modelo, len(lote), len(res.etiquetas), res.tokens_entrada,
                     res.tokens_salida, res.tokens_pensamiento, res.segundos, ahora])
        print(f"Lote {lote_id}: {len(res.etiquetas)}/{len(lote)} devueltas | "
              f"{res.tokens_entrada + res.tokens_salida + res.tokens_pensamiento:,} tokens | "
              f"{res.segundos:.0f}s")

        # Control de calidad sobre las reseñas revisadas que vinieron en este lote
        en_lote = [r["review_id"] for r in lote if r["review_id"] in gold]
        if en_lote:
            ok = sum(categorias(a_conjunto(res.etiquetas.get(rid, ""))) == categorias(gold[rid])
                     for rid in en_lote)
            print(f"   Control: {ok}/{len(en_lote)} aciertos en categorías "
                  f"({100 * ok / len(en_lote):.0f}%; en la validación con lotes de 50 fue 96%)")

        time.sleep(13)  # 5 requests por minuto como máximo

    total = con.execute("SELECT count(DISTINCT review_id) FROM etiquetado.quejas").fetchone()[0]
    con.close()
    print(f"\nTotal etiquetadas: {total:,}")


if __name__ == "__main__":
    main()

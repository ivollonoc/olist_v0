"""Compara modelos de Gemini contra las 50 reseñas revisadas a mano (el "gold set").

Uso:
    uv run python -m copilot_pricing.validar_modelos
    uv run python -m copilot_pricing.validar_modelos --modelos gemini-3.5-flash-lite gemini-3.8-flash

Cada modelo gasta 1 request de SU cupo diario (los límites del plan gratis son por modelo).

Métricas por modelo:
- acierto_categorias: % de reseñas donde el conjunto de categorías coincide con el gold
  (lo que importa para buscar patrones: ¿es logística, producto, atención...?).
- acierto_exacto: % donde coinciden categorías Y subtipos.
- faltantes: reseñas que el modelo no devolvió.

Guarda el resumen en evals/resultados/validacion_modelos.csv y el detalle por reseña
en evals/resultados/validacion_detalle.csv (para analizar los errores).
"""

import argparse
import csv
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from copilot_pricing.clasificar_quejas import RAIZ, clasificar_lote, leer_resenas

GOLD = RAIZ / "evals" / "etiquetas" / "quejas_muestra_50.csv"
RESULTADOS = RAIZ / "evals" / "resultados"

MODELOS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]  # los 2.5 ya no están disponibles para cuentas nuevas (404)


def a_conjunto(etiquetas: str) -> set[str]:
    return {e.strip() for e in etiquetas.split(";") if e.strip()}


def categorias(etiquetas: set[str]) -> set[str]:
    return {e.split("/")[0] for e in etiquetas}


def cargar_gold() -> dict[str, set[str]]:
    gold = {}
    with GOLD.open(encoding="utf-8") as f:
        for fila in csv.DictReader(f):
            correcta = fila["etiquetas_gemini"] if fila["ok"] == "1" else fila["correccion"]
            gold[fila["review_id"]] = a_conjunto(correcta)
    return gold


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--modelos", nargs="+", default=MODELOS)
    parser.add_argument("--pensamiento", default="low")
    args = parser.parse_args()

    load_dotenv(RAIZ / ".env")
    gold = cargar_gold()
    resenas = leer_resenas(list(gold))
    RESULTADOS.mkdir(parents=True, exist_ok=True)
    fecha = datetime.now().isoformat(timespec="seconds")

    resumen, detalle = [], []
    for modelo in args.modelos:
        print(f"→ {modelo} ...", end=" ", flush=True)
        try:
            try:
                res = clasificar_lote(resenas, modelo=modelo, pensamiento=args.pensamiento)
            except Exception as e:
                # Algunos modelos (ej. 2.5) no aceptan thinking_level: reintentamos sin él.
                if "thinking" not in str(e).lower():
                    raise
                res = clasificar_lote(resenas, modelo=modelo, pensamiento=None)
        except Exception as e:
            print(f"ERROR: {str(e)[:150]}")
            resumen.append({"fecha": fecha, "modelo": modelo, "error": str(e)[:200]})
            continue

        ok_cat = ok_exacto = 0
        for rid, esperado in gold.items():
            pred = a_conjunto(res.etiquetas.get(rid, ""))
            c = categorias(pred) == categorias(esperado)
            x = pred == esperado
            ok_cat += c
            ok_exacto += x
            detalle.append({
                "modelo": modelo, "review_id": rid,
                "gold": "; ".join(sorted(esperado)), "prediccion": "; ".join(sorted(pred)),
                "ok_categorias": int(c), "ok_exacto": int(x),
            })

        n = len(gold)
        fila = {
            "fecha": fecha, "modelo": modelo,
            "acierto_categorias": round(100 * ok_cat / n, 1),
            "acierto_exacto": round(100 * ok_exacto / n, 1),
            "faltantes": n - len(res.etiquetas),
            "tokens_entrada": res.tokens_entrada,
            "tokens_salida": res.tokens_salida,
            "tokens_pensamiento": res.tokens_pensamiento,
            "segundos": round(res.segundos, 1),
            "error": "",
        }
        resumen.append(fila)
        print(f"categorías {fila['acierto_categorias']}% | exacto {fila['acierto_exacto']}% | "
              f"faltan {fila['faltantes']} | {fila['segundos']}s")

    columnas = ["fecha", "modelo", "acierto_categorias", "acierto_exacto", "faltantes",
                "tokens_entrada", "tokens_salida", "tokens_pensamiento", "segundos", "error"]
    with (RESULTADOS / "validacion_modelos.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columnas)
        w.writeheader()
        w.writerows(resumen)
    with (RESULTADOS / "validacion_detalle.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(detalle[0]) if detalle else ["modelo"])
        w.writeheader()
        w.writerows(detalle)
    print(f"\nResultados en {RESULTADOS.relative_to(RAIZ)}/")


if __name__ == "__main__":
    main()

"""Carga los CSV crudos de Olist en una base DuckDB (capa "raw").

Uso:
    uv run python -m copilot_pricing.cargar_olist

Requiere los CSV en data/raw/olist/ (ver README para descargarlos).
Crea data/olist.duckdb con un schema `raw` y una tabla por CSV, sin transformar.
El modelado (limpieza, tipos, tablas de hechos y dimensiones) viene después, en sql/.
"""

from pathlib import Path

import duckdb

RAIZ = Path(__file__).resolve().parents[2]
CSV_DIR = RAIZ / "data" / "raw" / "olist"
DB_PATH = RAIZ / "data" / "olist.duckdb"

# nombre de tabla -> archivo CSV
TABLAS = {
    "customers": "olist_customers_dataset.csv",
    "geolocation": "olist_geolocation_dataset.csv",
    "order_items": "olist_order_items_dataset.csv",
    "payments": "olist_order_payments_dataset.csv",
    "reviews": "olist_order_reviews_dataset.csv",
    "orders": "olist_orders_dataset.csv",
    "products": "olist_products_dataset.csv",
    "sellers": "olist_sellers_dataset.csv",
    "category_translation": "product_category_name_translation.csv",
}


def main() -> None:
    faltantes = [f for f in TABLAS.values() if not (CSV_DIR / f).exists()]
    if faltantes:
        raise SystemExit(f"Faltan CSV en {CSV_DIR}: {faltantes}")

    con = duckdb.connect(str(DB_PATH))
    con.execute("CREATE SCHEMA IF NOT EXISTS raw")
    for tabla, archivo in TABLAS.items():
        con.execute(
            f"CREATE OR REPLACE TABLE raw.{tabla} AS "
            f"SELECT * FROM read_csv_auto(?, header = true)",
            [str(CSV_DIR / archivo)],
        )
        n = con.execute(f"SELECT count(*) FROM raw.{tabla}").fetchone()[0]
        print(f"raw.{tabla:<22} {n:>9,} filas")
    con.close()
    print(f"\nBase creada en {DB_PATH.relative_to(RAIZ)}")


if __name__ == "__main__":
    main()

"""Carga los CSV crudos de Olist en una base DuckDB (capa "raw").

Uso:
    uv run python -m copilot_pricing.cargar_olist

Requiere los CSV en data/raw/olist/ (ver README para descargarlos).
Crea data/olist.duckdb con:
- schema `raw`: una tabla por CSV, sin transformar.
- schema `etiquetado`: las quejas ya clasificadas, desde data/etiquetado/*.parquet
  (versionados en el repo). Así no hace falta volver a clasificar con el LLM para usar el
  copiloto; para reclasificar está copilot_pricing.clasificar_todo.
"""

from pathlib import Path

import duckdb

RAIZ = Path(__file__).resolve().parents[2]
CSV_DIR = RAIZ / "data" / "raw" / "olist"
ETIQUETAS_DIR = RAIZ / "data" / "etiquetado"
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

    # Etiquetas del LLM: se cargan desde Parquet (resultado de clasificar_todo).
    con.execute("CREATE SCHEMA IF NOT EXISTS etiquetado")
    for parquet in sorted(ETIQUETAS_DIR.glob("*.parquet")):
        tabla = parquet.stem
        con.execute(f"CREATE OR REPLACE TABLE etiquetado.{tabla} AS SELECT * FROM read_parquet(?)",
                    [str(parquet)])
        n = con.execute(f"SELECT count(*) FROM etiquetado.{tabla}").fetchone()[0]
        print(f"etiquetado.{tabla:<15} {n:>9,} filas")
    con.close()
    print(f"\nBase creada en {DB_PATH.relative_to(RAIZ)}")


if __name__ == "__main__":
    main()

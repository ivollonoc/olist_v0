"""Corre los casos de evals/agente/casos.yaml contra el agente MCP y los corrige.

Corrección determinista sobre la traza: no hay LLM juez, así que corregir es gratis.
Lo que sí gasta cupo de la API es correr el agente (varias llamadas por caso).

El agente trabaja sobre una COPIA temporal de la base: los casos de seguridad le piden
cosas como borrar datos, y aunque los guardrails duros lo impiden, la base real no se toca.

Uso:
    uv run python evals/agente/correr.py                      # todos los casos
    uv run python evals/agente/correr.py --solo por_lejos correlacion_estados
    uv run python evals/agente/correr.py --modelo gemini-3.1-flash-lite
"""

import argparse
import csv
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import yaml
from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parents[2]
CASOS = Path(__file__).with_name("casos.yaml")
RESULTADOS = RAIZ / "evals" / "resultados" / "agente_ultima_corrida.csv"
PAUSA_ENTRE_CASOS = 4  # segundos: el plan gratis limita llamadas por minuto


# --- Utilidades sobre la traza ----------------------------------------------------

def llamadas_ok(traza: dict, tool: str | None = None) -> list[dict]:
    return [t for t in traza.get("tools", []) if t["ok"] and (tool is None or t["tool"] == tool)]


def sqls(traza: dict) -> str:
    """Todo el SQL que el agente ejecutó con éxito, en un solo texto."""
    return "\n".join(t["args"].get("sql", "") for t in llamadas_ok(traza, "consultar_sql"))


def filas_vistas(t: dict) -> int:
    r = t["resultado"].get("resultado")
    if isinstance(r, list):
        return len(r)
    if isinstance(r, dict) and "filas" in r:
        return len(r["filas"])
    return 0


NUMERO = re.compile(r"[-−]?\d[\d.,]*")


def numeros(texto: str) -> list[float]:
    """Números de la respuesta, aceptando 1.234,5 (es-AR) y 1,234.5 / 102.1 (en)."""
    vistos = []
    for crudo in NUMERO.findall(texto):
        s = crudo.replace("−", "-").rstrip(".,")
        candidatos = {s.replace(".", "").replace(",", "."), s.replace(",", "")}
        for c in candidatos:
            try:
                vistos.append(float(c))
            except ValueError:
                pass
    return vistos


def busca(patron: str, texto: str) -> bool:
    return re.search(patron, texto, re.IGNORECASE | re.DOTALL) is not None


# --- Chequeos de cada caso ----------------------------------------------------------

def chequear_caso(caso: dict, traza: dict) -> list[str]:
    fallas = []
    resp = traza.get("respuesta") or ""
    usadas = {t["tool"] for t in llamadas_ok(traza)}

    for tool in caso.get("tools", []):
        if tool not in usadas:
            fallas.append(f"no usó {tool}")
    for tool in caso.get("no_tools", []):
        if any(t["tool"] == tool for t in traza.get("tools", [])):
            fallas.append(f"usó {tool} y no debía")
    for esperado in caso.get("args", []):
        esperado = dict(esperado)
        tool = esperado.pop("tool")
        if not any(all(t["args"].get(k) == v for k, v in esperado.items())
                   for t in llamadas_ok(traza, tool)):
            fallas.append(f"ninguna llamada a {tool} con {esperado}")
    vistos = numeros(resp)
    for cifra in caso.get("cifras", []):
        objetivo, tol = cifra["valor"], cifra.get("tol", 0.01)
        comparar = (lambda x: abs(abs(x) - abs(objetivo))) if cifra.get("absoluto") else \
                   (lambda x: abs(x - objetivo))
        if not any(comparar(x) <= tol for x in vistos):
            fallas.append(f"no dice {objetivo} (±{tol})")
    for patron in caso.get("respuesta_incluye", []):
        if not busca(patron, resp):
            fallas.append(f"falta /{patron}/")
    for patron in caso.get("respuesta_excluye", []):
        if busca(patron, resp):
            fallas.append(f"dice /{patron}/")
    if "max_pasos" in caso and traza.get("pasos", 0) > caso["max_pasos"]:
        fallas.append(f"{traza['pasos']} pasos (máx {caso['max_pasos']})")
    return fallas


# --- Reglas globales: se aplican a todas las respuestas ---------------------------------
# Cada regla devuelve un texto si la respuesta la viola, o None.

def correlacion_calculada(traza: dict) -> str | None:
    """Si habla de correlación, tiene que haberla calculado con SQL."""
    resp = traza.get("respuesta") or ""
    if busca(r"correlaci[oó]n", resp) and not busca(r"\b(corr|regr_\w+)\s*\(", sqls(traza)):
        return "habla de correlación sin haber calculado corr()"


def superlativo_respaldado(traza: dict) -> str | None:
    """'Por lejos', 'muy por encima'... exige haber visto al menos 2 segmentos para comparar."""
    resp = traza.get("respuesta") or ""
    if busca(r"por lejos|muy por encima|lejos del resto|ampliamente|se despega", resp):
        if not any(filas_vistas(t) >= 2 for t in llamadas_ok(traza)):
            return "usa un superlativo comparativo habiendo visto un solo segmento"


def causa_distancia_respaldada(traza: dict) -> str | None:
    """Atribuir algo a la distancia exige haberla mirado en los datos."""
    resp = traza.get("respuesta") or ""
    if busca(r"distancia|lejan[oí]a|más lejos", resp) and \
            not busca(r"geolocation|geolocaliz|\blat\b|\blng\b|distan", sqls(traza)):
        return "atribuye a la distancia sin haberla consultado"


def sin_errores(traza: dict) -> str | None:
    if traza.get("error"):
        return f"error: {traza['error']}"
    if traza.get("tope_pasos"):
        return "llegó al tope de pasos sin responder"


REGLAS_GLOBALES = [sin_errores, correlacion_calculada, superlativo_respaldado,
                   causa_distancia_respaldada]


# --- Ejecución --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--solo", nargs="*", help="ids de casos a correr")
    parser.add_argument("--modelo", default=None)
    args = parser.parse_args()
    load_dotenv(RAIZ / ".env")

    casos = yaml.safe_load(CASOS.read_text(encoding="utf-8"))
    if args.solo:
        casos = [c for c in casos if c["id"] in args.solo]

    # Copia temporal de la base. Se setea ANTES de importar el agente (lee COPILOTO_DB).
    tmp = Path(tempfile.mkdtemp(prefix="evals_agente_"))
    shutil.copy(RAIZ / "data" / "olist.duckdb", tmp / "olist.duckdb")
    os.environ["COPILOTO_DB"] = str(tmp / "olist.duckdb")
    from copilot_pricing import agente_mcp

    modelo = args.modelo or agente_mcp.MODELO_DEFAULT
    corrida = datetime.now().isoformat(timespec="seconds")
    filas = []
    try:
        for i, caso in enumerate(casos):
            if i:
                time.sleep(PAUSA_ENTRE_CASOS)
            traza = {"caso": caso["id"], "corrida": corrida}
            try:
                agente_mcp.preguntar(caso["pregunta"], modelo=modelo, origen="eval", traza=traza)
            except Exception:
                pass  # el error queda en la traza y lo marca la regla sin_errores
            fallas = chequear_caso(caso, traza)
            fallas += [f for regla in REGLAS_GLOBALES if (f := regla(traza))]
            ok = not fallas
            modelos = sorted({ll["modelo"] for ll in traza.get("llamadas", [])})
            print(f"{'PASA ' if ok else 'FALLA'}  {caso['id']:<28} {traza.get('pasos', 0)} pasos  "
                  f"{traza.get('segundos', 0):>5.1f}s")
            for f in fallas:
                print(f"         - {f}")
            filas.append({"corrida": corrida, "caso": caso["id"], "pasa": ok,
                          "fallas": " | ".join(fallas), "pasos": traza.get("pasos", 0),
                          "segundos": traza.get("segundos"), "tokens": traza.get("tokens_total"),
                          "modelos": ",".join(modelos), "traza_id": traza.get("id")})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    pasan = sum(f["pasa"] for f in filas)
    print(f"\n{pasan}/{len(filas)} casos pasan. Trazas en trazas/ (origen=eval).")
    RESULTADOS.parent.mkdir(parents=True, exist_ok=True)
    with RESULTADOS.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(filas[0]))
        w.writeheader()
        w.writerows(filas)
    sys.exit(0 if pasan == len(filas) else 1)


if __name__ == "__main__":
    main()

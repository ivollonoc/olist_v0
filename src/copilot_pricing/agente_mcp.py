"""Agente cliente MCP: Gemini + las tools que expone el servidor MCP (mcp_server/servidor.py).

Mismo loop que 01_tool_use/agente_minimo.py, con dos cambios:
1. Las tools NO están en este archivo: se DESCUBREN preguntándole al servidor (list_tools),
   y sus declaraciones llegan hechas (JSON Schema generado por el servidor).
2. Ejecutar una tool = pedírsela al servidor (call_tool), no llamar a una función local.

Uso:
    uv run python -m copilot_pricing.agente_mcp "¿En qué estados hay más quejas de logística?"
    uv run python -m copilot_pricing.agente_mcp          # modo chat
"""

import argparse
import asyncio
import json
import os
import time
import uuid
from datetime import datetime

from dotenv import load_dotenv
from google import genai
from google.genai import types
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from copilot_pricing.herramientas import RAIZ

MODELO_DEFAULT = "gemini-3.5-flash-lite"
MODELOS_RESPALDO = ["gemini-3.1-flash-lite", "gemini-3.8-flash"]
MAX_PASOS = 8

# Cómo lanzar el servidor: el cliente lo arranca como subproceso y le habla por stdin/stdout.
# El subproceso solo hereda unas pocas variables de entorno (PATH, HOME...): las que el
# servidor necesite hay que pasarlas a mano. COPILOTO_DB elige la base (evals usan una copia).
def servidor() -> StdioServerParameters:
    env = {"COPILOTO_DB": os.environ["COPILOTO_DB"]} if os.environ.get("COPILOTO_DB") else None
    return StdioServerParameters(command="uv", args=["run", "python", "mcp_server/servidor.py"],
                                 cwd=str(RAIZ), env=env)

INSTRUCCIONES = """Sos un copiloto de experiencia del cliente para un marketplace brasileño (datos Olist 2016-2018).
Respondés en castellano rioplatense, breve y con números concretos.
- Usá las tools para obtener datos: nunca inventes cifras.
- Preferí metricas_quejas y ejemplos_quejas. Si no alcanzan, usá describir_esquema y después
  consultar_sql. Si el SQL da error, leé el mensaje, corregí y reintentá.
- No afirmes correlaciones ni tendencias que no hayas calculado con una tool (con
  consultar_sql podés usar corr(), regr_slope(), etc.). Si el usuario trae una hipótesis,
  mostrá también los datos que la contradicen, no solo los que la apoyan.
- Distinguí lo que sale de los datos de lo que es conocimiento general tuyo (aclaralo).
- Si citás comentarios, traducilos al castellano.
- Si la pregunta no se puede responder con los datos disponibles, decilo.
"""


# --- Traducción entre MCP y Gemini ----------------------------------------------

def declaracion_gemini(tool) -> types.FunctionDeclaration:
    """Una tool de MCP -> la 'ficha' que entiende Gemini. El JSON Schema ya viene hecho."""
    return types.FunctionDeclaration(
        name=tool.name, description=tool.description, parameters_json_schema=tool.input_schema
    )


def resultado_a_dict(resultado) -> dict:
    """La respuesta de call_tool (formato MCP) -> un dict para devolverle a Gemini."""
    textos = [c.text for c in resultado.content if getattr(c, "type", "") == "text"]
    if resultado.is_error:
        return {"error": " ".join(textos)}
    if resultado.structured_content is not None:
        datos = resultado.structured_content
        return {"resultado": datos.get("result", datos)}
    try:
        datos = [json.loads(t) for t in textos]
        return {"resultado": datos[0] if len(datos) == 1 else datos}
    except json.JSONDecodeError:
        return {"resultado": " ".join(textos)}


# --- Llamada al modelo con respaldo ante saturación ------------------------------

SATURADO_SEGUNDOS = 120
_saturados: dict[str, float] = {}


def llamar_modelo(cliente, modelo, historial, config, rondas: int = 2, intentos: list | None = None):
    """Llama al modelo; si da 503 prueba con los de respaldo. Anota cada intento en `intentos`."""
    candidatos = [modelo] + [m for m in MODELOS_RESPALDO if m != modelo]
    for ronda in range(rondas):
        ahora = time.time()
        disponibles = [m for m in candidatos
                       if ahora - _saturados.get(m, 0) > SATURADO_SEGUNDOS] or candidatos
        for m in disponibles:
            t0 = time.perf_counter()
            try:
                respuesta = cliente.models.generate_content(model=m, contents=historial, config=config)
            except genai.errors.ServerError as e:
                _saturados[m] = time.time()
                if intentos is not None:
                    intentos.append({"modelo": m, "ok": False, "error": str(e)[:200],
                                     "segundos": round(time.perf_counter() - t0, 2)})
                continue
            if intentos is not None:
                intentos.append({"modelo": m, "ok": True,
                                 "segundos": round(time.perf_counter() - t0, 2)})
            return respuesta
        if ronda < rondas - 1:
            time.sleep(5)
    raise RuntimeError("Todos los modelos están saturados: probá en unos minutos.")


# --- Trazas: una línea JSON por pregunta en trazas/AAAA-MM-DD.jsonl ----------------

DIR_TRAZAS = RAIZ / "trazas"


def tokens(respuesta) -> dict:
    u = respuesta.usage_metadata
    if u is None:
        return {}
    return {"entrada": u.prompt_token_count or 0, "salida": u.candidates_token_count or 0,
            "pensamiento": u.thoughts_token_count or 0, "total": u.total_token_count or 0}


def guardar_traza(traza: dict) -> None:
    DIR_TRAZAS.mkdir(exist_ok=True)
    archivo = DIR_TRAZAS / f"{traza['inicio'][:10]}.jsonl"
    with archivo.open("a", encoding="utf-8") as f:
        f.write(json.dumps(traza, ensure_ascii=False, default=str) + "\n")


# --- El loop del agente -----------------------------------------------------------

async def preguntar_async(pregunta: str, historial: list, modelo: str = MODELO_DEFAULT,
                          pasos: list | None = None, verbose: bool = False,
                          origen: str = "cli", traza: dict | None = None,
                          guardar: bool = True) -> str:
    """Corre el loop y deja registro en `traza` (dict que se completa) y en trazas/*.jsonl."""
    traza = traza if traza is not None else {}
    traza.update({
        "id": uuid.uuid4().hex[:12], "inicio": datetime.now().isoformat(timespec="seconds"),
        "origen": origen, "modelo_pedido": modelo, "pregunta": pregunta,
        "turno": sum(1 for c in historial if c.role == "user" and c.parts and c.parts[0].text),
        "llamadas": [], "tools": [], "respuesta": None, "error": None, "tope_pasos": False,
    })
    t0 = time.perf_counter()
    try:
        respuesta = await _loop(pregunta, historial, modelo, pasos, verbose, traza)
        traza["respuesta"] = respuesta
        return respuesta
    except Exception as e:
        traza["error"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        traza["segundos"] = round(time.perf_counter() - t0, 2)
        traza["pasos"] = max((ll["paso"] for ll in traza["llamadas"]), default=0)
        traza["tokens_total"] = sum(ll.get("tokens", {}).get("total", 0) for ll in traza["llamadas"])
        if guardar:
            guardar_traza(traza)


async def _loop(pregunta, historial, modelo, pasos, verbose, traza) -> str:
    async with Client(servidor()) as mcp:
        # 1. Descubrir las tools del servidor (antes estaban escritas en este archivo).
        tools_mcp = (await mcp.list_tools()).tools
        config = types.GenerateContentConfig(
            system_instruction=INSTRUCCIONES,
            tools=[types.Tool(function_declarations=[declaracion_gemini(t) for t in tools_mcp])],
            temperature=0,
            thinking_config=types.ThinkingConfig(thinking_level="low"),
        )
        gemini = genai.Client()
        historial.append(types.Content(role="user", parts=[types.Part(text=pregunta)]))

        for paso in range(1, MAX_PASOS + 1):
            # generate_content es bloqueante: lo corremos en un hilo para no trabar el loop async.
            intentos: list = []
            respuesta = await asyncio.to_thread(llamar_modelo, gemini, modelo, historial, config,
                                                intentos=intentos)
            traza["llamadas"].append({"paso": paso, "intentos": intentos,
                                      "modelo": intentos[-1]["modelo"], "tokens": tokens(respuesta)})
            historial.append(respuesta.candidates[0].content)
            pedidos = respuesta.function_calls or []
            if not pedidos:
                return respuesta.text

            partes = []
            for fc in pedidos:
                args = dict(fc.args or {})
                # 2. Ejecutar = pedírselo al servidor MCP.
                t_tool = time.perf_counter()
                resultado = resultado_a_dict(await mcp.call_tool(fc.name, args))
                traza["tools"].append({"paso": paso, "tool": fc.name, "args": args,
                                       "ok": "error" not in resultado,
                                       "segundos": round(time.perf_counter() - t_tool, 3),
                                       "resultado": resultado})
                if pasos is not None:
                    pasos.append({"paso": paso, "tool": fc.name, "args": args, "resultado": resultado})
                if verbose:
                    estado = "ERROR" if "error" in resultado else "ok"
                    print(f"  [paso {paso}] {fc.name}({json.dumps(args, ensure_ascii=False)}) -> {estado}")
                partes.append(types.Part.from_function_response(
                    name=fc.name, response=json.loads(json.dumps(resultado, default=str))))
            historial.append(types.Content(role="user", parts=partes))

    traza["tope_pasos"] = True
    return "No llegué a una respuesta en el máximo de pasos permitido."


def preguntar(pregunta: str, historial: list | None = None, modelo: str = MODELO_DEFAULT,
              pasos: list | None = None, verbose: bool = False, origen: str = "cli",
              traza: dict | None = None, guardar: bool = True) -> str:
    """Versión sincrónica (para la app y la terminal)."""
    return asyncio.run(preguntar_async(pregunta, historial if historial is not None else [],
                                       modelo=modelo, pasos=pasos, verbose=verbose,
                                       origen=origen, traza=traza, guardar=guardar))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pregunta", nargs="?", help="Si la omitís, entra en modo chat.")
    parser.add_argument("--modelo", default=MODELO_DEFAULT)
    args = parser.parse_args()
    load_dotenv(RAIZ / ".env")

    if args.pregunta:
        print("\n" + preguntar(args.pregunta, modelo=args.modelo, verbose=True))
        return
    historial: list = []
    print("Copiloto (cliente MCP). 'salir' para terminar, 'nuevo' para empezar de cero.\n")
    while True:
        try:
            pregunta = input("vos> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if pregunta.lower() in ("salir", "exit", "quit"):
            break
        if pregunta.lower() == "nuevo":
            historial = []
            continue
        if pregunta:
            print("\ncopiloto> " + preguntar(pregunta, historial, args.modelo, verbose=True) + "\n")


if __name__ == "__main__":
    main()

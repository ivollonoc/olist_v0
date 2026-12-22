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
import atexit
import json
import os
import threading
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
# 3.8-flash salió del respaldo: en las trazas tardó ~62 s por llamada.
MODELOS_RESPALDO = ["gemini-3.1-flash-lite"]
# Tope por llamada al modelo. Medido en las trazas (solo llamadas OK): p75 de 6 s en
# 3.5-flash-lite y 8 s en 3.1-flash-lite, máximo 12 s. 15 s no corta llamadas normales.
TIMEOUT_MODELO_SEGUNDOS = 15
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
- Preferí metricas_quejas y ejemplos_quejas. Si no alcanzan, usá consultar_sql: su descripción
  trae las tablas y columnas exactas. Si el SQL da error, leé el mensaje, corregí y reintentá.
- No afirmes correlaciones ni tendencias que no hayas calculado con una tool (con
  consultar_sql podés usar corr(), regr_slope(), etc.). Una correlación baja no alcanza para
  descartar una relación: con variables continuas (flete, precio, días) compará también la
  tasa por tramos, por ejemplo cuartiles con ntile(4). Si el usuario trae una hipótesis,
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


def _clases_timeout() -> tuple:
    """google-genai usa httpx o su fork httpx2 según la versión: atrapamos el timeout de
    la que esté instalada."""
    clases = []
    for nombre in ("httpx", "httpx2"):
        try:
            clases.append(__import__(nombre).TimeoutException)
        except ImportError:
            pass
    return tuple(clases)


TIMEOUTS = _clases_timeout()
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
            except (genai.errors.ServerError, *TIMEOUTS) as e:
                # 503 (saturado) o tardó más que el tope: lo salteamos un rato y probamos otro.
                _saturados[m] = time.time()
                if intentos is not None:
                    error = "timeout" if isinstance(e, TIMEOUTS) else str(e)[:200]
                    intentos.append({"modelo": m, "ok": False, "error": error,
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
                          guardar: bool = True, conexion: "SesionMCP | None" = None) -> str:
    """Corre el loop y deja registro en `traza` (dict que se completa) y en trazas/*.jsonl.
    Con `conexion` reusa un servidor MCP ya abierto; sin ella abre uno solo para esta pregunta."""
    traza = traza if traza is not None else {}
    traza.update({
        "id": uuid.uuid4().hex[:12], "inicio": datetime.now().isoformat(timespec="seconds"),
        "origen": origen, "modelo_pedido": modelo, "pregunta": pregunta,
        "turno": sum(1 for c in historial if c.role == "user" and c.parts and c.parts[0].text),
        "conexion": "sesion" if conexion is not None else "por_pregunta",
        "llamadas": [], "tools": [], "respuesta": None, "error": None, "tope_pasos": False,
    })
    t0 = time.perf_counter()
    try:
        if conexion is not None:
            respuesta = await _loop(conexion.mcp, conexion.tools, pregunta, historial, modelo,
                                    pasos, verbose, traza)
        else:
            async with Client(servidor()) as mcp:
                tools_mcp = (await mcp.list_tools()).tools
                respuesta = await _loop(mcp, tools_mcp, pregunta, historial, modelo,
                                        pasos, verbose, traza)
        traza["respuesta"] = respuesta
        return respuesta
    except Exception as e:
        # El cliente MCP envuelve los errores en ExceptionGroup: guardamos el de adentro.
        while isinstance(e, BaseExceptionGroup) and e.exceptions:
            e = e.exceptions[0]
        traza["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        raise e from None
    finally:
        traza["segundos"] = round(time.perf_counter() - t0, 2)
        traza["pasos"] = max((ll["paso"] for ll in traza["llamadas"]), default=0)
        traza["tokens_total"] = sum(ll.get("tokens", {}).get("total", 0) for ll in traza["llamadas"])
        if guardar:
            guardar_traza(traza)


async def _loop(mcp, tools_mcp, pregunta, historial, modelo, pasos, verbose, traza) -> str:
    """El loop de tool use: modelo -> tools en el servidor MCP -> modelo, hasta responder."""
    config = types.GenerateContentConfig(
        system_instruction=INSTRUCCIONES,
        tools=[types.Tool(function_declarations=[declaracion_gemini(t) for t in tools_mcp])],
        temperature=0,
        thinking_config=types.ThinkingConfig(thinking_level="low"),
    )
    gemini = genai.Client(http_options=types.HttpOptions(timeout=TIMEOUT_MODELO_SEGUNDOS * 1000))
    historial.append(types.Content(role="user", parts=[types.Part(text=pregunta)]))
    fallidas: set = set()  # llamadas (tool, args) que ya dieron error en esta pregunta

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
            clave = (fc.name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            t_tool = time.perf_counter()
            if clave in fallidas:
                # Guardrail duro: repetir exactamente una llamada que ya falló es un paso
                # perdido. No la mandamos al servidor y le pedimos que la cambie.
                resultado = {"error": "Esta llamada es idéntica a una que ya falló. "
                                      "Leé el error anterior y cambiá la consulta."}
            else:
                # 2. Ejecutar = pedírselo al servidor MCP.
                resultado = resultado_a_dict(await mcp.call_tool(fc.name, args))
            if "error" in resultado:
                fallidas.add(clave)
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


# --- Una conexión MCP por sesión ------------------------------------------------------
# Abrir el servidor (lanzar el subproceso, saludarse, pedir las tools) cuesta ~1 s.
# SesionMCP lo hace UNA vez y lo reusa en cada pregunta.
#
# Detalle técnico: el cliente MCP es asíncrono y su conexión tiene que abrirse y cerrarse
# desde la misma tarea. Por eso vive en un hilo propio con su event loop: una tarea
# "guardiana" abre la conexión y espera hasta que pidan cerrarla, y cada pregunta se manda
# a ese loop con run_coroutine_threadsafe. Así sirve desde código sincrónico (Streamlit).

class SesionMCP:
    def __init__(self) -> None:
        self.mcp = None
        self.tools: list = []
        self._loop = asyncio.new_event_loop()
        self._hilo = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._hilo.start()
        self._lista = threading.Event()
        self._error: Exception | None = None
        self._guardiana = asyncio.run_coroutine_threadsafe(self._mantener_abierta(), self._loop)
        self._lista.wait(timeout=30)
        if self._error or self.mcp is None:
            self.cerrar()
            raise RuntimeError(f"No pude abrir el servidor MCP: {self._error}")
        atexit.register(self.cerrar)

    async def _mantener_abierta(self) -> None:
        self._cerrar_ya = asyncio.Event()
        try:
            async with Client(servidor()) as mcp:
                self.mcp, self.tools = mcp, (await mcp.list_tools()).tools
                self._lista.set()
                await self._cerrar_ya.wait()
        except Exception as e:
            self._error = e
        finally:
            self.mcp = None
            self._lista.set()

    @property
    def viva(self) -> bool:
        return self.mcp is not None and not self._guardiana.done()

    def preguntar(self, pregunta: str, historial: list | None = None, **kwargs) -> str:
        if not self.viva:
            raise RuntimeError("La conexión con el servidor MCP se cerró.")
        coro = preguntar_async(pregunta, historial if historial is not None else [],
                               conexion=self, **kwargs)
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def cerrar(self) -> None:
        if not self._loop.is_running():
            return
        if getattr(self, "_cerrar_ya", None) is not None:
            self._loop.call_soon_threadsafe(self._cerrar_ya.set)
            try:
                self._guardiana.result(timeout=5)
            except Exception:
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)


def preguntar(pregunta: str, historial: list | None = None, modelo: str = MODELO_DEFAULT,
              pasos: list | None = None, verbose: bool = False, origen: str = "cli",
              traza: dict | None = None, guardar: bool = True) -> str:
    """Versión sincrónica que abre el servidor solo para esta pregunta (evals, una pregunta
    suelta). Para una conversación conviene SesionMCP."""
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
    sesion = SesionMCP()  # un solo servidor MCP para toda la charla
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
            respuesta = sesion.preguntar(pregunta, historial, modelo=args.modelo, verbose=True)
            print("\ncopiloto> " + respuesta + "\n")
    sesion.cerrar()


if __name__ == "__main__":
    main()

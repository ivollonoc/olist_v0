"""Servidor MCP del copiloto de quejas.

Expone las tools de copilot_pricing.herramientas (y la taxonomía de quejas como resource)
con el protocolo estándar MCP, para que cualquier cliente las use: nuestro agente con
Gemini, Claude Desktop, Claude Code, MCP Inspector, etc.

Correrlo (stdio: lo lanza el cliente como subproceso, no queda "escuchando" solo):
    uv run python mcp_server/servidor.py

Probarlo a mano con MCP Inspector (abre una página web local):
    npx @modelcontextprotocol/inspector uv run python mcp_server/servidor.py
"""

import functools

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from copilot_pricing import herramientas as h

servidor = MCPServer(
    name="quejas-olist",
    log_level="CRITICAL",  # los errores de las tools ya le llegan al cliente; no ensuciar la terminal
    instructions=(
        "Datos de quejas de clientes de Olist (marketplace brasileño, 2016-2018). "
        "Las reseñas negativas están clasificadas por tipo de queja (ver resource "
        "taxonomia://quejas). Preferí metricas_quejas y ejemplos_quejas; usá "
        "consultar_sql (su descripción trae el esquema) solo para lo que esas no cubren o "
        "para calcular."
    ),
)

def con_errores_legibles(funcion):
    """Si la tool falla, el modelo recibe el mensaje real (ej. 'la columna X no existe')
    en vez de un genérico 'Error executing tool': así puede corregirse y reintentar."""
    @functools.wraps(funcion)
    def envoltura(*args, **kwargs):
        try:
            return funcion(*args, **kwargs)
        except Exception as e:
            raise ToolError(f"{type(e).__name__}: {e}") from e
    return envoltura


# Registrar una función como tool: el SDK arma el JSON Schema a partir de los tipos
# y la descripción a partir del docstring. Es lo que antes escribíamos a mano.
for funcion in (h.metricas_quejas, h.ejemplos_quejas, h.describir_esquema):
    servidor.tool()(con_errores_legibles(funcion))

# consultar_sql lleva el esquema en su descripción, generado desde la base al arrancar:
# si la base cambia, la descripción se actualiza sola.
servidor.tool(description=f"{h.consultar_sql.__doc__.strip()}\n\nTablas y columnas:\n"
                          f"{h.esquema_compacto()}")(con_errores_legibles(h.consultar_sql))


@servidor.resource("taxonomia://quejas", name="taxonomia_quejas", mime_type="text/markdown",
                   description="Definición de las categorías y subtipos de queja.")
def taxonomia() -> str:
    return (h.RAIZ / "docs" / "taxonomia_quejas.md").read_text(encoding="utf-8")


if __name__ == "__main__":
    servidor.run()

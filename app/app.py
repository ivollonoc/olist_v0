"""App de chat del copiloto de quejas (Streamlit).

Uso:
    uv run streamlit run app/app.py

Es solo una interfaz: toda la lógica (tools, declaraciones, loop) vive en
01_tool_use/agente_minimo.py. La app guarda la conversación y muestra, debajo de
cada respuesta, qué tools usó el agente y qué datos le devolvieron.
"""

import json
import sys
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ / "01_tool_use"))  # la carpeta empieza con número: no es un paquete

import agente_minimo as agente  # noqa: E402

load_dotenv(RAIZ / ".env")

st.set_page_config(page_title="Copiloto de quejas", page_icon="💬", layout="centered")

EJEMPLOS = [
    "¿Qué categoría de producto tiene más quejas por faltan piezas?",
    "¿En qué estados hay más quejas de logística?",
    "¿Qué vendedores tienen más quejas de atención y qué dicen los clientes?",
]

# --- Estado de la sesión: sobrevive entre interacciones del usuario --------------
if "historial" not in st.session_state:
    st.session_state.historial = []  # lo que ve el modelo (incluye pedidos y resultados de tools)
    st.session_state.mensajes = []   # lo que ve el usuario en pantalla


def nueva_conversacion() -> None:
    st.session_state.historial = []
    st.session_state.mensajes = []


# --- Barra lateral -------------------------------------------------------------
with st.sidebar:
    st.header("Copiloto de quejas")
    st.caption("Reseñas negativas de Olist (marketplace brasileño, 2016–2018), "
               "clasificadas por tipo de queja.")
    modelo = st.selectbox("Modelo", [agente.MODELO_DEFAULT] + agente.MODELOS_RESPALDO)
    st.button("Nueva conversación", on_click=nueva_conversacion, use_container_width=True)
    st.divider()
    st.caption("Preguntas de ejemplo")
    ejemplo_elegido = None
    for e in EJEMPLOS:
        if st.button(e, use_container_width=True):
            ejemplo_elegido = e


def mostrar_pasos(pasos: list[dict]) -> None:
    """Panel 'Cómo llegué a esto': cada tool pedida, sus argumentos y lo que devolvió."""
    if not pasos:
        return
    with st.expander(f"Cómo llegué a esto ({len(pasos)} consulta{'s' if len(pasos) > 1 else ''})"):
        for p in pasos:
            st.markdown(f"**Paso {p['paso']}: `{p['tool']}`**")
            st.code(json.dumps(p["args"], ensure_ascii=False, indent=2), language="json")
            if "error" in p["resultado"]:
                st.error(p["resultado"]["error"])
            else:
                filas = p["resultado"]["resultado"]
                st.dataframe(pd.DataFrame(filas), hide_index=True, use_container_width=True)


# --- Conversación ----------------------------------------------------------------
st.title("💬 ¿Por qué se quejan los clientes?")

for m in st.session_state.mensajes:
    with st.chat_message(m["rol"]):
        st.markdown(m["texto"])
        mostrar_pasos(m.get("pasos", []))

pregunta = st.chat_input("Preguntá algo sobre las quejas…") or ejemplo_elegido

if pregunta:
    st.session_state.mensajes.append({"rol": "user", "texto": pregunta})
    with st.chat_message("user"):
        st.markdown(pregunta)

    with st.chat_message("assistant"):
        pasos: list[dict] = []
        with st.spinner("Consultando los datos…"):
            try:
                respuesta = agente.preguntar(pregunta, modelo=modelo, verbose=False,
                                             historial=st.session_state.historial, pasos=pasos)
            except Exception as e:
                respuesta = f"⚠️ No pude responder: {e}"
        st.markdown(respuesta)
        mostrar_pasos(pasos)

    st.session_state.mensajes.append({"rol": "assistant", "texto": respuesta, "pasos": pasos})

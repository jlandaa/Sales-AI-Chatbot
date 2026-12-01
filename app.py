import os
import sqlite3
import time

import pandas as pd
import plotly.express as px
import streamlit as st
from google.cloud import bigquery
from google.oauth2 import service_account

from sql_engine import (
    cargar_historial_db,
    construir_contexto_conversacional,
    construir_prompt_sql,
    es_metrica_monetaria,
    extraer_texto_respuesta_llm,
    formatear_respuesta_texto,
    formatear_valor_kpi,
    guardar_mensaje_db,
    init_history_db,
    limitar_resultados,
    limpiar_historial_db,
    parsear_respuesta_llm,
    tiene_resultados_validos,
    usuario_pidio_grafico,
    validar_datos_para_grafico,
    validar_sql_seguro,
)

MAX_BYTES_BILLED = 100 * 1024 * 1024  # Tope FinOps de 100 MB por consulta en BigQuery

# 1. Configuración de la página (siempre primer comando de Streamlit)
st.set_page_config(page_title="BI Sales Chatbot", page_icon="Logo_jml.png", layout="centered")

st.markdown(
    """
    <style>
        .block-container {
            padding-top: 2rem;
            padding-bottom: 0rem;
        }
    </style>
    """,
    unsafe_allow_html=True,
)


# 2. Historial persistente en SQLite
@st.cache_resource
def get_history_conn() -> sqlite3.Connection:
    return init_history_db("chat_history.db")


conn_history = get_history_conn()


def save_message(role: str, content_obj: object) -> None:
    """Guarda el mensaje en RAM y lo serializa a SQLite."""
    st.session_state.messages.append({"role": role, "content": content_obj})
    guardar_mensaje_db(conn_history, role, content_obj)


# Logo y controles en barra lateral
with st.sidebar:
    st.image("Logo_jml.png", width="stretch")
    st.markdown("---")
    st.markdown("**Desarrollado por JML Analytics**")

    if st.button("🗑️ Limpiar Historial"):
        limpiar_historial_db(conn_history)
        st.session_state.messages = []
        st.rerun()

st.title("🤖 Chatbot de Ventas BI")
st.markdown(
    "Consulta tu reporte de ventas en lenguaje natural. "
    "El modelo generará la consulta SQL y extraerá el dato exacto."
)

if "messages" not in st.session_state:
    st.session_state.messages = cargar_historial_db(conn_history)


# 3. Inicialización híbrida (Cloud: Groq + BigQuery | Local: Ollama + SQLite)
@st.cache_resource
def init_entorno_hibrido():
    from langchain_core.prompts import PromptTemplate

    try:
        from langchain_groq import ChatGroq

        api_key = st.secrets["GROQ_API_KEY"]
        llm = ChatGroq(api_key=api_key, model_name="openai/gpt-oss-20b", temperature=0)

        gcp_credentials = dict(st.secrets["GCP_CREDENTIALS"])
        credentials = service_account.Credentials.from_service_account_info(gcp_credentials)
        db_conn = bigquery.Client(credentials=credentials, project=credentials.project_id)
        entorno_actual = "CLOUD"
    except Exception:
        from langchain_ollama import ChatOllama

        ollama_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
        llm = ChatOllama(model="llama3.2", temperature=0, base_url=ollama_url)
        db_conn = sqlite3.connect(":memory:", check_same_thread=False)
        entorno_actual = "LOCAL"

    template = construir_prompt_sql(entorno_actual)
    prompt_template = PromptTemplate.from_template(template)
    chain = prompt_template | llm
    return chain, db_conn, entorno_actual


@st.cache_data(ttl=3600)
def cargar_preview_bigquery(_bq_client: bigquery.Client) -> pd.DataFrame:
    """Cachea la vista previa de BigQuery por 1 hora para evitar consultas en cada rerun."""
    job_config = bigquery.QueryJobConfig(maximum_bytes_billed=MAX_BYTES_BILLED)
    query_job = _bq_client.query(
        f"SELECT * FROM `{_bq_client.project}.ventas_data.ventas`",
        job_config=job_config,
    )
    return query_job.to_dataframe()


sql_chain, db_conn, entorno = init_entorno_hibrido()


def _resolver_nombres_columnas(resultados: list, columnas: list[str] | None) -> list[str]:
    """Devuelve nombres de columnas válidos o encabezados genéricos si faltan."""
    num_cols = len(resultados[0])
    if columnas and len(columnas) == num_cols:
        return [str(c) for c in columnas]
    return [f"Columna {i + 1}" for i in range(num_cols)]


def _mostrar_tabla_respaldo(resultados: list, cols_df: list[str], aviso: str | None = None) -> None:
    """Renderiza resultados en tabla interactiva como alternativa segura."""
    if aviso:
        st.caption(aviso)
    df_tabla = pd.DataFrame(resultados, columns=cols_df)
    st.dataframe(df_tabla, width="stretch", hide_index=True)


# 4. Renderizador visual reutilizable (chat en vivo e historial)
def mostrar_resultado_visual(
    query_generada: str,
    respuesta_texto: str,
    tipo_grafico: str,
    resultados: list,
    latencia: float,
    entorno_actual: str,
    columnas: list[str] | None = None,
    aviso_visual: str | None = None,
) -> None:
    """Renderiza el SQL, el gráfico o KPI correspondiente y la telemetría."""
    st.code(query_generada, language="sql")

    if "Lo siento" in respuesta_texto:
        st.warning(resultados[0][0] if resultados else respuesta_texto)
    elif (
        respuesta_texto == "No se encontraron resultados para esa consulta."
        or not tiene_resultados_validos(resultados)
    ):
        st.warning("No se encontraron resultados para esa consulta.")
    else:
        st.markdown("**Resultado Analítico:**")
        cols_df = _resolver_nombres_columnas(resultados, columnas)
        num_cols = len(cols_df)

        if tipo_grafico == "metrica" and len(resultados) == 1 and num_cols <= 2:
            if num_cols == 1:
                col_nombre = cols_df[0]
                es_moneda = es_metrica_monetaria(query_generada, col_nombre)
                etiqueta = (
                    "Valor Calculado"
                    if col_nombre.startswith(("f0_", "Columna "))
                    else col_nombre.replace("_", " ")
                )
                st.metric(
                    label=etiqueta,
                    value=formatear_valor_kpi(resultados[0][0], es_moneda=es_moneda),
                )
            else:
                categoria = str(resultados[0][0])
                es_moneda = es_metrica_monetaria(query_generada, cols_df[1])
                st.metric(
                    label=categoria,
                    value=formatear_valor_kpi(resultados[0][1], es_moneda=es_moneda),
                )

        elif tipo_grafico in ("barras", "lineas", "dispersion", "torta", "anillo"):
            if len(resultados) == 1 and num_cols == 2:
                categoria = str(resultados[0][0])
                es_moneda = es_metrica_monetaria(query_generada, cols_df[1])
                st.metric(
                    label=categoria,
                    value=formatear_valor_kpi(resultados[0][1], es_moneda=es_moneda),
                )
            elif len(resultados) == 1 and num_cols == 1:
                es_moneda = es_metrica_monetaria(query_generada, cols_df[0])
                st.metric(
                    label="Valor Calculado",
                    value=formatear_valor_kpi(resultados[0][0], es_moneda=es_moneda),
                )
            elif validar_datos_para_grafico(resultados, tipo_grafico):
                try:
                    df_grafico = pd.DataFrame(resultados, columns=cols_df)
                    if tipo_grafico == "barras":
                        st.bar_chart(df_grafico.set_index(cols_df[0]))
                    elif tipo_grafico == "lineas":
                        st.line_chart(df_grafico.set_index(cols_df[0]))
                    elif tipo_grafico == "dispersion":
                        st.scatter_chart(df_grafico.set_index(cols_df[0]))
                    else:
                        hole = 0.5 if tipo_grafico == "anillo" else 0.0
                        titulo = "Distribución (Anillo)" if hole > 0 else "Distribución de Ventas"
                        fig = px.pie(
                            df_grafico,
                            values=cols_df[1],
                            names=cols_df[0],
                            hole=hole,
                            title=titulo,
                        )
                        st.plotly_chart(fig, width="stretch")
                except Exception:
                    _mostrar_tabla_respaldo(
                        resultados,
                        cols_df,
                        aviso="ℹ️ Se muestra en tabla para garantizar una lectura clara.",
                    )
            else:
                _mostrar_tabla_respaldo(
                    resultados,
                    cols_df,
                    aviso=(
                        "ℹ️ Se muestra en tabla porque las columnas devueltas no son "
                        "compatibles con un gráfico directo."
                    ),
                )

        elif tipo_grafico == "tabla" and (num_cols > 1 or len(resultados) > 1):
            _mostrar_tabla_respaldo(resultados, cols_df, aviso=aviso_visual)
        else:
            st.markdown(respuesta_texto)

        st.caption(f"⚡ Consulta procesada en {latencia} segundos mediante {entorno_actual}")


# 5. Interfaz dinámica según entorno
if entorno == "CLOUD":
    st.success("🟢 Sistema Conectado a Data Warehouse Corporativo (Google BigQuery)")
    datos_cargados = True
    try:
        df_bq = cargar_preview_bigquery(db_conn)
        with st.expander("👁️ Ver tabla de datos alojada en Google Cloud", expanded=False):
            st.dataframe(df_bq, width="stretch", hide_index=True)
    except Exception as exc:
        st.warning(f"No se pudo cargar la vista previa de la tabla: {exc}")
else:
    st.info("🟡 Entorno Local Aislado. Sube tu reporte para procesarlo en memoria.")
    uploaded_file = st.file_uploader("Sube tu archivo de ventas (.csv)", type=["csv"])

    if uploaded_file is not None:
        df = pd.read_csv(uploaded_file)
        df.to_sql("ventas", db_conn, index=False, if_exists="replace")
        datos_cargados = True
        with st.expander("Ver vista previa de los datos locales"):
            st.dataframe(df)
    else:
        datos_cargados = False


# 6. Ejecución conversacional con Guardrail SQL
if datos_cargados:
    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            if isinstance(message["content"], dict):
                d = message["content"]
                mostrar_resultado_visual(
                    d["query"],
                    d["texto"],
                    d["grafico"],
                    d["resultados"],
                    d["latencia"],
                    d["entorno"],
                    columnas=d.get("columnas"),
                    aviso_visual=d.get("aviso_visual"),
                )
            else:
                st.markdown(message["content"])

    if prompt := st.chat_input("Ej: ¿Cuál es el segundo producto más vendido?"):
        historial_contexto = construir_contexto_conversacional(
            st.session_state.messages,
            max_turnos=3,
        )
        save_message("user", prompt)
        with st.chat_message("user"):
            st.markdown(prompt)

        with st.chat_message("assistant"):
            with st.spinner("Analizando en la base de datos..."):
                try:
                    start_time = time.time()
                    respuesta_raw = sql_chain.invoke(
                        {"pregunta": prompt, "historial": historial_contexto}
                    )
                    respuesta_llm = extraer_texto_respuesta_llm(respuesta_raw)
                    if not respuesta_llm:
                        metadata = getattr(respuesta_raw, "response_metadata", {})
                        finish_reason = metadata.get("finish_reason", "desconocido")
                        raise ValueError(
                            "El modelo LLM devolvió una respuesta vacía "
                            f"(finish_reason={finish_reason})."
                        )
                    query_cruda, tipo_grafico = parsear_respuesta_llm(respuesta_llm)
                    query_generada = validar_sql_seguro(query_cruda)

                    if entorno == "CLOUD":
                        job_config = bigquery.QueryJobConfig(
                            default_dataset=f"{db_conn.project}.ventas_data",
                            maximum_bytes_billed=MAX_BYTES_BILLED,
                        )
                        query_job = db_conn.query(query_generada, job_config=job_config)
                        result_iter = query_job.result()
                        columnas = (
                            [field.name for field in result_iter.schema]
                            if result_iter.schema
                            else []
                        )
                        resultados = [list(row.values()) for row in result_iter]
                    else:
                        cursor = db_conn.cursor()
                        cursor.execute(query_generada)
                        columnas = (
                            [desc[0] for desc in cursor.description] if cursor.description else []
                        )
                        resultados = [list(row) for row in cursor.fetchall()]

                    resultados, fue_truncado = limitar_resultados(resultados, max_filas=100)
                    if fue_truncado:
                        st.warning(
                            "⚠️ El volumen de datos es muy alto. Mostrando los primeros "
                            "100 registros para proteger el rendimiento."
                        )

                    respuesta_texto = formatear_respuesta_texto(resultados)
                    latencia = round(time.time() - start_time, 2)

                    aviso_visual = (
                        "ℹ️ Se muestra en tabla para mantener la lectura clara al combinar "
                        "múltiples dimensiones."
                        if tipo_grafico == "tabla" and usuario_pidio_grafico(prompt)
                        else None
                    )

                    mostrar_resultado_visual(
                        query_generada,
                        respuesta_texto,
                        tipo_grafico,
                        resultados,
                        latencia,
                        entorno,
                        columnas=columnas,
                        aviso_visual=aviso_visual,
                    )

                    datos_assistant = {
                        "query": query_generada,
                        "texto": respuesta_texto,
                        "grafico": tipo_grafico,
                        "resultados": resultados,
                        "columnas": columnas,
                        "aviso_visual": aviso_visual,
                        "latencia": latencia,
                        "entorno": entorno,
                    }
                    save_message("assistant", datos_assistant)

                except Exception as exc:
                    error_msg = f"⚠️ Hubo un error de ejecución SQL: {exc}"
                    st.error(error_msg)
                    save_message("assistant", error_msg)
else:
    st.info("👆 Por favor, sube un archivo CSV para habilitar el chat.")

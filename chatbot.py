#!/usr/bin/env python3
import os
import sqlite3

import pandas as pd
from dotenv import load_dotenv
from langchain_core.prompts import PromptTemplate
from langchain_ollama import ChatOllama

from sql_engine import (
    SQLSecurityError,
    construir_contexto_conversacional,
    construir_prompt_sql,
    extraer_texto_respuesta_llm,
    formatear_respuesta_texto,
    limitar_resultados,
    parsear_respuesta_llm,
    validar_sql_seguro,
)


def main() -> None:
    load_dotenv()

    try:
        df = pd.read_csv("ventas.csv")
        conn = sqlite3.connect(":memory:")
        df.to_sql("ventas", conn, index=False, if_exists="replace")
    except Exception as exc:
        print(f"❌ Error al cargar los datos: {exc}")
        return

    ollama_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
    llm = ChatOllama(model="llama3.2", temperature=0, base_url=ollama_url)

    prompt = PromptTemplate.from_template(construir_prompt_sql("LOCAL"))
    sql_chain = prompt | llm
    historial: list[dict] = []

    print("🤖 Chatbot de Ventas BI - Motor Text-to-SQL CLI (Local / SQLite)")
    print("Traduciendo lenguaje natural a SQL con esquema de 4 columnas.")
    print("Escribe 'salir' para terminar.\n")

    try:
        while True:
            pregunta = input("> ¿Qué quieres saber de las ventas? ").strip()
            if pregunta.lower() in ("salir", "exit", "quit"):
                print("👋 ¡Hasta luego!")
                break
            if not pregunta:
                continue

            try:
                historial_contexto = construir_contexto_conversacional(
                    historial,
                    max_turnos=3,
                )
                respuesta_raw = sql_chain.invoke(
                    {"pregunta": pregunta, "historial": historial_contexto}
                )
                respuesta_llm = extraer_texto_respuesta_llm(respuesta_raw)
                if not respuesta_llm:
                    raise ValueError("El modelo LLM devolvió una respuesta vacía.")

                query_cruda, _ = parsear_respuesta_llm(respuesta_llm)
                query_generada = validar_sql_seguro(query_cruda)
                print(f"\n⚙️  [Query Generada]: {query_generada}")

                cursor = conn.cursor()
                cursor.execute(query_generada)
                columnas = (
                    [desc[0] for desc in cursor.description] if cursor.description else []
                )
                resultados = [list(row) for row in cursor.fetchall()]
                resultados, fue_truncado = limitar_resultados(resultados, max_filas=100)

                if fue_truncado:
                    print("⚠️ Mostrando los primeros 100 registros.")

                print("💡 Resultado exacto:")
                print(formatear_respuesta_texto(resultados))
                print("\n")

                historial.append({"role": "user", "content": pregunta})
                historial.append(
                    {
                        "role": "assistant",
                        "content": {
                            "query": query_generada,
                            "resultados": resultados,
                            "columnas": columnas,
                        },
                    }
                )
            except SQLSecurityError as exc:
                print(f"🛡️ Consulta bloqueada por seguridad: {exc}\n")
            except Exception as exc:
                print(f"⚠️ Hubo un error procesando la consulta SQL: {exc}\n")
    finally:
        conn.close()


if __name__ == "__main__":
    main()

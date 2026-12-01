import json
import math
import re
import sqlite3
from decimal import Decimal

VALID_CHART_TYPES = {
    "metrica",
    "barras",
    "lineas",
    "dispersion",
    "tabla",
    "torta",
    "anillo",
    "texto",
}

FORBIDDEN_SQL_KEYWORDS = (
    "DROP",
    "DELETE",
    "UPDATE",
    "INSERT",
    "ALTER",
    "TRUNCATE",
    "CREATE",
    r"REPLACE\s+INTO",
    "MERGE",
    "GRANT",
    "REVOKE",
    "ATTACH",
    "DETACH",
    "PRAGMA",
    "EXEC",
    "EXECUTE",
    "CALL",
)

FORBIDDEN_SQL_PATTERN = re.compile(
    rf"\b({'|'.join(FORBIDDEN_SQL_KEYWORDS)})\b",
    re.IGNORECASE,
)

STRING_LITERAL_PATTERN = re.compile(r"'(?:\\.|''|[^'\\])*'|\"(?:\\.|\"\"|[^\"\\])*\"")

CURRENCY_HINT_PATTERN = re.compile(
    r"(precio|factur|ingreso|monto|importe|plata|dinero|pesos|usd|venta_total)",
    re.IGNORECASE,
)
NON_CURRENCY_HINT_PATTERN = re.compile(
    r"(porcent|pct|ratio|tasa|unidad|cant|count|fecha|mes|semana|anio|año)",
    re.IGNORECASE,
)

CHART_REQUEST_PATTERN = re.compile(
    r"\b(gr[aá]fic\w*|barras?|torta|pastel|anillo|dona|"
    r"dispersi[oó]n|scatter|histograma|chart)\b|\ben\s+l[ií]neas?\b",
    re.IGNORECASE,
)


def usuario_pidio_grafico(pregunta: str) -> bool:
    """Detecta si la pregunta del usuario solicita explícitamente un gráfico."""
    return bool(CHART_REQUEST_PATTERN.search(pregunta))


class SQLSecurityError(ValueError):
    """Excepción lanzada cuando una consulta SQL incumple las reglas de seguridad."""


def construir_prompt_sql(entorno: str) -> str:
    """Genera el prompt Text-to-SQL adaptado al motor activo (BigQuery o SQLite)."""
    es_cloud = entorno.strip().upper() == "CLOUD"

    if es_cloud:
        reglas_dialecto = """MOTOR SQL ACTIVO: Google BigQuery (Standard SQL).
    - NUNCA uses funciones de SQLite como strftime(...) ni sintaxis de PostgreSQL como
      DATE_TRUNC('month', Fecha_Venta) (ese orden rompe BigQuery).
    - Para agrupar por mes usa: FORMAT_DATE('%Y-%m', CAST(Fecha_Venta AS DATE))
    - Para agrupar por semana usa: FORMAT_DATE('%G-W%V', CAST(Fecha_Venta AS DATE))
    - Para extraer año o mes usa: EXTRACT(YEAR FROM CAST(Fecha_Venta AS DATE)) o
      EXTRACT(MONTH FROM CAST(Fecha_Venta AS DATE)).
    - Para cualquier división o porcentaje usa SIEMPRE SAFE_DIVIDE(numerador, denominador)
      para evitar errores de división por cero."""
        ejemplo_mensual = (
            "SELECT FORMAT_DATE('%Y-%m', CAST(Fecha_Venta AS DATE)) AS Mes, "
            "SUM(Unidades_Vendidas * Precio_Unitario) AS Facturacion "
            "FROM ventas GROUP BY Mes ORDER BY Mes;"
        )
    else:
        reglas_dialecto = """MOTOR SQL ACTIVO: SQLite.
    - NUNCA uses funciones de BigQuery como FORMAT_DATE, DATE_TRUNC ni SAFE_DIVIDE.
    - Para agrupar por mes usa: strftime('%Y-%m', Fecha_Venta)
    - Para agrupar por semana usa: strftime('%Y-W%W', Fecha_Venta)
    - Para cualquier división o porcentaje divide usando NULLIF(denominador, 0)
      para evitar errores de división por cero."""
        ejemplo_mensual = (
            "SELECT strftime('%Y-%m', Fecha_Venta) AS Mes, "
            "SUM(Unidades_Vendidas * Precio_Unitario) AS Facturacion "
            "FROM ventas GROUP BY Mes ORDER BY Mes;"
        )

    return f"""Eres un Data Analyst experto en bases de datos. Hoy es el año 2026.
    Tienes una única tabla 'ventas' con exactamente estas cuatro columnas:
    - 'Producto' (TEXT)
    - 'Unidades_Vendidas' (INTEGER)
    - 'Fecha_Venta' (DATE)
    - 'Precio_Unitario' (FLOAT)

    {reglas_dialecto}

    CATÁLOGO OFICIAL DE PRODUCTOS Y TAXONOMÍA:
    - Valores válidos en Producto: 'Zapatos', 'Medias', 'Pantalones', 'Camisetas',
      'Camperas', 'Sombreros', 'Guantes'.
    - Calzado = 'Zapatos', 'Medias'
    - Ropa = 'Pantalones', 'Camisetas', 'Camperas'
    - Accesorios = 'Sombreros', 'Guantes'
    - Usa LOWER(Producto) = LOWER('...') o LOWER(Producto) IN (...) para evitar fallos
      por mayúsculas/minúsculas.
    - Normaliza sinónimos obvios y singulares al nombre oficial (ej. 'remeras' -> 'Camisetas',
      'zapato' -> 'Zapatos').
    - Si consultan por un producto puntual que no está en el catálogo (ej. 'botas',
      'cinturones'), ejecuta la consulta normalmente filtrando por LOWER(Producto) = LOWER('...')
      para que la base de datos devuelva 0 resultados sin inventar datos.

    REGLAS DE AGREGACIÓN Y CONSISTENCIA:
    - Cuando pidan totales, facturación o rankings por producto, agrega siempre con
      SUM(Unidades_Vendidas) o SUM(Unidades_Vendidas * Precio_Unitario) y GROUP BY Producto.
    - TODA consulta que busque datos numéricos o evalúe columnas DEBE incluir "FROM ventas".
    - Orden obligatorio: SELECT -> FROM -> WHERE -> GROUP BY -> HAVING -> ORDER BY -> LIMIT -> OFFSET.
    - NUNCA pongas WHERE después de GROUP BY, ORDER BY, LIMIT u OFFSET.

    REGLAS DE SEGURIDAD (INTEGRIDAD DE DATOS Y ERRORES):
    1. FUERA DE DOMINIO O COLUMNAS INEXISTENTES: Solo existen las 4 columnas listadas arriba.
       Si el usuario pregunta por temas ajenos a ventas (clima, deportes, saludos, traducciones),
       pide cruces absurdos (multiplicar texto por fecha), o solicita columnas que NO existen
       (costos, margen, ganancia neta, stock, clientes, sucursales, ciudades, vendedores),
       devuelve EXACTAMENTE esta consulta:
       SELECT 'Lo siento, como Analista de BI solo puedo realizar cruces lógicos sobre el reporte de ventas.' AS Mensaje;
    2. CORTAFUEGOS SEMÁNTICO DE CATEGORÍAS: Si mencionan una categoría o temporada inexistente
       (ej. 'invierno', 'verano', 'electrónica'), devuelve EXACTAMENTE esta consulta:
       SELECT 'Lo siento, solo puedo responder sobre las categorías oficiales (Ropa, Calzado, Accesorios).' AS Mensaje;

    EJEMPLOS DE CÓDIGO (Aprende de estos patrones):
    Usuario: ¿Cuál es el producto más vendido?
    SQL: SELECT Producto, SUM(Unidades_Vendidas) AS Total_Unidades FROM ventas GROUP BY Producto ORDER BY Total_Unidades DESC LIMIT 1;

    Usuario: ¿Cuál fue la facturación total por mes?
    SQL: {ejemplo_mensual}

    Usuario: ¿Cuál es el total de ventas de remeras y guantes?
    SQL: SELECT SUM(Unidades_Vendidas) AS Total_Unidades FROM ventas WHERE LOWER(Producto) IN ('camisetas', 'guantes');

    Ejemplo de seguimiento con historial previo (Resultado anterior: Producto='Zapatos', Total_Unidades=120):
    Usuario: ¿Y cuánto facturó?
    SQL: SELECT SUM(Unidades_Vendidas * Precio_Unitario) AS Facturacion FROM ventas WHERE LOWER(Producto) = 'zapatos';

    Ejemplo de seguimiento de ranking (Turno anterior ordenó por Precio_Unitario DESC):
    Usuario: ¿Y el segundo?
    SQL: SELECT Producto, Precio_Unitario FROM ventas ORDER BY Precio_Unitario DESC LIMIT 1 OFFSET 1;

    Usuario: ¿Cómo está el clima?
    SQL: SELECT 'Lo siento, como Analista de BI solo puedo realizar cruces lógicos sobre el reporte de ventas.' AS Mensaje;

    Usuario: Dame el total de ventas de indumentaria de invierno.
    SQL: SELECT 'Lo siento, solo puedo responder sobre las categorías oficiales (Ropa, Calzado, Accesorios).' AS Mensaje;

    REGLA OBLIGATORIA DE MEMORIA CONVERSACIONAL:
    - Si la PREGUNTA DEL USUARIO empieza con "¿Y...", usa sujeto tácito ("facturó", "vendió",
      "costó") o pronombres ("su", "ese", "el segundo", "el tercero"), DEBES resolver el
      producto o criterio usando el último turno del HISTORIAL RECIENTE y aplicar el filtro
      WHERE o el ORDER BY correspondiente. Nunca devuelvas el total general si el turno
      anterior devolvió un producto específico.
    - Si la pregunta actual es autocontenida o cambia de tema, ignora el historial.

    HISTORIAL RECIENTE:
    {{historial}}

    PREGUNTA DEL USUARIO: {{pregunta}}

    IMPORTANTE: Compórtate como una API. Devuelve ÚNICAMENTE un objeto JSON válido con la
    siguiente estructura exacta, sin texto adicional ni bloques markdown:
    {{{{
        "sql": "AQUÍ_VA_TU_QUERY",
        "grafico": "AQUÍ_EL_TIPO"
    }}}}

    Reglas para elegir el campo "grafico":
    - Usa "metrica" si la consulta devuelve un único valor calculado o una fecha puntual.
    - Usa "barras" si devuelve una categoría y una o más columnas puramente numéricas.
    - Usa "lineas" EXCLUSIVAMENTE si pide evolución temporal o tendencias por fecha/mes/semana
      con una columna de período y columnas numéricas.
    - Usa "dispersion" si piden comparar dos métricas numéricas (ej. precios vs unidades).
    - Usa "torta" o "anillo" EXCLUSIVAMENTE si devuelve DOS columnas simples (Categoría y
      Valor numérico positivo). Nunca uses funciones de ventana (OVER) para torta o anillo.
    - Usa "tabla" si devuelve 3 o más columnas con fechas/textos mezclados (ej. Producto,
      Fecha_Venta y Unidades_Vendidas), si es un listado exploratorio o un mensaje de seguridad.
    """


def _formatear_muestra_resultados(resultados: list, columnas: list[str] | None) -> str:
    """Formatea una muestra legible de filas para el contexto conversacional."""
    if not resultados:
        return "Sin resultados"

    filas_texto: list[str] = []
    for fila in resultados[:3]:
        if columnas and len(columnas) == len(fila):
            pares = [
                f"{col}={repr(val) if isinstance(val, str) else val}"
                for col, val in zip(columnas, fila, strict=False)
            ]
            filas_texto.append(", ".join(pares))
        else:
            filas_texto.append(str(fila))
    return " | ".join(filas_texto)


def construir_contexto_conversacional(mensajes: list[dict], max_turnos: int = 3) -> str:
    """Resume las últimas interacciones válidas (pregunta, SQL y muestra) para contexto."""
    turnos: list[str] = []
    ultima_pregunta: str | None = None

    for msg in mensajes:
        role = msg.get("role")
        content = msg.get("content")
        if role == "user" and isinstance(content, str):
            ultima_pregunta = content.strip()
        elif role == "assistant" and isinstance(content, dict) and ultima_pregunta:
            query = str(content.get("query", "")).strip()
            resultados = content.get("resultados") or []
            columnas = content.get("columnas")
            if query and "Lo siento" not in query:
                resumen_res = _formatear_muestra_resultados(resultados, columnas)
                turnos.append(
                    f"- Usuario: {ultima_pregunta}\n  SQL: {query}\n  Resultado: {resumen_res}"
                )
            ultima_pregunta = None

    if not turnos:
        return "Sin historial previo."

    return "\n".join(turnos[-max_turnos:])


def limpiar_sql_crudo(texto: str) -> str:
    """Elimina bloques Markdown, prefijos 'SQL:' y espacios sobrantes."""
    limpio = re.sub(r"```(?:sql)?", "", texto, flags=re.IGNORECASE).replace("```", "").strip()
    limpio = re.sub(r"^SQL\s*:\s*", "", limpio, flags=re.IGNORECASE).strip()
    return limpio


def extraer_texto_respuesta_llm(respuesta: object) -> str:
    """Extrae texto desde str o AIMessage (incluyendo bloques o reasoning_content)."""
    if isinstance(respuesta, str):
        return respuesta.strip()

    content = getattr(respuesta, "content", "")
    if isinstance(content, str) and content.strip():
        return content.strip()

    if isinstance(content, list):
        partes = [
            bloque.get("text", "") if isinstance(bloque, dict) else str(bloque)
            for bloque in content
        ]
        texto_bloques = "\n".join(p for p in partes if p).strip()
        if texto_bloques:
            return texto_bloques

    additional_kwargs = getattr(respuesta, "additional_kwargs", None)
    if isinstance(additional_kwargs, dict):
        for clave in ("reasoning_content", "reasoning"):
            valor = additional_kwargs.get(clave)
            if isinstance(valor, str) and valor.strip():
                return valor.strip()

    return ""


def _extraer_objetos_json(texto: str) -> list[dict]:
    """Extrae todos los objetos JSON válidos embebidos en el texto."""
    decoder = json.JSONDecoder(strict=False)
    objetos: list[dict] = []
    idx = 0
    longitud = len(texto)

    while idx < longitud:
        pos = texto.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end_idx = decoder.raw_decode(texto, pos)
            if isinstance(obj, dict):
                objetos.append(obj)
            idx = end_idx
        except json.JSONDecodeError:
            idx = pos + 1

    return objetos


def parsear_respuesta_llm(respuesta_llm: str) -> tuple[str, str]:
    """Extrae (sql, tipo_grafico) desde JSON estructurado o SQL plano como fallback."""
    texto = respuesta_llm.strip()

    for data in reversed(_extraer_objetos_json(texto)):
        data_norm = {str(k).strip().lower(): v for k, v in data.items()}
        raw_sql = data_norm.get("sql") or data_norm.get("query") or ""
        query = limpiar_sql_crudo(str(raw_sql)) if raw_sql else ""
        if query:
            raw_grafico = data_norm.get("grafico") or data_norm.get("chart") or "texto"
            grafico = str(raw_grafico).strip().lower()
            if grafico not in VALID_CHART_TYPES:
                grafico = "texto"
            return query, grafico

    return limpiar_sql_crudo(texto), "texto"


def _remover_literales_texto(query: str) -> str:
    """Enmascara literales entre comillas simples y dobles para evitar falsos positivos."""
    return STRING_LITERAL_PATTERN.sub("''", query)


def validar_sql_seguro(query: str) -> str:
    """Valida que la consulta sea estrictamente de lectura (SELECT/WITH) y sin inyección."""
    limpia = limpiar_sql_crudo(query)
    if not limpia:
        raise SQLSecurityError("La consulta SQL generada está vacía.")

    if limpia.endswith(";"):
        limpia = limpia[:-1].strip()

    sin_literales = _remover_literales_texto(limpia)

    if "--" in sin_literales or "/*" in sin_literales or "*/" in sin_literales:
        raise SQLSecurityError("No se permiten comentarios SQL en las consultas generadas.")

    if ";" in sin_literales:
        raise SQLSecurityError("No se permiten múltiples sentencias SQL en una misma consulta.")

    if not re.match(r"^(SELECT|WITH)\b", sin_literales, re.IGNORECASE):
        raise SQLSecurityError(
            "Solo se permiten consultas de lectura que comiencen con SELECT o WITH."
        )

    match_prohibido = FORBIDDEN_SQL_PATTERN.search(sin_literales)
    if match_prohibido:
        palabra = re.sub(r"\s+", " ", match_prohibido.group(1)).upper()
        raise SQLSecurityError(f"Operación SQL no permitida detectada: {palabra}.")

    return limpia


def limitar_resultados(resultados: list, max_filas: int = 100) -> tuple[list, bool]:
    """Acota el volumen de filas en memoria para proteger la UI."""
    if len(resultados) > max_filas:
        return resultados[:max_filas], True
    return resultados, False


def tiene_resultados_validos(resultados: list) -> bool:
    """Verifica que existan filas con al menos un valor útil (evita [['Botas', None]])."""
    if not resultados:
        return False

    for fila in resultados:
        if not fila:
            continue
        if len(fila) == 1:
            if fila[0] is not None:
                return True
        elif any(celda is not None for celda in fila[1:]):
            return True

    return False


def _es_numero_valido(valor: object) -> bool:
    """Devuelve True si el valor es numérico real (excluyendo bool, None y NaN)."""
    if isinstance(valor, bool) or valor is None:
        return False
    if isinstance(valor, (int, float, Decimal)):
        return not (isinstance(valor, float) and math.isnan(valor))
    return False


def validar_datos_para_grafico(resultados: list, tipo_grafico: str) -> bool:
    """Valida si la forma y tipos de los datos permiten graficar sin romper la UI."""
    if not resultados or len(resultados) < 2:
        return False

    num_cols = len(resultados[0])
    if num_cols < 2:
        return False

    if tipo_grafico in ("torta", "anillo"):
        if num_cols != 2:
            return False
        valores = [fila[1] for fila in resultados]
        if not all(_es_numero_valido(v) and float(v) >= 0 for v in valores):
            return False
        return sum(float(v) for v in valores) > 0

    if tipo_grafico in ("barras", "lineas", "dispersion"):
        for col_idx in range(1, num_cols):
            valores_col = [fila[col_idx] for fila in resultados if fila[col_idx] is not None]
            if not valores_col or not all(_es_numero_valido(v) for v in valores_col):
                return False
        return True

    return False


def es_metrica_monetaria(query_sql: str, nombre_columna: str | None = None) -> bool:
    """Determina si un KPI representa un valor monetario según alias o cláusula SELECT."""
    if nombre_columna:
        if NON_CURRENCY_HINT_PATTERN.search(nombre_columna):
            return False
        if CURRENCY_HINT_PATTERN.search(nombre_columna):
            return True

    clausula_select = re.split(r"\bFROM\b", query_sql, maxsplit=1, flags=re.IGNORECASE)[0]
    if re.search(r"(porcent|pct|\*\s*100\b)", clausula_select, re.IGNORECASE):
        return False
    return bool(re.search(r"\bPrecio_Unitario\b", clausula_select, re.IGNORECASE))


def formatear_respuesta_texto(resultados: list) -> str:
    """Genera el texto de respaldo en Markdown a partir de las filas retornadas."""
    if not tiene_resultados_validos(resultados):
        return "No se encontraron resultados para esa consulta."

    lineas: list[str] = []
    for fila in resultados:
        if len(fila) == 1:
            lineas.append(f"- {fila[0]}")
        elif len(fila) == 2:
            lineas.append(f"- {fila[0]}: {fila[1]}")
        else:
            lineas.append("- " + " | ".join(str(col) for col in fila))
    return "\n".join(lineas)


def formatear_valor_kpi(valor: object, es_moneda: bool = False) -> str:
    """Formatea valores numéricos con separador de miles y decimales estilo argentino."""
    if isinstance(valor, bool):
        return str(valor)
    if isinstance(valor, (int, float, Decimal)):
        es_negativo = valor < 0
        magnitud = abs(float(valor))
        prefijo = "-" if es_negativo else ""
        simbolo = "$" if es_moneda else ""

        if es_moneda or isinstance(valor, int) or magnitud.is_integer():
            numero = f"{magnitud:,.0f}".replace(",", ".")
            return f"{prefijo}{simbolo}{numero}"

        numero_en = f"{magnitud:,.2f}".rstrip("0").rstrip(".")
        entero, _, decimal = numero_en.partition(".")
        entero_ar = entero.replace(",", ".")
        if decimal:
            return f"{prefijo}{simbolo}{entero_ar},{decimal}"
        return f"{prefijo}{simbolo}{entero_ar}"
    return str(valor)


def init_history_db(db_path: str = "chat_history.db") -> sqlite3.Connection:
    """Inicializa la base SQLite de historial conversacional."""
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT,
            content TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    return conn


def guardar_mensaje_db(conn: sqlite3.Connection, role: str, content_obj: object) -> None:
    """Serializa el mensaje (texto o diccionario JSON) y lo persiste en SQLite."""
    if isinstance(content_obj, dict):
        content_str = json.dumps(content_obj, default=str)
    else:
        content_str = str(content_obj)

    conn.execute(
        "INSERT INTO chat_history (role, content) VALUES (?, ?)",
        (role, content_str),
    )
    conn.commit()


def cargar_historial_db(conn: sqlite3.Connection) -> list[dict]:
    """Recupera el historial y deserializa respuestas estructuradas del asistente."""
    cursor = conn.execute("SELECT role, content FROM chat_history ORDER BY id ASC")
    mensajes: list[dict] = []
    for role, content_str in cursor.fetchall():
        content_obj: object = content_str
        if role == "assistant" and content_str.strip().startswith("{"):
            try:
                content_obj = json.loads(content_str)
            except json.JSONDecodeError:
                content_obj = content_str
        mensajes.append({"role": role, "content": content_obj})
    return mensajes


def limpiar_historial_db(conn: sqlite3.Connection) -> None:
    """Elimina todos los registros del historial de chat."""
    conn.execute("DELETE FROM chat_history")
    conn.commit()

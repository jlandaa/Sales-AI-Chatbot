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

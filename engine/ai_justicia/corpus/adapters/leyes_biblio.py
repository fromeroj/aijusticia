"""Adapter LeyesBiblio — legislación federal consolidada (diputados.gob.mx).

Texto vigente (consolidado) de las leyes federales, con trail de reformas.
Las leyes ya están ingresadas vía LEYFED_zip; este adapter mantiene la
actualización incremental: detecta nuevas reformas y las descarga.

URLs:
  /LeyesBiblio/index.htm → índice de leyes con códigos
  /LeyesBiblio/ref/{code}.htm → trail de fechas de reforma
  /LeyesBiblio/doc/{archivo}.doc → texto vigente consolidado (Word)
"""

from __future__ import annotations

import html
import logging
import re
from datetime import date
from typing import Iterator

from ai_justicia.corpus.adapters.base import DocumentoMetadata
from ai_justicia.corpus.clean import limpiar_texto
from ai_justicia.corpus.http_client import EducationalHTTPClient
from ai_justicia.corpus.models import Fuente, Materia

logger = logging.getLogger(__name__)

BASE = "https://www.diputados.gob.mx"
INDEX_URL = f"{BASE}/LeyesBiblio/index.htm"
REF_URL = f"{BASE}/LeyesBiblio/ref/{{code}}.htm"
DOC_URL = f"{BASE}/LeyesBiblio/doc/{{CODE}}.doc"

# Leyes federales clave. La clave es el nombre del archivo en el sitio en
# minúsculas (ref/{clave}.htm): hasta el 16-dic-2026 siete claves fueron
# inventadas (cca, cft, cpcf, la, lcp, lm, lnsijp) y daban 404 TODAS las
# semanas: el Código de Comercio y la Ley de Amparo nunca se actualizaron.
LEYES_CLAVE = {
    "cpeum": "Constitución Política de los Estados Unidos Mexicanos",
    "ccf": "Código Civil Federal",
    "cpf": "Código Penal Federal",
    "cnpp": "Código Nacional de Procedimientos Penales",
    "cnpcf": "Código Nacional de Procedimientos Civiles y Familiares",
    "cff": "Código Fiscal de la Federación",
    # sigue vigente hasta el 01/04/2027, cuando entra en vigor el CNPCF
    "cfpc": "Código Federal de Procedimientos Civiles",
    "ccom": "Código de Comercio",
    "lcm": "Ley de Concursos Mercantiles",
    "lft": "Ley Federal del Trabajo",
    "lritf": "Ley para Regular las Instituciones de Tecnología Financiera",
    "lfpdppp": "Ley Federal de Protección de Datos Personales en Posesión de los Particulares",
    "lamp": "Ley de Amparo, Reglamentaria de los Artículos 103 y 107 de la "
            "Constitución Política de los Estados Unidos Mexicanos",
    "lfpc": "Ley Federal de Protección al Consumidor",
    "lgsm": "Ley General de Sociedades Mercantiles",
    "lie": "Ley de Instituciones de Elecciones",
    "lnsijpa": "Ley Nacional del Sistema Integral de Justicia Penal para Adolescentes",
    "lgpdppso": "Ley General de Protección de Datos Personales en Posesión de los Sujetos Obligados",
    "lmigra": "Ley de Migración",
    "lan": "Ley de Aguas Nacionales",
    "lagra": "Ley Agraria",
    "lgs": "Ley General de Salud",
    "loapf": "Ley Orgánica de la Administración Pública Federal",
    "lopjf": "Ley Orgánica del Poder Judicial de la Federación",
}

# El servidor distingue mayúsculas y cuatro archivos van a media letra.
ARCHIVO = {"lamp": "LAmp", "ccom": "CCom", "lagra": "LAgra", "lmigra": "LMigra"}


def archivo_de(clave: str) -> str:
    """Nombre exacto del archivo consolidado de la ley (doc/ y pdf/)."""
    return ARCHIVO.get(clave, clave.upper())


MESES = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
}

# La frase con la que abre la página ref: "Última reforma publicada en el Diario
# Oficial de la Federación el 14 de mayo de 2026". Variantes reales: sin el "en
# el" y con fecha corta ("DOF 07-06-2021"); con "Ú ltima" separado; con el año
# partido por una etiqueta ("202 2"); en plural ("Últimas reformas publicadas");
# y la Constitución, que mete la materia de la reforma antes de la fecha. Hasta
# el 16-dic-2026 se tomaba el primer "DOF el DD de mes de YYYY" de la página: la
# Ley de Amparo salía con la reforma de 2014 en vez de la de octubre de 2025.
RE_ULTIMA_REFORMA = re.compile(
    r"ltimas?\s+[Rr]eformas?(?:,\s+en\s+materia\s+de\s+[^,]+)?,?\s*publicada[as]?\s+(?:en\s+el\s+)?"
    r"(?:Diario Oficial de la Federaci[oó]n|DOF)\s+(?:el\s+)?"
    r"(?:(\d{1,2})\s+de\s+([A-Za-zÁÉÍÓÚáéíóúñ]+)\s+de\s+(\d(?:\s?\d){3})|(\d{1,2})-(\d{1,2})-(\d{4}))")


class LeyesBiblioAdapter:
    """Adapter para leyes federales consolidadas de diputados.gob.mx."""

    fuente = Fuente.LEYES_BIBLIO

    def __init__(self):
        self.client = EducationalHTTPClient()

    def listar_desde(self, fecha_inicio: date | None = None, max_days: int = 365) -> Iterator[DocumentoMetadata]:
        """Lista las leyes federales clave para verificar si hubo reformas.

        Como las leyes federales son ~80 y cambian con poca frecuencia, este
        adapter simplemente lista todas las leyes clave cada vez. El upsert
        es idempotente (ON CONFLICT update).
        """
        for code, nombre in LEYES_CLAVE.items():
            yield DocumentoMetadata(
                id_externo=code,
                fuente=Fuente.LEYES_BIBLIO,
                titulo=nombre,
                fecha_publicacion=date.today(),
                url_origen=REF_URL.format(code=code),
                tipo="ley",
                extra={"code": code, "nombre": nombre},
            )

    def obtener_texto(self, metadata: DocumentoMetadata) -> str:
        """Obtiene el texto vigente de una ley desde LeyesBiblio (.doc).

        El texto viene en formato Word (.doc). Se procesa con antiword o
        LibreOffice headless.
        """
        code = metadata.id_externo
        doc_url = DOC_URL.format(CODE=archivo_de(code))

        # Descargar el .doc
        resp = self.client.get(doc_url)
        if resp.status_code != 200:
            logger.warning("LeyesBiblio: no se pudo descargar %s (HTTP %d)", doc_url, resp.status_code)
            return ""

        # Guardar temporalmente y convertir
        import tempfile, subprocess, os
        with tempfile.NamedTemporaryFile(suffix=".doc", delete=False) as f:
            f.write(resp.content)
            tmp_path = f.name

        try:
            # textutil es nativo de macOS y maneja .doc
            result = subprocess.run(
                ["textutil", "-convert", "txt", "-stdout", tmp_path],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0 and result.stdout.strip():
                return limpiar_texto(result.stdout)

            # Fallback: antiword (si está instalado)
            result2 = subprocess.run(
                ["antiword", tmp_path],
                capture_output=True, text=True, timeout=30,
            )
            if result2.returncode == 0 and result2.stdout.strip():
                return limpiar_texto(result2.stdout)

            # Último recurso: extraer texto del binario
            return limpiar_texto(resp.content.decode("utf-8", errors="ignore"))
        finally:
            os.unlink(tmp_path)

    def obtener_fecha_reforma(self, code: str) -> date | None:
        """Fecha de la última reforma: la de la frase con la que abre la página ref."""
        pagina = self.client.get_text(REF_URL.format(code=code), fallback_encoding="iso-8859-1")
        # get_text deja las etiquetas y las entidades: sin quitarlas la frase
        # queda partida y no hay fecha (pasó el 16-dic-2026 en 10 de 24 leyes)
        texto = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", pagina)))
        m = RE_ULTIMA_REFORMA.search(texto)
        if not m:
            return None
        dia, mes, anio, d2, m2, a2 = m.groups()
        try:
            if dia:
                return date(int(anio.replace(" ", "")), MESES[mes.lower()], int(dia))
            return date(int(a2), int(m2), int(d2))
        except (KeyError, ValueError):
            return None

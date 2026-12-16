#!/usr/bin/env python3
"""Refresca LeyesBiblio: descarga el texto CONSOLIDADO vigente de las leyes
federales clave (diputados.gob.mx) y lo canonicaliza.

Problema que arregla: los refreshes anteriores insertaron copias por fecha
('Ley Federal del Trabajo_2026-07-26') — varias con texto VACÍO porque la
extracción usaba textutil (solo macOS). Retrieval citaba ley vieja/vacía.

Este script:
  1. baja el .doc vigente de cada ley clave y extrae con antiword,
  2. la limpia con la misma limpieza del mantenimiento (los chunks nacen limpios),
  3. si el texto no cambió, NO la toca (antes volvía a trocear las 25 cada corrida),
  4. upsertea UNA fila canónica con registro_sjf='LB:<code>' (dedup estable),
  5. borra las copias viejas/vacías (y sus chunks),
  6. deja la marca ingestion_watermarks('LeyesBiblio') que lee infra/salud.py.

Cubre las leyes clave (LEYES_CLAVE del adapter, 24). El resto de LeyesBiblio
(~800) son copias de un repositorio de GitHub con fecha 18-sep-2026, sin
código oficial: no se refrescan aquí. Hasta el 16-dic-2026 siete claves eran
inventadas y daban 404 (Código de Comercio, Ley de Amparo, Concursos
Mercantiles, Migración, Agraria, LNSIJPA, CFPC): nunca se había cargado ninguna.

Lo corre el mantenimiento nocturno los lunes (infra/cron/mantenimiento_nocturno.sh).
Sale con 1 sólo si no pudo refrescar NINGUNA (sitio caído).
"""
import re
import sys
import time

sys.path.insert(0, "/opt/aijusticia/engine")

from datetime import date

from ai_justicia.corpus.adapters.leyes_biblio import LEYES_CLAVE, LeyesBiblioAdapter, archivo_de
from ai_justicia.config import settings
from ai_justicia.corpus.models import Documento, Fuente
from ai_justicia.corpus.store import batch_upsert_documentos
import psycopg

MIN_CHARS = 2_000


def descargar_y_extraer(adapter: LeyesBiblioAdapter, code: str) -> str:
    """Baja el .doc vigente y extrae con antiword (el adapter usa textutil,
    que solo existe en macOS, y revienta antes de llegar a antiword).
    El nombre del archivo distingue mayúsculas: LAmp, CCom, LAgra, LMigra."""
    from ai_justicia.corpus.clean import limpiar_texto

    url = f"https://www.diputados.gob.mx/LeyesBiblio/doc/{archivo_de(code)}.doc"
    resp = adapter.client.get(url)
    if resp.status_code != 200:
        # fallback: muchas leyes solo están como PDF
        url_pdf = f"https://www.diputados.gob.mx/LeyesBiblio/pdf/{archivo_de(code)}.pdf"
        resp = adapter.client.get(url_pdf)
        if resp.status_code != 200:
            return ""
        import subprocess, tempfile, os
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(resp.content)
            tmp = f.name
        try:
            r = subprocess.run(["pdftotext", "-q", tmp, "-"], capture_output=True, timeout=180)
            return r.stdout.decode("utf-8", errors="replace")
        finally:
            os.unlink(tmp)
    import subprocess
    import tempfile
    import os
    with tempfile.NamedTemporaryFile(suffix=".doc", delete=False) as f:
        f.write(resp.content)
        tmp = f.name
    try:
        r = subprocess.run(["antiword", tmp], capture_output=True, timeout=60)
        texto = r.stdout.decode("utf-8", errors="replace")
        if len(texto.strip()) < 500:
            r2 = subprocess.run(["strings", "-e", "l", tmp], capture_output=True, timeout=60)
            texto = r2.stdout.decode("utf-8", errors="replace")
        return limpiar_texto(texto) if texto else ""
    finally:
        os.unlink(tmp)


def limpiar_a_fondo(texto: str) -> str:
    """La misma limpieza del mantenimiento nocturno, aplicada ANTES de trocear:
    los chunks nacen limpios y esa noche no hay que reescribirlos."""
    sys.path.insert(0, "/opt/aijusticia/data/quality")
    from limpieza_profunda import limpiar
    return limpiar(texto)


def guardado_de(cur, registro: str) -> tuple:
    """(texto, fecha_reforma) de la fila canónica; (None, None) si no existe."""
    cur.execute("SELECT texto, fecha_reforma FROM documentos WHERE fuente='LeyesBiblio' AND registro_sjf=%s",
                (registro,))
    fila = cur.fetchone()
    return (fila[0], fila[1]) if fila else (None, None)


def misma_letra(a: str, b: str) -> bool:
    """Igual ignorando espacios y saltos: una reforma cambia palabras; un .doc
    que sólo cambió de formato no vuelve a trocear 25 leyes cada semana."""
    return re.sub(r"\s+", "", a) == re.sub(r"\s+", "", b)


def main() -> int:
    adapter = LeyesBiblioAdapter()
    ok = sin_cambios = vacios = errores = fechas = 0
    with psycopg.connect(settings.psycopg_dsn) as conn:
        cur = conn.cursor()
        for i, (code, nombre) in enumerate(LEYES_CLAVE.items(), 1):
            t0 = time.time()
            try:
                texto = descargar_y_extraer(adapter, code)
            except Exception as e:
                print(f"[{i:02d}] {code}: error extracción {str(e)[:80]}", flush=True)
                errores += 1
                continue
            if len(texto) < MIN_CHARS:
                print(f"[{i:02d}] {code}: texto insuficiente ({len(texto)} chars) — skip", flush=True)
                vacios += 1
                continue
            texto = limpiar_a_fondo(texto)
            try:
                fecha_reforma = adapter.obtener_fecha_reforma(code)
            except Exception:
                fecha_reforma = None
            guardado, reforma_guardada = guardado_de(cur, f"LB:{code}")
            if guardado and misma_letra(guardado, texto):
                sin_cambios += 1
                nota = ""
                # el texto es el mismo pero la fecha de reforma que se lee hoy puede
                # faltar o ser otra (hasta el 16-dic-2026 el parser ni la encontraba)
                if fecha_reforma and fecha_reforma != reforma_guardada:
                    cur.execute("UPDATE documentos SET fecha_reforma = %s "
                                "WHERE fuente='LeyesBiblio' AND registro_sjf = %s",
                                (fecha_reforma, f"LB:{code}"))
                    conn.commit()
                    fechas += 1
                    nota = f" · reforma {reforma_guardada or '—'} → {fecha_reforma}"
                print(f"[{i:02d}] {code}: sin cambios ({time.time()-t0:.0f}s){nota}", flush=True)
                continue
            doc = Documento(
                fuente=Fuente.LEYES_BIBLIO,
                titulo=nombre,
                texto=texto,
                registro_sjf=f"LB:{code}",
                fecha_reforma=fecha_reforma,
                fecha_publicacion=date.today(),
                url_origen=f"https://www.diputados.gob.mx/LeyesBiblio/ref/{code.lower()}.htm",
                tipo="ley",
            )
            batch_upsert_documentos([doc])

            # id canónico + limpieza de duplicadas/vacíñas del mismo título
            cur.execute("""
                SELECT id FROM documentos
                WHERE fuente='LeyesBiblio' AND registro_sjf=%s
            """, (f"LB:{code}",))
            row = cur.fetchone()
            canon_id = row[0] if row else None
            cur.execute("""
                DELETE FROM documentos_chunks WHERE documento_id IN (
                    SELECT id FROM documentos
                    WHERE fuente='LeyesBiblio' AND titulo=%s AND id <> %s
                )
            """, (nombre, canon_id or -1))
            cur.execute("""
                DELETE FROM documentos
                WHERE fuente='LeyesBiblio' AND titulo=%s AND id <> %s
            """, (nombre, canon_id or -1))
            borradas = cur.rowcount
            conn.commit()
            ok += 1
            print(f"[{i:02d}] {code}: {len(texto):,} chars, reforma={fecha_reforma}, "
                  f"dup borradas={borradas} ({time.time()-t0:.0f}s)", flush=True)
        # resumen + marca de "refrescado" (la lee infra/salud.py). El total se
        # lee ANTES de la marca: después, el último comando del cursor es un
        # INSERT y fetchone() revienta (pasó el 16-dic-2026, ya con la marca puesta).
        cur.execute("""
            SELECT count(*) FROM documentos WHERE fuente='LeyesBiblio'
        """)
        total = cur.fetchone()[0]
        bien = ok + sin_cambios
        if bien:
            cur.execute("""
                INSERT INTO ingestion_watermarks (fuente, ultima_fecha) VALUES ('LeyesBiblio', %s)
                ON CONFLICT (fuente) DO UPDATE SET ultima_fecha = EXCLUDED.ultima_fecha
            """, (date.today(),))
            conn.commit()
        print(f"LISTO: ok={ok} sin_cambios={sin_cambios} fechas_corregidas={fechas} "
              f"vacíos={vacios} errores={errores} total LeyesBiblio={total}", flush=True)
    # sólo es FALLO si no se pudo refrescar NINGUNA (sitio caído): una ley
    # suelta que falle no es noticia semanal
    return 0 if bien else 1


if __name__ == "__main__":
    sys.exit(main())

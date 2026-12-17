#!/usr/bin/env python3
"""Vuelve a trocear leyes ya ingestado con el troceador actual (chunk_documento).

Por qué existe: hasta el 16-dic-2026 el troceador sólo partía por "Artículo N"
escrito exactamente así. 6,553 leyes estatales lo escriben en MAYÚSCULAS y
~4,000 sin acento: quedaban en rebanadas fijas y el localizador "artículo N"
no las encontraba. Además las rebanadas cortaban a media palabra. Corregir el
troceador no re-trocea lo que ya está dentro.

Cómo (un documento a la vez, memoria acotada, reanudable):
  - toma documentos.texto (la verdad), lo trocea con chunk_documento y lo
    compara con los chunks que ya tiene: si son los mismos, no lo toca;
  - si difieren, borra sus chunks e inserta los nuevos EN UNA MISMA transacción,
    con articulo_num ya calculado (lo usa el localizador de la recuperación).
Nunca toca documentos sin texto (su texto vive sólo en los chunks: no hay de
dónde re-trocear). Va guardando el último id en
/opt/aijusticia/.estado_limpieza/retrancheo_<fuente>.txt y lo borra al terminar.

Lo frena el índice de texto completo, aunque menos de lo que decía una prueba
corta (410 filas/s): la pasada completa del 17-dic-2026 (OrdenJuridico +
GacetaEstatal + LeyesBiblio: 40,470 documentos re-troceados, 8.2 millones de
filas borradas e insertadas) tardó 60 minutos, ~2,300 filas por segundo. Va
desde el mantenimiento nocturno (marca leyes_reparar_pendiente), que le pone
plazo; si se queda sin plazo, sigue la noche siguiente desde donde iba.

OJO: regenera los chunks desde documentos.texto. Si ese texto perdió líneas
por la limpieza vieja, hay que coserlas antes (restaurar_numeros --fase coser)
o el re-troceo las da por perdidas.

Uso (en 162, con el tope de memoria del mantenimiento):
  retranchar_leyes.py --fuentes OrdenJuridico GacetaEstatal LeyesBiblio LexMX   # reanudable
  retranchar_leyes.py --fuentes OrdenJuridico --desde-id A --hasta-id B         # prueba acotada
  retranchar_leyes.py --fuentes OrdenJuridico --sin-escribir                   # sólo cuenta
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

sys.path.insert(0, "/opt/aijusticia/engine")
from ai_justicia.config import settings  # noqa: E402
from ai_justicia.corpus.models import Documento, Fuente  # noqa: E402
from ai_justicia.corpus.store import chunk_documento  # noqa: E402
import psycopg  # noqa: E402

PAGINA = 50            # documentos por página (en memoria sus textos: hay leyes de MBs)
DIR_ESTADO = "/opt/aijusticia/.estado_limpieza"
ID_MAX = 2**63 - 1
# el mismo criterio que rellenar_articulo_num.py: primer artículo en los primeros 150 caracteres
RE_ARTICULO = re.compile(r"(?i)(?:^|[\s¡>\n])art[ií]culo\s+(\d{1,4})(?=[\s.°º:\-oª])")


def _estado(fuente: str) -> str:
    return os.path.join(DIR_ESTADO, f"retrancheo_{fuente}.txt")


def trocear(fuente: str, texto: str) -> list[tuple]:
    partes = chunk_documento(Documento(fuente=Fuente(fuente), titulo="", texto=texto))
    filas = []
    for i, t in enumerate(partes):
        m = RE_ARTICULO.search(t[:150])
        filas.append((i, t, int(m.group(1)) if m else None))
    return filas


def retranchar_fuente(cur, conn, fuente: str, opts) -> bool:
    """Recorre la fuente; devuelve True si llegó al final."""
    t0 = time.time()
    ultimo = opts.desde_id
    acotado = opts.desde_id > 0 or opts.hasta_id is not None
    res = {"sin_cambio": 0, "re_troceados": 0, "borrados": 0, "insertados": 0}
    if not acotado and os.path.exists(_estado(fuente)):
        guardado = int(open(_estado(fuente)).read())
        if guardado > ultimo:
            print(f"{fuente}: reanudando desde el documento {guardado:,}", flush=True)
            ultimo = guardado
    tope = opts.hasta_id if opts.hasta_id is not None else ID_MAX
    termino = False
    while not termino:
        cur.execute("SELECT id, texto FROM documentos "
                    "WHERE id > %s AND id <= %s AND fuente = %s AND length(texto) > 0 "
                    "ORDER BY id LIMIT %s", (ultimo, tope, fuente, PAGINA))
        pagina = cur.fetchall()
        if not pagina or len(pagina) < PAGINA:
            termino = True
        for did, texto in pagina:
            ultimo = did
            nuevo = trocear(fuente, texto)
            cur.execute("SELECT ordinal, texto, articulo_num FROM documentos_chunks "
                        "WHERE documento_id = %s ORDER BY ordinal", (did,))
            actual = [tuple(f) for f in cur.fetchall()]
            if actual == nuevo:
                res["sin_cambio"] += 1
                continue
            res["re_troceados"] += 1
            res["borrados"] += len(actual)
            res["insertados"] += len(nuevo)
            if not opts.sin_escribir:
                cur.execute("DELETE FROM documentos_chunks WHERE documento_id = %s", (did,))
                cur.executemany("INSERT INTO documentos_chunks (documento_id, ordinal, texto, embedding, "
                                "articulo_num) VALUES (%s, %s, %s, NULL, %s)",
                                [(did, o, t, a) for o, t, a in nuevo])
                conn.commit()
            # El avance sólo se guarda cuando se escribe. Con --sin-escribir dejaría un
            # archivo del que una corrida verdadera reanudaría casi al final y se saltaría
            # la mayoría de los documentos (pasó el 17-dic-2026; hubo que borrarlo a mano).
            if not acotado and not opts.sin_escribir:
                with open(_estado(fuente) + ".tmp", "w") as f:
                    f.write(str(ultimo))
                os.replace(_estado(fuente) + ".tmp", _estado(fuente))
            if res["re_troceados"] % 200 == 0:
                print(f"  {fuente}: re-troceados={res['re_troceados']:,} sin_cambio={res['sin_cambio']:,} "
                      f"hasta id {ultimo:,} ({time.time()-t0:.0f}s)", flush=True)
    # una fuente sin documentos con texto (LexMX) no llega a crear el archivo de avance
    if termino and not acotado and not opts.sin_escribir and os.path.exists(_estado(fuente)):
        os.remove(_estado(fuente))
    print(f"{fuente}: {'LLEGÓ AL FINAL' if termino else 'PENDIENTE'} en id {ultimo:,} · "
          f"re-troceados={res['re_troceados']:,} sin_cambio={res['sin_cambio']:,} "
          f"chunks borrados={res['borrados']:,} insertados={res['insertados']:,} "
          f"en {time.time()-t0:.0f}s" + (" (SIN ESCRIBIR)" if opts.sin_escribir else ""), flush=True)
    return termino


def main() -> int:
    ap = argparse.ArgumentParser(description="Vuelve a trocear leyes con el troceador actual")
    ap.add_argument("--fuentes", nargs="+", default=["OrdenJuridico", "GacetaEstatal", "LeyesBiblio", "LexMX"])
    ap.add_argument("--desde-id", type=int, default=0, help="id de documento inicial")
    ap.add_argument("--hasta-id", type=int, default=None, help="id final (prueba acotada: no guarda avance)")
    ap.add_argument("--sin-escribir", action="store_true", help="sólo cuenta, no escribe")
    opts = ap.parse_args()
    with psycopg.connect(settings.psycopg_dsn) as conn:
        cur = conn.cursor()
        cur.execute("SET statement_timeout = '5min'")
        pendientes = [f for f in opts.fuentes if not retranchar_fuente(cur, conn, f, opts)]
    return 1 if pendientes else 0


if __name__ == "__main__":
    sys.exit(main())

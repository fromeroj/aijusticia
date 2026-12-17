#!/usr/bin/env python3
"""Cose en documentos.texto las líneas de números que volvieron a chunks de
documentos que SÍ tienen texto.

Por qué existe: `restaurar_numeros.py --fase aplicar --solo chunks` restaura un
chunk del dump si su texto actual es EXACTAMENTE el que dejó la limpieza vieja.
Estaba pensado para los documentos sin texto, pero también alcanzó a chunks de
documentos CON texto que el re-troceo reproduce sin cambios: quedaron con las
líneas de números en el chunk y sin ellas en documentos.texto. La búsqueda las
ve, pero un re-troceo posterior las borraría de nuevo (regenera los chunks
desde el texto). El 17-dic-2026 había 1,086 documentos así.

Cómo (un documento a la vez, nada sin verificación):
  - toma los candidatos del dump cuyo chunk actual sea ya el texto restaurado
    y cuyo documento tenga texto sin ese trozo;
  - la pieza que hoy saca el troceador de documentos.texto con ese ordinal debe
    dar EXACTAMENTE el hash de lo que dejó la limpieza vieja (si no, se
    reconstruye ese texto quitando las líneas de números y se comprueba el
    hash igual); ese trozo debe aparecer una sola vez en el texto;
  - lo sustituye por el texto restaurado del dump y vuelve a trocear;
  - si una sola pieza del documento no se puede coser, el documento no se toca;
  - comprueba que cada línea de números del texto nuevo está en los chunks
    nuevos; escribe texto y chunks en una misma transacción, sólo si el texto
    no cambió entre medias (md5). No mueve updated_at (igual que coser).

Uso (en 162):
  coser_chunks_exactos.py                 # sólo cuenta y muestra ejemplos
  coser_chunks_exactos.py --aplicar       # escribe
"""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import sys
import time

sys.path.insert(0, "/opt/aijusticia/engine")
sys.path.insert(0, "/opt/aijusticia/engine/scripts/quality")
import psycopg  # noqa: E402

from ai_justicia.config import settings  # noqa: E402
import restaurar_numeros as rn  # noqa: E402  (candidatos y la limpieza vieja)
import retranchar_leyes as rl  # noqa: E402  (mismo troceo y articulo_num)

CANDIDATOS = rn.CANDIDATOS
RE_LINEA_NUM = rn.RE_PAGINA_NUM


def sha(t: str) -> str:
    return hashlib.sha1(t.encode("utf-8")).hexdigest()


def lineas_de_numeros(t: str) -> collections.Counter:
    return collections.Counter(m.group(0).strip() for m in RE_LINEA_NUM.finditer(t))


def sin_lineas_de_numeros(t: str) -> str:
    """El texto restaurado, pasado otra vez por los pasos finales de la limpieza vieja."""
    t = RE_LINEA_NUM.sub("", t)
    t = rn.RE_GUION.sub(r"\1\2", t)
    t = rn.RE_ESPACIOS.sub(" ", t)
    t = rn.RE_LINEA_SP.sub("", t)
    t = rn.RE_SALTOS.sub("\n\n", t)
    t = rn.RE_ART_MIN.sub(r"Artículo \1", t)
    return t.strip("\n").strip() if t != t.strip("\n") else t


def coser_documento(texto: str, fuente: str, cands: dict) -> tuple | None:
    """cands: {ordinal: (hash_viejo, texto_restaurado)}. Devuelve (texto_nuevo, cosidas) o None."""
    nuevo, cosidas = texto, 0
    for o, (h, n) in sorted(cands.items()):
        if n in nuevo:                       # otra pieza cosida ya lo dejó dentro
            continue
        piezas = rl.trocear(fuente, nuevo)     # [(ordinal, texto, articulo_num)]
        viejo = None
        if o < len(piezas) and sha(piezas[o][1]) == h:
            viejo = piezas[o][1]
        else:
            reconstruido = sin_lineas_de_numeros(n)
            if sha(reconstruido) == h:
                viejo = reconstruido
        if viejo is None or nuevo.count(viejo) != 1:
            return None
        nuevo = nuevo.replace(viejo, n)
        cosidas += 1
    return (nuevo, cosidas) if cosidas else None


def main() -> int:
    ap = argparse.ArgumentParser(description="Cose en el texto las líneas devueltas a chunks de documentos con texto")
    ap.add_argument("--aplicar", action="store_true", help="escribe (por defecto sólo cuenta)")
    ap.add_argument("--ejemplos", type=int, default=3, help="cuántos ejemplos muestra")
    opts = ap.parse_args()
    t0 = time.time()
    res = collections.Counter()

    with psycopg.connect(settings.psycopg_dsn) as conn:
        cur = conn.cursor()
        cur.execute("SET statement_timeout = '5min'")

        # 1) qué candidatos tienen ya en el chunk el texto restaurado
        cand: dict[int, dict[int, str]] = collections.defaultdict(dict)   # documento → {ordinal: hash_restaurado}
        with gzip.open(CANDIDATOS, "rt", encoding="utf-8") as fh:
            for linea in fh:
                c = json.loads(linea)
                if c["o"] is not None:
                    cand[c["d"]][c["o"]] = sha(c["n"])
        pares = [(d, o) for d, v in cand.items() for o in v]
        print(f"candidatos: {len(pares):,} chunks de {len(cand):,} documentos ({time.time()-t0:.0f}s)", flush=True)
        con_lineas: set[tuple[int, int]] = set()
        for k in range(0, len(pares), 5000):
            lote = pares[k:k + 5000]
            filas = cur.execute(
                "SELECT c.documento_id, c.ordinal, c.texto FROM unnest(%s::bigint[], %s::int[]) AS v(d, o) "
                "JOIN documentos_chunks c ON c.documento_id = v.d AND c.ordinal = v.o",
                ([d for d, _ in lote], [o for _, o in lote])).fetchall()
            for d, o, texto in filas:
                if sha(texto) == cand[d][o]:
                    con_lineas.add((d, o))
        print(f"chunks que ya tienen las líneas: {len(con_lineas):,} de {len({d for d, _ in con_lineas}):,} "
              f"documentos ({time.time()-t0:.0f}s)", flush=True)
        del cand

        # 2) el texto restaurado de ésos
        trabajo: dict[int, dict[int, tuple[str, str]]] = collections.defaultdict(dict)
        with gzip.open(CANDIDATOS, "rt", encoding="utf-8") as fh:
            for linea in fh:
                c = json.loads(linea)
                if c["o"] is not None and (c["d"], c["o"]) in con_lineas:
                    trabajo[c["d"]][c["o"]] = (c["h"], c["n"])
        del con_lineas

        # 3) documento por documento
        for n, (d, cands) in enumerate(sorted(trabajo.items()), 1):
            fila = cur.execute("SELECT texto, fuente, titulo, md5(texto) FROM documentos WHERE id = %s",
                               (d,)).fetchone()
            if not fila:
                res["documento_ya_no_existe"] += 1
                continue
            texto, fuente, titulo, md5 = fila
            if not texto:
                res["sin texto (ahí las líneas viven en los chunks)"] += 1
                continue
            faltan = {o: v for o, v in cands.items() if v[1] not in texto}
            if not faltan:
                res["ya consistente"] += 1
                continue
            cosido = coser_documento(texto, fuente, faltan)
            if cosido is None:
                res["no se puede coser entero (no se toca)"] += 1
                res["  trozos que se quedan sólo en el chunk"] += len(faltan)
                if res["no se puede coser entero (no se toca)"] <= opts.ejemplos:
                    print(f"  NO SE PUEDE: doc {d} ({fuente}) «{str(titulo)[:50]}» · {len(faltan)} trozos", flush=True)
                continue
            nuevo, cosidas = cosido
            piezas = rl.trocear(fuente, nuevo)
            lin_texto = lineas_de_numeros(nuevo)
            lin_chunks: collections.Counter = collections.Counter()
            for _, t, _ in piezas:
                lin_chunks.update(lineas_de_numeros(t))
            if any(lin_chunks[k] < lin_texto[k] for k in lin_texto):
                res["verificación falló (no se toca)"] += 1
                continue
            ganadas = sum(lin_texto.values()) - sum(lineas_de_numeros(texto).values())
            if not opts.aplicar:
                res["cosible"] += 1
                res["  trozos cosibles"] += cosidas
                res["  líneas por devolver"] += ganadas
            else:
                cur.execute("UPDATE documentos SET texto = %s WHERE id = %s AND md5(texto) = %s", (nuevo, d, md5))
                if cur.rowcount != 1:
                    conn.rollback()
                    res["cambió entre medio (no se toca)"] += 1
                    continue
                cur.execute("DELETE FROM documentos_chunks WHERE documento_id = %s", (d,))
                cur.executemany(
                    "INSERT INTO documentos_chunks (documento_id, ordinal, texto, embedding, articulo_num) "
                    "VALUES (%s, %s, %s, NULL, %s)", [(d, o, t, a) for o, t, a in piezas])
                conn.commit()
                res["cosido"] += 1
                res["  trozos cosidos"] += cosidas
                res["  líneas devueltas"] += ganadas
            if res["cosible"] + res["cosido"] <= opts.ejemplos:
                print(f"  {'COSIDO' if opts.aplicar else 'cosible'}: doc {d} ({fuente}) «{str(titulo)[:50]}» · "
                      f"{cosidas} trozos, {ganadas} líneas, {len(piezas)} chunks", flush=True)
            if n % 100 == 0:
                print(f"  … {n:,} documentos ({time.time()-t0:.0f}s)", flush=True)

    print(f"{'APLICADO' if opts.aplicar else 'SIN ESCRIBIR'} en {time.time()-t0:.0f}s", flush=True)
    for k in sorted(res):
        print(f"  {k}: {res[k]:,}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

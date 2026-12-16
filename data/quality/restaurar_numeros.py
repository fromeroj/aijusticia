#!/usr/bin/env python3
"""Restaura líneas de sólo números que la limpieza borró (folios Y celdas de tablas).

Hasta el 15-dic-2026 `limpiar()` de limpieza_profunda.py borraba toda línea que
sólo contenía un número ("es un folio de página"). En gacetas, ordenamientos y
leyes también son datos: años modelo, claves de partida, columnas numéricas. El
barrido completo de las noches 15 y 16 pasó por los documentos con id ≤ 3,175,029.

Fuente de la verdad: el dump ANTERIOR a ese barrido (04:00 del 15-dic). Para cada
texto original con líneas de sólo números:
    nuevo = limpiar(original)          # la limpieza de hoy, sin esa regla
    viejo = limpiar_vieja(original)    # la de entonces, con la regla
Sólo se escribe si el texto que hay AHORA en la base es EXACTAMENTE `viejo`
(prueba de que lo único que le pasó fue esa limpieza) y si `nuevo` es distinto.
Si el texto actual es otra cosa (re-ingerido después, tocado a mano) no se toca.
Lo que limpiar_vieja ya había borrado ANTES del 15-dic no está en este dump.

Fases (para acotar el tiempo):
  --fase extraer   recorre el dump y deja los candidatos en
                   /opt/aijusticia/restauracion/candidatos.jsonl.gz. De paso
                   cuenta, por fuente, cuántos chunks del dump traían líneas de
                   sólo números y cuántos parecían tablas (dimensiona el daño).
  --fase aplicar   lee los candidatos y actualiza la base. Reanudable (guarda
                   hasta qué línea llegó). SIN --aplicar sólo cuenta (ensayo).
  --solo-leyes     extraer sólo OrdenJuridico, GacetaEstatal, LeyesBiblio y LexMX
  --limite N       aplicar: procesar cuando mucho N candidatos

Uso (en 162, bajo el tope de memoria del mantenimiento):
  restaurar_numeros.py --fase extraer --solo-leyes
  restaurar_numeros.py --fase aplicar               # ensayo: sólo cuenta
  restaurar_numeros.py --fase aplicar --aplicar
"""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone

sys.path.insert(0, "/opt/aijusticia/engine")
sys.path.insert(0, "/opt/aijusticia/data/quality")
from ai_justicia.config import settings  # noqa: E402
from limpieza_profunda import (  # noqa: E402
    MOJI, RE_ART_MIN, RE_CONTROL, RE_ESPACIOS, RE_GUION, RE_LINEA_SP, RE_MOJIBAKE,
    RE_PAGINA, RE_SALTOS, limpiar)
import psycopg  # noqa: E402

FUENTES_LEY = ("OrdenJuridico", "GacetaEstatal", "LeyesBiblio", "LexMX")
DIR = "/opt/aijusticia/restauracion"
DUMP = f"{DIR}/PRE_BARRIDO.sql.gz"
CANDIDATOS = f"{DIR}/candidatos.jsonl.gz"
AVANCE = f"{DIR}/aplicado_hasta.txt"
DUMP_INICIO = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)
LOTE = 200

RE_PAGINA_NUM = re.compile(r"(?m)^\s*\d{1,4}\s*$")
# la misma línea, pero dentro del dump de pg_dump: los saltos van como "\n" literal
RE_NUM_EN_DUMP = re.compile(r'(?:(?<=\\n)|\A) *(?:\\t)*\d{1,4} *(?:\\t)*(?=\\n|\Z)')
_DESCAPE = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "\\": "\\"}


def descape(s: str) -> str:
    """Texto tal como estaba en la base a partir de una fila COPY de pg_dump."""
    if "\\" not in s:
        return s
    return re.sub(r"\\(.)", lambda m: _DESCAPE.get(m.group(1), m.group(1)), s)


def limpiar_vieja(t: str) -> str:
    """limpiar() tal como era hasta el 15-dic-2026 (con la regla de líneas de sólo números)."""
    if not t:
        return t
    for k, v in MOJI.items():
        if k in t:
            t = t.replace(k, v)
    if RE_MOJIBAKE.search(t):
        t = RE_MOJIBAKE.sub(" ", t)
    t = RE_CONTROL.sub("", t)
    t = unicodedata.normalize("NFC", t)
    t = t.replace("\ufffd", "")
    t = RE_PAGINA.sub("", t)
    t = RE_PAGINA_NUM.sub("", t)
    t = RE_GUION.sub(r"\1\2", t)
    t = RE_ESPACIOS.sub(" ", t)
    t = RE_LINEA_SP.sub("", t)
    t = RE_SALTOS.sub("\n\n", t)
    t = RE_ART_MIN.sub(r"Artículo \1", t)
    return t.strip("\n").strip() if t != t.strip("\n") else t


def extraer(solo_leyes: bool) -> int:
    con_numeros, tipo_tabla = collections.Counter(), collections.Counter()
    escritos = docs = chunks = 0
    fuente_de: dict[int, str] = {}
    seccion = cols = None
    t0 = time.time()
    with gzip.open(DUMP, "rt", encoding="utf-8", errors="replace") as f, \
            gzip.open(CANDIDATOS, "wt", encoding="utf-8") as out:
        for linea in f:
            if linea.startswith("COPY "):
                m = re.match(r"COPY (\S+) \(([^)]*)\)", linea)
                seccion = m.group(1).split(".")[-1] if m else None
                cols = [c.strip() for c in m.group(2).split(",")] if m else None
                print(f"  sección {seccion} ({time.time()-t0:.0f}s)", flush=True)
                continue
            if linea.startswith("\\."):
                seccion = None
                continue
            if seccion not in ("documentos", "documentos_chunks"):
                continue
            p = linea.rstrip("\n").split("\t")
            if seccion == "documentos":
                did = int(p[0])
                fuente_de[did] = p[cols.index("fuente")]
                if solo_leyes and fuente_de[did] not in FUENTES_LEY:
                    continue
                texto = descape(p[cols.index("texto")])
                if not RE_PAGINA_NUM.search(texto):
                    continue
                ordinal, docs = None, docs + 1
            else:
                did = int(p[0])
                fuente = fuente_de.get(did, "?")
                crudo = p[cols.index("texto")]
                k = sum(1 for _ in RE_NUM_EN_DUMP.finditer(crudo))
                if not k:
                    continue
                con_numeros[fuente] += 1
                if k >= 5 or (k >= 3 and k / (crudo.count("\\n") + 1) >= 0.25):
                    tipo_tabla[fuente] += 1
                if solo_leyes and fuente not in FUENTES_LEY:
                    continue
                texto, ordinal = descape(crudo), int(p[cols.index("ordinal")])
                chunks += 1
            nuevo, viejo = limpiar(texto), limpiar_vieja(texto)
            if nuevo == viejo:
                continue
            out.write(json.dumps({"d": did, "o": ordinal, "n": nuevo,
                                  "h": hashlib.sha1(viejo.encode("utf-8")).hexdigest()},
                                 ensure_ascii=False) + "\n")
            escritos += 1
            if escritos % 20000 == 0:
                print(f"  … {escritos:,} candidatos ({time.time()-t0:.0f}s)", flush=True)
    print("EXTRACCIÓN LISTA "
          f"({time.time()-t0:.0f}s) · textos con líneas de sólo números: "
          f"{docs:,} documentos y {chunks:,} chunks de leyes · candidatos escritos: {escritos:,}",
          flush=True)
    print("Chunks del dump (todo el corpus) con líneas de sólo números / de tipo tabla, por fuente:")
    for fuente, n in con_numeros.most_common():
        print(f"  {fuente:20s} {n:>9,} / {tipo_tabla[fuente]:>8,}", flush=True)
    return 0


def aplicar(escribir: bool, limite: int | None, solo: str) -> int:
    # el avance se guarda por filtro: "documentos" pasa de largo los chunks y
    # viceversa; con un solo contador el segundo pase no tendría nada que hacer
    avance = AVANCE.replace(".txt", f"_{solo}.txt")
    hechas = int(open(avance).read()) if os.path.exists(avance) else 0
    res: collections.Counter = collections.Counter()
    vistos = 0
    t0 = time.time()
    with gzip.open(CANDIDATOS, "rt", encoding="utf-8") as f, \
            psycopg.connect(settings.psycopg_dsn) as conn:
        cur = conn.cursor()
        cur.execute("SET statement_timeout = '120s'")
        i = hechas - 1
        for i, linea in enumerate(f):
            if i < hechas:
                continue
            c = json.loads(linea)
            if solo == "documentos" and c["o"] is not None:
                continue
            if solo == "chunks" and c["o"] is None:
                continue
            if limite is not None and vistos >= limite:
                break
            c = json.loads(linea)
            vistos += 1
            if c["o"] is None:
                cur.execute("SELECT texto, updated_at FROM documentos WHERE id = %s", (c["d"],))
                fila = cur.fetchone()
            else:
                cur.execute("SELECT c.texto, d.updated_at FROM documentos_chunks c "
                            "JOIN documentos d ON d.id = c.documento_id "
                            "WHERE c.documento_id = %s AND c.ordinal = %s", (c["d"], c["o"]))
                fila = cur.fetchone()
            if not fila:
                res["ya_no_existe"] += 1
            elif fila[1] >= DUMP_INICIO:
                res["documento_tocado_después_del_dump"] += 1
            elif hashlib.sha1(fila[0].encode("utf-8")).hexdigest() == c["h"]:
                if not escribir:
                    res["restaurable"] += 1
                else:
                    if c["o"] is None:
                        cur.execute("UPDATE documentos SET texto = %s WHERE id = %s AND texto = %s",
                                    (c["n"], c["d"], fila[0]))
                    else:
                        cur.execute("UPDATE documentos_chunks SET texto = %s "
                                    "WHERE documento_id = %s AND ordinal = %s AND texto = %s",
                                    (c["n"], c["d"], c["o"], fila[0]))
                    res["restaurado" if cur.rowcount == 1 else "cambió_entre_medio"] += 1
            elif fila[0] == c["n"]:
                res["ya_estaba_bien"] += 1
            else:
                res["otro_cambio_(no_se_toca)"] += 1
            if vistos % LOTE == 0:
                conn.commit()
                if escribir:
                    with open(avance, "w") as av:
                        av.write(str(i + 1))
                print(f"  … {vistos:,} vistos ({time.time()-t0:.0f}s) · "
                      + " · ".join(f"{k}={v:,}" for k, v in res.items()), flush=True)
        conn.commit()
        if escribir:
            with open(avance, "w") as av:
                av.write(str(i + 1 if vistos else hechas))
    modo = "APLICADO" if escribir else "ENSAYO (no se escribió nada)"
    print(f"{modo} [{solo}] en {time.time()-t0:.0f}s · candidatos vistos: {vistos:,} "
          f"(desde la línea {hechas:,})", flush=True)
    for k, v in res.items():
        print(f"  {k}: {v:,}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Restaura líneas de sólo números borradas por la limpieza")
    ap.add_argument("--fase", required=True, choices=["extraer", "aplicar"])
    ap.add_argument("--solo-leyes", action="store_true", help="extraer: sólo fuentes de leyes")
    ap.add_argument("--aplicar", action="store_true", help="aplicar: escribir (sin esto sólo cuenta)")
    ap.add_argument("--limite", type=int, default=None, help="aplicar: procesar cuando mucho N candidatos")
    ap.add_argument("--solo", default="todo", choices=["todo", "documentos", "chunks"],
                    help="aplicar: sólo textos de documentos o sólo chunks")
    opts = ap.parse_args()
    return extraer(opts.solo_leyes) if opts.fase == "extraer" else aplicar(opts.aplicar, opts.limite, opts.solo)


if __name__ == "__main__":
    sys.exit(main())

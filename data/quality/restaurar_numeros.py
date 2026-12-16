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
  --fase coser     para los documentos que SÍ tienen texto. La limpieza
                   incremental de antes del 15-dic ya les había quitado las
                   líneas a documentos.texto: sólo quedan en los chunks del dump
                   (467,479 chunks de 23,512 documentos). Como el re-troceo
                   regenera los chunks desde documentos.texto, hay que coserlas
                   ahí primero o se perderían otra vez. Toma cada corrida de
                   líneas de números con sus líneas vecinas y la vuelve a poner
                   entre esas dos líneas, en orden. Sólo INSERTA líneas; si un
                   punto no encaja el documento no se toca.
  --solo-leyes     extraer sólo OrdenJuridico, GacetaEstatal, LeyesBiblio y LexMX
  --limite N       aplicar / coser: procesar cuando mucho N candidatos o documentos

Uso (en 162, bajo el tope de memoria del mantenimiento):
  restaurar_numeros.py --fase extraer --solo-leyes
  restaurar_numeros.py --fase aplicar               # ensayo: sólo cuenta
  restaurar_numeros.py --fase aplicar --aplicar
  restaurar_numeros.py --fase coser                 # ensayo
  restaurar_numeros.py --fase coser --aplicar

Orden de todo (pasos 6 del mantenimiento): coser → aplicar documentos →
re-trocear (retranchar_leyes.py) → aplicar chunks (los de documentos sin texto).
"""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import os
import re
import shutil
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

# --- coser (ver --fase coser) ---------------------------------------------------
COSIDO_AVANCE = f"{DIR}/cosido_avance.txt"    # "<cubeta>:<último id hecho>"
COSIDO_LISTO = f"{DIR}/cosido_listo.txt"      # existe cuando ya no hay nada que coser
CUBETAS = f"{DIR}/coser_cubetas"              # candidatos de chunks repartidos por documento
N_CUBETAS = 32
RE_LINEA_NUM = re.compile(r"\s*\d{1,4}\s*")
FRAGMENTO = 60      # con cuántos caracteres de la línea vecina se ancla un punto
ANCLA_MINIMA = 4    # una vecina más corta que esto no sirve de ancla
UMBRAL_SOLAPE = 160  # el solape real de las ventanas del troceador viejo es de 150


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


def puntos_de(texto_chunk: str) -> list[tuple]:
    """Lo que hay que coser de un chunk, en orden: (posición de la corrida dentro
    del chunk, línea de arriba, corrida de líneas de sólo números, línea de
    abajo, trozo exacto). La línea de arriba/abajo viene como (texto, cortada por
    el borde de la ventana). Dos corridas separadas sólo por renglones vacíos son
    una sola. El trozo exacto es lo que había en el chunk entre la línea de
    arriba y la de abajo, renglones vacíos incluidos: al coser se pone tal cual
    (la limpieza vieja dejó un renglón vacío donde quitó cada número)."""
    lineas = texto_chunk.split("\n")
    es_numero = [bool(l.strip()) and RE_LINEA_NUM.fullmatch(l) is not None for l in lineas]
    offsets, acum = [], 0
    for l in lineas:
        offsets.append(acum)
        acum += len(l) + 1
    puntos, arriba, k_arriba, i = [], None, -1, 0
    while i < len(lineas):
        if not es_numero[i]:
            if lineas[i].strip():
                arriba, k_arriba = (lineas[i], i == 0), i
            i += 1
            continue
        j = i
        while j < len(lineas) and (not lineas[j].strip() or es_numero[j]):
            j += 1
        corrida = [lineas[k].strip() for k in range(i, j) if es_numero[k]]
        k_abajo = next((k for k in range(j, len(lineas)) if lineas[k].strip()), None)
        abajo = (lineas[k_abajo], k_abajo == len(lineas) - 1) if k_abajo is not None else None
        trozo = "\n".join(lineas[(k_arriba + 1 if k_arriba >= 0 else 0):(k_abajo if k_abajo is not None else len(lineas))])
        puntos.append((offsets[i], arriba, corrida, abajo, trozo))
        i = j
    return puntos


def _fin_linea(t, pos):
    fin = t.find("\n", pos)
    return len(t) if fin < 0 else fin


def _sig_no_vacia(t, pos):
    """Inicio de la primera línea no vacía en o después de `pos`; -1 si no hay."""
    while pos < len(t):
        fin = _fin_linea(t, pos)
        if t[pos:fin].strip():
            return pos
        pos = fin + 1
    return -1


def _linea_arriba(t, inicio):
    """La última línea no vacía que termina antes de `inicio` (inicio de línea); '' si no hay."""
    fin = inicio - 1
    while fin > 0:
        ls = t.rfind("\n", 0, fin) + 1
        if t[ls:fin].strip():
            return t[ls:fin]
        fin = ls - 1
    return ""


def _fin_linea_con(t, frag, desde):
    """Fin de la primera línea (en o después de `desde`) que TERMINA en `frag`; -1 si no hay."""
    while True:
        i = t.find(frag, desde)
        if i < 0:
            return -1
        fin = i + len(frag)
        if fin == len(t) or t[fin] == "\n":
            return fin
        desde = i + 1


def _inicio_linea_con(t, frag, desde):
    """Inicio de la primera línea (en o después de `desde`) que EMPIEZA con `frag`; -1 si no hay."""
    while True:
        i = t.find(frag, desde)
        if i < 0:
            return -1
        if i == 0 or t[i - 1] == "\n":
            return i
        desde = i + 1


def _es_la_linea(linea, texto, frag, cortada=False, lado="abajo"):
    """Si `linea` es la línea `texto`. EXACTA siempre que la línea cabe entera en
    el ancla: "500,000" NO es "3,500,000" (16-dic-2026: se aceptaba cualquier
    línea que TERMINARA en el ancla y los ceros de una tabla cayeron en la fila
    de arriba). Si es más larga que el ancla, coincide por el principio si es la
    línea de abajo o por el final si es la de arriba; y si el borde de la
    ventana la cortó, sólo hasta donde llega."""
    linea = linea.strip()
    if lado == "arriba":
        return linea.endswith(frag)
    if cortada:
        return linea.startswith(texto)
    return linea == texto if len(texto) <= len(frag) else linea.startswith(frag)


def _donde_esta_corrida(t, p, corrida):
    """Si a partir de la línea `p` están ya las líneas de la corrida (separadas o
    no por renglones vacíos), devuelve el fin de la última; si no, -1."""
    for k, num in enumerate(corrida):
        if t[p:_fin_linea(t, p)].strip() != num:
            return -1
        if k < len(corrida) - 1:
            p = _sig_no_vacia(t, _fin_linea(t, p) + 1)
            if p < 0:
                return -1
    return _fin_linea(t, p)


def _saltos_iniciales(trozo):
    """Cuántos saltos de línea trae el trozo al principio (renglones vacíos antes del número)."""
    return len(trozo) - len(trozo.lstrip("\n"))


def _parentesco(r, corrida):
    """Cómo es `corrida` (ventana siguiente) respecto de `r` (ya cosida, de la
    ventana anterior): 'igual' (es su final), 'sigue' (la anterior se acabó
    dentro de la corrida), 'corte_al_final' (a la mitad de su último número),
    'corte_al_inicio' (la siguiente empieza a la mitad del número `corte`), o
    None si no tienen que ver. Devuelve (tipo, índice)."""
    n = len(r)
    if len(corrida) <= n and r[-len(corrida):] == corrida:
        return "igual", 0
    if len(corrida) >= n and r[:-1] == corrida[:n - 1]:
        if len(corrida) > n and corrida[n - 1] == r[-1]:
            return "sigue", 0
        if corrida[n - 1] != r[-1] and corrida[n - 1].startswith(r[-1]):
            return "corte_al_final", 0
    for i in range(n):
        if (len(r[i]) > len(corrida[0]) and r[i].endswith(corrida[0])
                and r[i + 1:] == corrida[1:1 + n - i - 1]):
            return "corte_al_inicio", i
    return None, 0


def coser_texto(t: str, puntos: list[tuple], orillas: tuple = (0, 0)):
    """Cose los puntos en el texto, en orden. Sólo INSERTA líneas, cada una entre
    sus dos líneas vecinas; si alguna no encaja devuelve None (no se escribe nada).
    Devuelve (texto, contador). `puntos` trae, ordenados, tuplas de
    (ordinal del chunk, posición en el chunk, línea de arriba, corrida, línea de abajo).
    `orillas` = (ordinal del primer y del último chunk del documento)."""
    cursor, res = 0, collections.Counter()
    # lo último cosido: (ordinal del chunk, inicio de la corrida, corrida)
    recientes: list[tuple] = []

    def encaja(inicio, corrida, fa, fb):
        """Si en `inicio` está la corrida `corrida` y sus vecinas son ésas."""
        sig = _sig_no_vacia(t, inicio + len("\n".join(corrida)) + 1)
        return ((not fa or _es_la_linea(_linea_arriba(t, inicio), a_txt, fa, a_cortada, "arriba"))
                and (not fb or (sig >= 0 and _es_la_linea(t[sig:_fin_linea(t, sig)], b_txt, fb, b_cortada))))

    def registrar(ordinal, inicio, corrida):
        recientes.append((ordinal, inicio, corrida))
        del recientes[:-8]

    for ordinal, offset, arriba, corrida, abajo, trozo in puntos:
        len_t = len(t)
        a_txt, a_cortada = arriba if arriba else ("", False)
        a_txt = a_txt.strip()
        b_txt, b_cortada = abajo if abajo else ("", False)
        b_txt = b_txt.strip()
        fa = a_txt[-FRAGMENTO:]
        fb = b_txt[:FRAGMENTO:]
        # Un punto sin línea de abajo (venía al final de su chunk) no se puede
        # comprobar, y con líneas repetidas cae en la de arriba equivocada. La
        # ventana siguiente lo trae completo (se solapan), así que sólo se usa
        # de un lado en el primer y en el último chunk del documento. (Se probó
        # admitirlo cuando la línea de arriba es única en lo que queda del
        # documento: entraban 24 documentos más pero 16,000 líneas menos.)
        if not b_txt and ordinal != orillas[1]:
            res["sin_abajo_(lo trae la ventana siguiente)"] += 1
            continue
        if not a_txt and ordinal != orillas[0]:
            res["sin_arriba_(lo trae la ventana anterior)"] += 1
            continue
        # Por cuál vecina se busca: una línea corta (|, "y", "a)") sirve para
        # COMPROBAR pero no para buscar, salvo que no haya otra.
        if a_txt and (len(a_txt) >= ANCLA_MINIMA or b_txt):
            busca = "arriba"
        elif b_txt and (len(b_txt) >= ANCLA_MINIMA or a_txt):
            busca = "abajo"
        else:
            busca = None
        # Las ventanas del troceador viejo se solapan 150 caracteres y el trozo de
        # solape viene en dos chunks. Un punto del principio de una ventana puede
        # ser uno ya cosido por la ventana anterior: entero, o cortado por el
        # borde del chunk (a mitad de la corrida o a mitad del número).
        if offset < UMBRAL_SOLAPE:
            repetido = False
            for k in range(len(recientes) - 1, -1, -1):
                ord0, ini, r = recientes[k]
                if ord0 >= ordinal:
                    continue        # de la misma ventana nunca es un duplicado de solape
                fin_r = ini + len("\n".join(r))
                n = len(r)
                parentesco, corte = _parentesco(r, corrida)
                if parentesco == "igual" and encaja(
                        ini + (len("\n".join(r[:n - len(corrida)])) + 1 if len(corrida) < n else 0),
                        corrida, fa, fb):
                    res["duplicadas"] += 1
                    repetido = True
                    break
                if parentesco in ("sigue", "corte_al_final") and encaja(ini, r, fa, ""):
                    # la ventana anterior se acabó dentro de la corrida, o a la
                    # mitad de su último número
                    if parentesco == "sigue":
                        nuevas = corrida[n:]
                        t = t[:fin_r] + "\n" + "\n".join(nuevas) + t[fin_r:]
                    else:
                        nuevas = corrida[n - 1:]
                        ini_ultimo = ini + (len("\n".join(r[:-1])) + 1 if n > 1 else 0)
                        t = t[:ini_ultimo] + "\n".join(nuevas) + t[fin_r:]
                        nuevas = nuevas[1:]
                    if fb:
                        sig = _sig_no_vacia(t, ini + len("\n".join(corrida)) + 1)
                        if sig < 0 or not t.startswith(fb, sig):
                            return None
                    res["cosidas"] += len(nuevas)
                    recientes[k] = (ord0, ini, corrida)
                    repetido = True
                    break
                if parentesco == "corte_al_inicio" and encaja(ini, r, "", fb):
                    # esta ventana empieza dentro de la corrida, a la mitad de un número
                    cola = corrida[n - corte:]
                    if cola:
                        t = t[:fin_r] + "\n" + "\n".join(cola) + t[fin_r:]
                        recientes[k] = (ord0, ini, r + cola)
                        res["cosidas"] += len(cola)
                    else:
                        res["duplicadas"] += 1
                    repetido = True
                    break
            if repetido:
                cursor += len(t) - len_t   # pudo coser antes del cursor
                continue
        if busca == "arriba":
            # la línea de arriba puede repetirse: se busca una tras la que siga
            # la de abajo (o la corrida, si ya estaba)
            desde = cursor
            while True:
                fin_a = _fin_linea_con(t, fa, desde)
                if fin_a < 0:
                    return None
                if not _es_la_linea(t[t.rfind("\n", 0, fin_a) + 1:fin_a], a_txt, fa, a_cortada, "arriba"):
                    desde = fin_a + 1
                    continue
                p = _sig_no_vacia(t, fin_a + 1)
                ya_estaba = p >= 0 and RE_LINEA_NUM.fullmatch(t[p:_fin_linea(t, p)])
                if ya_estaba:
                    fin = _donde_esta_corrida(t, p, corrida)
                    if fin >= 0:
                        break
                elif (p < 0 and not b_txt) or (p >= 0 and (not b_txt or _es_la_linea(
                        t[p:_fin_linea(t, p)], b_txt, fb, b_cortada))):
                    break
                desde = fin_a + 1
            if ya_estaba:
                res["ya_estaban"] += len(corrida)
                registrar(ordinal, p, corrida)
                cursor = fin + 1
                continue
            # el trozo exacto del chunk ocupa el lugar de los renglones vacíos
            # que la limpieza dejó; la corrida empieza donde el trozo tenga el
            # primer número
            if p >= 0 and b_txt:
                t = t[:fin_a] + "\n" + trozo + "\n" + t[p:]
            else:
                t = t[:fin_a] + "\n" + trozo + t[fin_a:]
            inicio = fin_a + 1 + _saltos_iniciales(trozo)      # donde empieza la línea del primer número
        elif busca == "abajo":
            # la línea de abajo puede repetirse: se busca una a la que le siga la de arriba
            desde = cursor
            while True:
                p = _inicio_linea_con(t, fb, desde)
                if p < 0:
                    return None
                if not a_txt or _es_la_linea(_linea_arriba(t, p), a_txt, fa, a_cortada, "arriba"):
                    break
                desde = _fin_linea(t, p) + 1
            t = t[:p] + trozo + "\n" + t[p:]
            inicio = p + _saltos_iniciales(trozo)
        else:
            res["sin_ancla"] += 1
            continue
        registrar(ordinal, inicio, corrida)
        cursor = _donde_esta_corrida(t, inicio, corrida) + 1     # tras la última línea de la corrida
        res["cosidas"] += len(corrida)
    return t, res


def coser(escribir: bool, limite: int | None, ejemplos: int) -> int:
    if os.path.exists(COSIDO_LISTO):
        print("nada que coser: ya terminó", flush=True)
        return 0
    t0 = time.time()
    # 1) repartir los candidatos de chunks en cubetas por documento (el archivo no
    #    viene agrupado: cargarlo entero sería medio giga)
    os.makedirs(CUBETAS, exist_ok=True)
    if not os.path.exists(f"{CUBETAS}/repartido"):
        cubetas = [open(f"{CUBETAS}/{c:02d}", "w", encoding="utf-8") for c in range(N_CUBETAS)]
        with gzip.open(CANDIDATOS, "rt", encoding="utf-8") as f:
            for linea in f:
                if '"o": null' in linea:
                    continue
                cubetas[json.loads(linea)["d"] % N_CUBETAS].write(linea)
        for c in cubetas:
            c.close()
        open(f"{CUBETAS}/repartido", "w").close()
        print(f"  candidatos repartidos en {N_CUBETAS} cubetas ({time.time()-t0:.0f}s)", flush=True)
    desde_cubeta, hasta_id = 0, 0
    if os.path.exists(COSIDO_AVANCE):
        desde_cubeta, hasta_id = (int(x) for x in open(COSIDO_AVANCE).read().split(":"))
        print(f"  reanudando: cubeta {desde_cubeta}, después del id {hasta_id:,}", flush=True)
    res: collections.Counter = collections.Counter()
    res["vistos"] = 0
    corto = False
    for cubeta in range(desde_cubeta, N_CUBETAS):
        por_doc: dict[int, list] = collections.defaultdict(list)
        with open(f"{CUBETAS}/{cubeta:02d}", encoding="utf-8") as f:
            for linea in f:
                x = json.loads(linea)
                por_doc[x["d"]].append((x["o"], x["n"]))
        with psycopg.connect(settings.psycopg_dsn) as conn:
            cur = conn.cursor()
            cur.execute("SET statement_timeout = '120s'")
            for did in sorted(por_doc):
                if cubeta == desde_cubeta and did <= hasta_id:
                    continue
                if limite is not None and res["vistos"] >= limite:
                    corto = True
                    break
                res["vistos"] += 1
                cur.execute("SELECT texto, updated_at FROM documentos WHERE id = %s", (did,))
                fila = cur.fetchone()
                if not fila:
                    res["ya_no_existe"] += 1
                    continue
                texto, actualizado = fila
                if not texto:
                    res["sin_texto_(van por los chunks)"] += 1
                    continue
                if actualizado >= DUMP_INICIO:
                    res["tocado_después_del_dump"] += 1
                    continue
                cur.execute("SELECT min(ordinal), max(ordinal) FROM documentos_chunks WHERE documento_id = %s",
                            (did,))
                orillas = cur.fetchone() or (0, 0)
                chunks = sorted(por_doc[did])
                puntos = [(o, *p) for o, n in chunks for p in puntos_de(n)]
                r = coser_texto(texto, puntos, orillas)
                if r is None:
                    res["no_encaja_(no se toca)"] += 1
                    continue
                nuevo, cuenta = r
                if nuevo == texto:
                    res["ya_estaba_bien"] += 1
                    continue
                # Comprobación fuerte: cada chunk del dump es un trozo seguido del
                # texto original, así que tiene que quedar LITERALMENTE dentro del
                # texto cosido. Si uno no está, algo quedó fuera de lugar: no se toca.
                normal = re.sub(r"\s+", " ", nuevo)
                fuera = sum(1 for _, n_ in chunks
                            if n_ not in nuevo and re.sub(r"\s+", " ", n_) not in normal)
                res["chunks_del_dump"] += len(chunks)
                res["chunks_fuera_de_lugar"] += fuera
                if fuera:
                    res["documento_con_chunks_fuera_(no se toca)"] += 1
                    continue
                # lo cosido son exactamente las líneas de números nuevas
                if (sum(1 for _ in RE_PAGINA_NUM.finditer(nuevo))
                        - sum(1 for _ in RE_PAGINA_NUM.finditer(texto)) != cuenta["cosidas"]):
                    res["inconsistente_(no se toca)"] += 1
                    continue
                if escribir:
                    cur.execute("UPDATE documentos SET texto = %s WHERE id = %s AND md5(texto) = %s",
                                (nuevo, did, hashlib.md5(texto.encode("utf-8")).hexdigest()))
                    conn.commit()
                    res["cosido" if cur.rowcount == 1 else "cambió_entre_medio"] += 1
                    with open(COSIDO_AVANCE, "w") as av:
                        av.write(f"{cubeta}:{did}")
                else:
                    res["cosible"] += 1
                for k, v in cuenta.items():
                    res[k] += v
                if res["cosible"] + res["cosido"] <= ejemplos:
                    _imprimir_ejemplo(did, texto, nuevo)
                if (res["cosible"] + res["cosido"]) % 500 == 0:
                    print(f"  cubeta {cubeta:02d} · {res['vistos']:,} documentos ({time.time()-t0:.0f}s) · "
                          + " · ".join(f"{k}={v:,}" for k, v in res.items() if v), flush=True)
        if escribir and not corto:
            desde_cubeta, hasta_id = cubeta + 1, 0
            with open(COSIDO_AVANCE, "w") as av:
                av.write(f"{desde_cubeta}:{hasta_id}")
    modo = "COSIDO" if escribir else "ENSAYO (no se escribió nada)"
    print(f"{modo} en {time.time()-t0:.0f}s" + (" · CORTADO por --limite" if corto else ""), flush=True)
    for k, v in res.items():
        print(f"  {k}: {v:,}", flush=True)
    if escribir and not corto and not os.path.exists(COSIDO_LISTO):
        open(COSIDO_LISTO, "w").close()
        shutil.rmtree(CUBETAS, ignore_errors=True)
        os.remove(COSIDO_AVANCE)
        print("cosido terminado: nada que coser la próxima vez", flush=True)
    return 0


def _imprimir_ejemplo(did, viejo, nuevo) -> None:
    """Muestra el primer punto cosido de un documento, antes y después."""
    i = len(os.path.commonprefix([viejo, nuevo]))
    print(f"  --- doc {did}: ANTES    {viejo[max(0, i-100):i+130]!r}", flush=True)
    print(f"      DESPUÉS {nuevo[max(0, i-100):i+190]!r}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Restaura líneas de sólo números borradas por la limpieza")
    ap.add_argument("--fase", required=True, choices=["extraer", "aplicar", "coser"])
    ap.add_argument("--solo-leyes", action="store_true", help="extraer: sólo fuentes de leyes")
    ap.add_argument("--aplicar", action="store_true", help="aplicar / coser: escribir (sin esto sólo cuenta)")
    ap.add_argument("--limite", type=int, default=None, help="aplicar / coser: procesar cuando mucho N")
    ap.add_argument("--ejemplos", type=int, default=0, help="coser: mostrar hasta N documentos antes y después")
    ap.add_argument("--solo", default="todo", choices=["todo", "documentos", "chunks"],
                    help="aplicar: sólo textos de documentos o sólo chunks")
    opts = ap.parse_args()
    if opts.fase == "extraer":
        return extraer(opts.solo_leyes)
    if opts.fase == "coser":
        return coser(opts.aplicar, opts.limite, opts.ejemplos)
    return aplicar(opts.aplicar, opts.limite, opts.solo)


if __name__ == "__main__":
    sys.exit(main())

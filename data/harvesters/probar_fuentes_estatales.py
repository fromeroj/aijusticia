#!/usr/bin/env python3
"""Diagnóstico en vivo de las fuentes estatales (GacetaEstatal). NO escribe en la base.

Los errores que guarda ingestion_runs son del 27-ago al 5-sep-2026, del scheduler
que corría en 182; en 162 nunca se programó una fuente estatal. No dicen qué está
pasando hoy. Para cada estado:

  1. lista con SU adapter (el genérico, el dedicado o Playwright si está instalado);
  2. mira también la página del portal con un cliente sin JavaScript: qué ve el
     adapter genérico, cuántos documentos más sólo existen en JavaScript, y si
     hay WAF, una app de una sola página, iframes, paginación o login;
  3. baja hasta 3 documentos de muestra y prueba extraer texto con lo que hay
     en el servidor (pdftotext, antiword, .docx con zipfile).

Escribe una línea JSON por estado y imprime un resumen. Cada estado corre en un
proceso aparte con plazo, para que un sitio colgado no detenga a los demás.

OJO, leído el 17-dic-2026 al repasar los 31 estados:
  - el "veredicto" automático sobre-avisa: marca captcha o WAF porque la página
    contiene la palabra, y da error de SSL en portales cuyo adapter usa
    verify_tls=False. Guíese de las mediciones (docs_adapter, por_tipo,
    muestras), no del veredicto.
  - `docs_adapter` cuenta lo que ve el adapter genérico (href a .pdf/.doc/.docx),
    no las leyes que tiene el portal: una página con leyes en onclick, enlaces
    sin extensión o una página HTML por ley sale en 0.
  - con la sonda entera un PDF grande se pasó del tope de 800M tras 27 estados.
    Estado de México, Jalisco y Yucatán: uno por vez, con MemoryMax=1500M.
  - hay portales que sólo responden a IPs de México (Veracruz, Estado de México):
    desde 162 dan tiempo de espera agotado sin que el portal esté caído.
    Comprobar desde la Mac antes de darlos por muertos.

Uso (en 162; lee la base, no escribe):
  probar_fuentes_estatales.py                      # todos
  probar_fuentes_estatales.py --entidad Durango    # uno
  probar_fuentes_estatales.py --salida /tmp/probar_estatal.jsonl
  # cada estado por separado, con el tope de memoria del mantenimiento:
  systemd-run --scope -p MemoryMax=1500M -p MemorySwapMax=0 nice -n 19 \
    timeout 20m .venv/bin/python -I /opt/aijusticia/data/harvesters/probar_fuentes_estatales.py --entidad Jalisco
"""
from __future__ import annotations

import argparse
import html as html_mod
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urljoin

sys.path.insert(0, "/opt/aijusticia/engine")

import requests  # noqa: E402
import urllib3  # noqa: E402

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

PLAZO_ESTADO_S = 150        # plazo del proceso de cada estado
MUESTRA = 3                 # documentos que se bajan por estado
MAX_LISTADO = 2000          # como mucho se leen del adapter
TOPE_DESCARGA = 40 * 1024 * 1024

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# exactamente la expresión del adapter genérico
RE_ADAPTER = re.compile(r'href="([^"]+\.(?:pdf|doc|docx))"', re.IGNORECASE)
# cualquier documento mencionado en la página: onclick, JavaScript, comillas simples…
RE_CUALQUIERA = re.compile(r"""["'(=\s]((?:https?://|/|\./)?[^"'\s<>()\\]+\.(?:pdf|docx|doc))(?=[?"'\s)>\\]|$)""",
                            re.IGNORECASE)
RE_TITULO = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

WAF = ["sucuri", "cloudflare", "just a moment", "attention required", "access denied",
       "captcha", "incapsula", "imperva", "akamai", "request unsuccessful", "cf-chl",
       "403 forbidden", "proxy has forbidden", "request blocked", "denied access"]
SPA = ["__next_data__", 'id="root"', 'id="app"', "astro-island", "ng-version", "data-reactroot",
       "window.__initial_state__", 'id="__nuxt', "data-server-rendered"]
SECCION = re.compile(r"ley|legisla|normativ|marco jur|reglamento|decreto|ordenamiento|estatuto|c[oó]digo", re.I)
LOGIN = ["iniciar sesi", "iniciar sesi&oacute;n", "type=\"password\"", "login-form", "acceso restringido"]


def _decodificar(contenido: bytes, cabeceras) -> str:
    css = (cabeceras.get("content-type") or "").lower()
    if "charset=" in css:
        try:
            return contenido.decode(css.split("charset=")[-1].split(";")[0].strip(), errors="replace")
        except LookupError:
            pass
    texto = contenido.decode("utf-8", errors="replace")
    if texto.count("\ufffd") > 20:
        return contenido.decode("latin-1", errors="replace")
    return texto


def _normalizar(base, href: str) -> str:
    href = html_mod.unescape(href.strip())
    if href.lower().startswith(("javascript:", "mailto:", "#", "tel:")):
        return ""
    return urljoin(base, href)


def _extraer(contenido: bytes, url: str) -> dict:
    """Extrae texto con lo que hay en el servidor. Devuelve formato, caracteres y error."""
    magic = contenido[:8]
    ext = os.path.splitext(url.split("?")[0].lower())[1]
    formato = ("pdf" if magic.startswith(b"%PDF") else
               "docx" if magic.startswith(b"PK") and ext == ".docx" else
               "doc" if magic.startswith(b"\xd0\xcf\x11\xe0") else
               "html" if magic[:5].lower() == b"<!doc" or magic[:5].lower() == b"<html" else
               {".pdf": "pdf", ".docx": "docx", ".doc": "doc"}.get(ext, "?"))
    try:
        if formato == "pdf":
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
                f.write(contenido)
                ruta = f.name
            try:
                r = subprocess.run(["pdftotext", "-q", ruta, "-"], capture_output=True, timeout=90)
                texto = r.stdout.decode("utf-8", errors="replace")
            finally:
                os.unlink(ruta)
            if len(texto.strip()) < 200:                     # ¿roto o escaneado? probar pypdf
                from io import BytesIO
                from pypdf import PdfReader
                lector = PdfReader(BytesIO(contenido))
                texto = "\n".join((p.extract_text() or "") for p in lector.pages[:20])
        elif formato == "docx":
            with zipfile.ZipFile(io.BytesIO(contenido)) as z:
                xml = z.read("word/document.xml").decode("utf-8", errors="replace")
            xml = re.sub(r"</w:p>", "\n", xml)
            texto = html_mod.unescape(re.sub(r"<[^>]+>", "", xml))
        elif formato == "doc":
            with tempfile.NamedTemporaryFile(suffix=".doc", delete=False) as f:
                f.write(contenido)
                ruta = f.name
            try:
                r = subprocess.run(["antiword", ruta], capture_output=True, timeout=60)
                texto = r.stdout.decode("utf-8", errors="replace")
                if len(texto.strip()) < 200:
                    r = subprocess.run(["strings", "-e", "l", ruta], capture_output=True, timeout=60)
                    texto = r.stdout.decode("utf-8", errors="replace")
            finally:
                os.unlink(ruta)
        else:
            texto = _decodificar(contenido, {})
        return {"formato": formato, "chars": len(re.sub(r"\s+", "", texto)), "error": None}
    except Exception as e:
        return {"formato": formato, "chars": 0, "error": f"{type(e).__name__}: {str(e)[:90]}"}


def _pedir(session, url: str, **kw):
    t0 = time.time()
    r = session.get(url, timeout=(15, 45), allow_redirects=True, **kw)
    contenido = b""
    for trozo in r.iter_content(1 << 16):
        contenido += trozo
        if len(contenido) > TOPE_DESCARGA:
            break
    return r, contenido, round(time.time() - t0, 1)


def mirar_portal(session, url: str) -> dict:
    """Qué ve un cliente sin JavaScript en la página del portal."""
    info = {"url": url}
    try:
        r, contenido, seg = _pedir(session, url)
    except Exception as e:
        info.update(http=None, error=f"{type(e).__name__}: {str(e)[:140]}")
        return info
    info.update(http=r.status_code, url_final=r.url, tipo=(r.headers.get("content-type") or "")[:40],
                kb=len(contenido) // 1024, seg=seg)
    if "html" not in (r.headers.get("content-type") or "").lower() and not contenido[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
        info["nota"] = "no es HTML"
        return info
    pagina = _decodificar(contenido, r.headers)
    baja = pagina.lower()
    m = RE_TITULO.search(pagina)
    info["titulo"] = re.sub(r"\s+", " ", html_mod.unescape(m.group(1))).strip()[:90] if m else ""
    base = r.url
    del_adapter = sorted({_normalizar(base, h) for h in RE_ADAPTER.findall(pagina)} - {""})
    crudo = RE_CUALQUIERA.findall(pagina)
    del_cualquiera = sorted({_normalizar(base, h) for h in crudo} - {""})
    solo_js = [u for u in del_cualquiera if u not in del_adapter]
    por_ext = lambda lista: {e: sum(1 for u in lista if u.lower().split("?")[0].endswith(e))
                             for e in (".pdf", ".doc", ".docx")}  # noqa: E731
    info.update(
        docs_adapter=len(del_adapter), docs_adapter_por_tipo=por_ext(del_adapter),
        docs_en_pagina=len(del_cualquiera), docs_solo_js=len(solo_js),
        onclick=len(re.findall(r"on(?:click|change)\s*=\s*[\"']\s*\w+\s*\(", pagina, re.I)),
        javascript_href=len(re.findall(r"href\s*=\s*[\"']javascript:", pagina, re.I)),
        iframes=len(re.findall(r"<iframe", pagina, re.I)),
        waf=[s for s in WAF if s in baja], spa=[s for s in SPA if s in baja],
        login=[s for s in LOGIN if s in baja],
        paginacion=bool(re.search(r"[?&](?:pagina|page|start|offset|p|pag|PAGEN|b2_START|startrow|limitstart)=", pagina, re.I)),
        sin_js=bool(re.search(r"<noscript", pagina, re.I)),
        cadenas=[c[:100] for c in ("p&aacute;gina no encontrada", "page not found", "no se encontr", "error 404", "not found", "en construcci", "sitio en mantenimiento") if c in baja],
        muestras=(del_adapter or del_cualquiera)[:MUESTRA],
    )
    if not del_cualquiera:
        # ¿hacia dónde apuntan los enlaces que huelen a legislación?
        secciones = []
        for href, texto in re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', pagina, re.I | re.DOTALL):
            texto = re.sub(r"\s+", " ", html_mod.unescape(re.sub(r"<[^>]+>", " ", texto))).strip()
            if texto and SECCION.search(texto) and len(texto) > 3:
                u = _normalizar(base, href)
                if u and u not in [s[0] for s in secciones]:
                    secciones.append((u, texto[:60]))
            if len(secciones) >= 12:
                break
        info["secciones"] = secciones
    return info


def listar_adapter(adapter_class: str, entidad: str, portal_url: str) -> dict:
    """Lista con el adapter de verdad (sin escribir) y prueba 2 de sus documentos."""
    out = {"adapter": adapter_class}
    try:
        from ai_justicia.corpus.adapters.generico import EstadoGenericoAdapter
        from ai_justicia.corpus.adapters.edomex import EdomexAdapter
        from ai_justicia.corpus.adapters.nuevo_leon import NuevoLeonAdapter
        from ai_justicia.corpus.adapters.jalisco import JaliscoAdapter
        if adapter_class == "generico":
            adapter = EstadoGenericoAdapter(entidad)
        elif adapter_class == "edomex":
            adapter = EdomexAdapter()
        elif adapter_class == "nuevo_leon":
            adapter = NuevoLeonAdapter()
        elif adapter_class == "jalisco":
            adapter = JaliscoAdapter()
        elif adapter_class == "playwright":
            from ai_justicia.corpus.adapters.playwright_adapter import PlaywrightAdapter
            adapter = PlaywrightAdapter(entidad, portal_url)
        else:
            return {**out, "error": "adapter desconocido"}
    except ImportError as e:
        return {**out, "error": f"falta una dependencia: {str(e)[:80]}"}
    except Exception as e:
        return {**out, "error": f"{type(e).__name__}: {str(e)[:120]}"}

    t0 = time.time()
    metas = []
    try:
        for meta in adapter.listar_desde(None):
            metas.append(meta)
            if len(metas) >= MAX_LISTADO or time.time() - t0 > PLAZO_ESTADO_S * 0.5:
                break
    except Exception as e:
        out["error_listado"] = f"{type(e).__name__}: {str(e)[:140]}"
    urls = [m.url_origen for m in metas]
    out.update(
        listados=len(metas), distintos=len(set(urls)), seg=round(time.time() - t0, 1),
        por_tipo={e: sum(1 for u in set(urls) if u.lower().split("?")[0].endswith(e)) for e in (".pdf", ".doc", ".docx")},
        ejemplo=[(m.titulo[:50], m.url_origen[:110]) for m in metas[:2]],
    )
    # qué saca el adapter de sus propios documentos, en este servidor
    pruebas = []
    for meta in metas[:2]:
        try:
            texto = adapter.obtener_texto(meta)
            pruebas.append({"url": meta.url_origen[-60:], "chars": len(re.sub(r"\s+", "", texto or ""))})
        except Exception as e:
            pruebas.append({"url": meta.url_origen[-60:], "error": f"{type(e).__name__}: {str(e)[:80]}"})
    out["texto_adapter"] = pruebas
    return out


def probar_estado(entidad: str, adapter_class: str, portal_url: str) -> dict:
    res = {"entidad": entidad, "adapter_class": adapter_class, "portal_url": portal_url}
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept": "*/*", "Accept-Language": "es-MX,es;q=0.9"})
    try:
        res["portal"] = mirar_portal(session, portal_url)
        res["listado"] = listar_adapter(adapter_class, entidad, portal_url)

        # muestra de documentos por URL directa (lo que haría un harvester nuevo)
        muestras = []
        vistas = set()
        candidatos = ([u for u in res["portal"].get("muestras", [])] +
                      [u for _, u in res["listado"].get("ejemplo", [])])
        for u in candidatos:
            if u in vistas or len(vistas) >= MUESTRA:
                continue
            vistas.add(u)
            item = {"url": u[-70:]}
            try:
                r, contenido, seg = _pedir(session, u)
                item.update(http=r.status_code, tipo=(r.headers.get("content-type") or "")[:30], kb=len(contenido) // 1024, seg=seg)
                if r.status_code == 200 and len(contenido) > 500:
                    item.update(_extraer(contenido, u))
                else:
                    item["error"] = "vacío" if len(contenido) <= 500 else None
            except Exception as e:
                item["error"] = f"{type(e).__name__}: {str(e)[:90]}"
            muestras.append(item)
        res["muestras"] = muestras
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        res["traza"] = traceback.format_exc()[-600:]
    return res


def veredicto(res: dict) -> str:
    p, l = res.get("portal", {}), res.get("listado", {})
    if res.get("error"):
        return "ERROR del diagnóstico"
    if p.get("http") is None:
        e = (p.get("error") or "").lower()
        return "NO CONECTA: " + ("certificado/TLS" if "ssl" in e else "sin respuesta (timeout)" if "timeout" in e or "read" in e else "conexión rechazada o dominio muerto")
    if p.get("waf"):
        return f"BLOQUEADO (WAF: {', '.join(p['waf'][:3])})"
    if p["http"] in (403, 429):
        return f"BLOQUEADO (HTTP {p['http']})"
    if p["http"] >= 400 or p.get("cadenas"):
        return f"CAÍDA O CAMBIÓ (HTTP {p['http']}{' · ' + p['cadenas'][0] if p.get('cadenas') else ''})"
    if p.get("login"):
        return "REQUIERE LOGIN"
    ok_muestra = sum(1 for m in res.get("muestras", []) if m.get("chars", 0) >= 200)
    n_muestra = len(res.get("muestras", []))
    if l.get("error") or l.get("error_listado"):
        return "EL ADAPTER NO PUEDE LISTAR: " + (l.get("error") or l.get("error_listado"))[:80]
    if l.get("listados", 0) == 0:
        if p.get("spa"):
            pista = f"app de una sola página ({', '.join(p['spa'][:2])}); {p.get('docs_solo_js', 0)} documentos sólo en JS"
        elif p.get("iframes"):
            pista = f"el contenido está en {p['iframes']} iframe(s)"
        elif p.get("docs_solo_js"):
            pista = f"{p['docs_solo_js']} documentos sólo en JavaScript"
        else:
            pista = "sin enlaces a documentos en la página"
        return f"EL ADAPTER NO VE NADA: {pista}"
    fallos = l.get("error_listado") or ("faltan dependencias" if l.get("error") else "")
    if fallos:
        return f"LISTA {l['listados']} PERO FALLA AL LISTAR/EXTRAER: {fallos[:70]}"
    if l["listados"] < 5 and l.get("distinctos", 0) <= l["listados"]:
        return f"LISTA POCO ({l['listados']}): revisar el listado"
    return (f"LISTA {l['listados']} ({l.get('distinctos', '?')} distintos) · "
            f"muestra {ok_muestra}/{n_muestra} con texto")


def _uno(entidad: str, adapter_class: str, portal_url: str, salida: str | None) -> dict:
    res = probar_estado(entidad, adapter_class, portal_url)
    res["veredicto"] = veredicto(res)
    if salida:
        with open(salida, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
    print(f"{entidad}: {res['veredicto']}", flush=True)
    return res


def fuentes() -> list[tuple]:
    import psycopg
    from ai_justicia.config import settings
    with psycopg.connect(settings.psycopg_dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT entidad, adapter_class, portal_url FROM source_health "
                    "WHERE fuente='GacetaEstatal' AND enabled ORDER BY entidad")
        return cur.fetchall()


def main() -> int:
    ap = argparse.ArgumentParser(description="Diagnóstico en vivo de las fuentes estatales (no escribe en la base)")
    ap.add_argument("--entidad", help="sólo este estado")
    ap.add_argument("--salida", default="/tmp/probar_estatal.jsonl")
    ap.add_argument("--hilos", type=int, default=4)
    opts = ap.parse_args()

    if opts.entidad:
        for entidad, adapter_class, portal_url in fuentes():
            if entidad == opts.entidad:
                _uno(entidad, adapter_class, portal_url, opts.salida)
                return 0
        print(f"no hay fuente habilitada para {opts.entidad}", file=sys.stderr)
        return 1

    lista = fuentes()
    print(f"probando {len(lista)} estados, {opts.hilos} a la vez · plazo {PLAZO_ESTADO_S}s por estado", flush=True)
    os.makedirs("/tmp/probar_estatal", exist_ok=True)
    t0 = time.time()

    def correr(i, fila):
        entidad, adapter_class, portal_url = fila
        salida = f"/tmp/probar_estatal/{re.sub(r'[^a-z]+', '_', entidad.lower())}.json"
        try:
            r = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--entidad", entidad, "--salida", salida],
                               capture_output=True, text=True, timeout=PLAZO_ESTADO_S)
            if os.path.exists(salida):
                res = json.load(open(salida, encoding="utf-8"))
            else:
                res = {"entidad": entidad, "adapter_class": adapter_class, "veredicto": f"NO CONECTA: sin respuesta (plazo de {PLAZO_ESTADO_S}s agotado)"}
        except subprocess.TimeoutExpired:
            res = {"entidad": entidad, "adapter_class": adapter_class,
                   "veredicto": f"NO CONECTA: sin respuesta (plazo de {PLAZO_ESTADO_S}s agotado)"}
        print(f"  [{time.time()-t0:4.0f}s] {entidad:<22} {res.get('veredicto')}", flush=True)
        return res

    with ThreadPoolExecutor(max_workers=opts.hilos) as pool:
        resultados = list(pool.map(lambda a: correr(*a), enumerate(lista)))
    with open(opts.salida, "w", encoding="utf-8") as f:
        for res in resultados:
            f.write(json.dumps(res, ensure_ascii=False) + "\n")

    print(f"\nRESUMEN ({time.time()-t0:.0f}s) · detalle en {opts.salida}")
    for res in sorted(resultados, key=lambda r: r.get("veredicto", "")):
        p = res.get("portal", {})
        extra = f"HTTP {p.get('http')} · {p.get('kb', '?')} KB · docs {p.get('docs_adapter', '-')}/{p.get('docs_en_pagina', '-')}" if p else ""
        print(f"  {res['entidad']:<22} {res.get('veredicto'):<78} {extra}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

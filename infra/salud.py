#!/usr/bin/env python3
"""Salud integral del sistema AI Justicia — un comando, todo el sistema.

Uso:
  python3 infra/salud.py               # chequeo estándar (~30s)
  python3 infra/salud.py --full        # + smoke del chat (1 pregunta real)
  python3 infra/salud.py --json        # salida JSON (para CI)
  SALUD_SIN_SSH=1 python3 infra/salud.py   # sólo lo que se ve por HTTP
Exit codes: 0 = todo OK · 1 = avisos · 2 = al menos un fallo

Qué aprendió este script (cada chequeo nació de una falla real que nadie vio):
  - frescura DOF        → el DOF deja de publicar en puentes oficiales: hasta 6
                          días es aviso, no fallo.
  - backup off-site     → la réplica estuvo 5 días parada (19-23 nov 2026) y el
                          monitor no la miraba. Atraso sin réplica en vuelo = fallo.
  - OOM recientes       → el mantenimiento nocturno asfixió la máquina tres veces
                          (10, 22, 23 nov 2026) sin que ningún chequeo lo viera.
  - mantenimiento       → un paso nocturno que falla debe verse al día siguiente.
                          Mirar sólo la última noche lo escondía: el barrido
                          dominical falló tres domingos seguidos (nov-dic 2026)
                          y el lunes ya parecía "noche sin fallos".
  - corpus/status       → su caché quedó congelada desde el 23-nov por un error
                          del propio endpoint: la frescura del DOF se leía de un
                          dato viejo y el chequeo daba "ok" sin mirar nada. Hoy la
                          frescura se lee directo de la base y la página es un
                          chequeo aparte (horas sin recalcular = fallo).
  - certificado TLS     → Caddy renueva solo… salvo cuando no puede: el 14-dic-2026
                          llevaba 707 renovaciones en cola sin intentarse (metadatos
                          truncados en su storage) y el cert vencía en 25 días.
  - sin pgrep remotos sin corchetes: el patrón se matchea a sí mismo por SSH y
    da un "ok" falso (el viejo chequeo del harvest llevaba semanas en falso verde).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

import requests

PROD = "https://aijusticia.mx"
OFFICE = "http://162.35.113.166:8080"
SSH_PROD = "root@162.35.113.166"
SSH_AUX = "root@66.154.100.25"
SSH_STORAGE = "root@148.135.106.227"
SSH_TIMEOUT = 25
# /corpus/status recicla su caché a los 15 min, pero sólo cuando le llega una
# petición: con dos workers y tráfico bajo, el que contesta puede llevar una
# hora sin refrescar. Horas sin recalcular sí es que se congeló (le pasó 21 días
# por un error del endpoint).
CORPUS_CONGELADO_S = 3 * 3600
# Caddy renueva el certificado unas 3 semanas antes de vencer (ARI). Si a esta
# cantidad de días sigue siendo el mismo, la renovación está atorada.
CERT_ALERTA_DIAS = 21
# Las leyes federales clave se refrescan los lunes. Si la marca tiene más días
# que esto, el refresco no está corriendo (o el sitio no responde).
LEYES_ALERTA_DIAS = 10

RESULTADOS: list[dict] = []


def check(nombre: str, fn, critico: bool = True, recordar: bool = True):
    """Ejecuta un chequeo. Si devuelve None se omite (no aplica en este entorno).

    recordar=False marca un chequeo de EVENTO puntual (ya ocurrió y ya pasó):
    su fallo se alerta una vez y no se repite cada 12h mientras siga visible.
    """
    t0 = time.time()
    try:
        r = fn()
    except Exception as e:
        r = ("fail", f"excepción: {str(e)[:120]}")
    if r is None or r[0] is None:
        return
    estado, detalle = r
    dt = round(time.time() - t0, 1)
    icono = {"ok": "✅", "warn": "⚠️ ", "fail": "❌"}[estado]
    RESULTADOS.append({"check": nombre, "estado": estado, "detalle": detalle,
                       "segundos": dt, "critico": critico, "recordar": recordar})
    print(f"{icono} {nombre:34s} {detalle[:90]}  ({dt}s)", flush=True)


def http(url: str, expect: int = 200, timeout: int = 20) -> tuple[str, str]:
    r = requests.get(url, timeout=timeout)
    return ("ok", f"HTTP {r.status_code}") if r.status_code == expect else \
        ("fail" if r.status_code >= 500 else "warn", f"HTTP {r.status_code}")


def ssh(host: str, cmd: str, timeout: int = SSH_TIMEOUT) -> str:
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", "-o",
                            "StrictHostKeyChecking=accept-new", host, cmd],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ""
    return r.stdout.strip()


# ---- lo que se ve por HTTP --------------------------------------------------

def c_web():
    return http(f"{PROD}/")


def c_certificado():
    """Días que le quedan al certificado que sirve el dominio principal."""
    import socket
    import ssl
    host = PROD.split("://", 1)[1]
    with socket.create_connection((host, 443), timeout=20) as s:
        with ssl.create_default_context().wrap_socket(s, server_hostname=host) as tls:
            vence = datetime.strptime(" ".join(tls.getpeercert()["notAfter"].split()),
                                      "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
    dias = (vence - datetime.now(timezone.utc)).days
    nota = f"certificado de {host} vence en {dias}d ({vence:%d-%b-%Y})"
    # más de CERT_ALERTA_DIAS: Caddy aún está en plazo de renovar por su cuenta
    return ("ok" if dias > CERT_ALERTA_DIAS else "fail"), nota


def c_engine_health():
    r = requests.get(f"{PROD}/health", timeout=45)
    d = r.json()
    llm = d.get("lmstudio", {}).get("ok", d.get("llm", False))
    return ("ok", f"status ok, llm={llm}") if r.status_code == 200 and llm else \
        ("fail", f"status={r.status_code} llm={llm}")


_CORPUS: dict = {"t": 0.0, "datos": None}


def corpus_status() -> dict:
    """/corpus/status UNA vez por corrida: lo usan dos chequeos."""
    if _CORPUS["datos"] is None or time.time() - _CORPUS["t"] > 120:
        r = requests.get(f"{PROD}/corpus/status", timeout=60)
        r.raise_for_status()
        _CORPUS.update(t=time.time(), datos=r.json())
    return _CORPUS["datos"]


def _corpus_generado() -> float | None:
    """Cuándo se calcularon los números que entrega /corpus/status (epoch)."""
    try:
        return datetime.fromisoformat(corpus_status()["generado"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def c_corpus_pagina():
    """/corpus/status recalcula cuando le llega UNA petición pasada su ventana de 15 min.

    Con dos workers y tráfico bajo, el que contesta puede llevar una hora sin
    refrescar: eso es una página un poco vieja, no una congelada. Congelada es
    HORAS sin recalcular (le pasó del 23-nov al 14-dic-2026). Al llegar a los 45
    minutos (14/15-dic) este chequeo fallaba y volvía a fallar en cada cambio, y
    mandó ~20 correos por una página que funcionaba.
    """
    g = _corpus_generado()
    if g is None:
        return "fail", "corpus/status no dice cuándo se calculó (generado ausente o ilegible)"
    edad = time.time() - g
    if edad > CORPUS_CONGELADO_S:
        return "fail", ("corpus/status congelado: no recalcula desde "
                        f"{datetime.fromtimestamp(g, timezone.utc):%d-%b-%Y %H:%M}Z")
    return "ok", f"recalculado hace {edad/60:.0f} min"


def c_corpus():
    t = corpus_status()["totales"]
    docs, chunks = t["documentos"], t["chunks"]
    if docs < 400_000:
        return "warn", f"{docs:,} docs (¿bajó?)"
    return "ok", f"{docs:,} docs · {chunks/1e6:.1f}M chunks"


def c_frescura_dof(sin_ssh: bool = False):
    """Días desde el último documento DOF ingestado. Directo de la base cuando hay SSH:
    la página /corpus/status puede traer números viejos y la frescura no puede
    depender de eso."""
    if sin_ssh:
        g = _corpus_generado()
        if g is None or time.time() - g > CORPUS_CONGELADO_S:
            return "warn", "sin SSH y /corpus/status congelado: frescura del DOF no legible"
        f = next((x for x in corpus_status().get("fuentes", []) if x["fuente"] == "DOF"), None)
        if not f:
            return "fail", "fuente DOF ausente"
        dias, ultimo = f["dias_sin_nuevos"], f["ultimo_doc"]
    else:
        out = ssh(SSH_PROD,
                  "sudo -u postgres psql -d aijusticia -At -F '|' -c \"select "
                  "extract(epoch from now()-max(created_at))/86400, "
                  "coalesce(max(fecha_publicacion)::text,'-') from documentos "
                  "where fuente='DOF'\"").strip()
        try:
            d, ultimo = out.split("|")
            dias = int(float(d))
        except ValueError:
            return "fail", f"no se pudo leer la frescura del DOF en la base ({out[:60]})"
    if dias <= 2:
        return "ok", f"último DOF hace {dias}d ({ultimo})"
    if dias <= 6:
        # puentes oficiales largos: el DOF deja de publicar hasta 6 días
        return "warn", f"sin DOF hace {dias}d (¿puente oficial?) — {ultimo}"
    return "fail", f"DOF con {dias}d sin nuevos (¿cron roto?) — {ultimo}"


def c_chat_stream():
    r = requests.post(f"{PROD}/chat/stream",
                      json={"consulta": "plazo queja", "historial": []},
                      stream=True, timeout=(10, 60))
    eventos = set()
    for line in r.iter_lines(decode_unicode=True):
        if line and line.startswith("event: "):
            eventos.add(line[7:])
        if "done" in eventos:
            break
    faltan = {"token", "done"} - eventos
    if faltan:
        return "fail", f"sin eventos {faltan}"
    return "ok", f"streaming ok ({'con leyes' if 'laws' in eventos else 'sin leyes'})"


def c_office():
    return http(f"{OFFICE}/status.php", timeout=15)


# ---- lo que requiere SSH -----------------------------------------------------

def c_servicios_162():
    out = ssh(SSH_PROD, "systemctl is-active aijusticia-engine aijusticia-web docker postgresql cron | tr '\\n' ' '")
    estados = out.split()
    if len(estados) == 5 and all(e == "active" for e in estados):
        return "ok", " ".join(estados)
    return "fail", out or "sin respuesta ssh"


def c_disco_162():
    out = ssh(SSH_PROD, "df -P / | awk 'NR==2{print $5, $4}'")
    try:
        pct, libre_gb = int(out.split()[0].rstrip("%")), int(out.split()[1]) // 1048576
    except (ValueError, IndexError):
        return "fail", f"sin lectura de disco ({out[:40]!r})"
    # 182 murió de un disco al 100%: nunca dejar que 162 se acerque
    return ("ok" if pct < 80 else "warn" if pct < 90 else "fail"), f"disco {pct}% · {libre_gb}GB libres"


def c_carga_162():
    out = ssh(SSH_PROD, "cat /proc/loadavg | cut -d' ' -f1-3")
    try:
        load1 = float(out.split()[0])
    except (ValueError, IndexError):
        return "fail", "sin lectura de carga"
    return ("ok" if load1 <= 8 else "warn" if load1 <= 14 else "fail"), f"load {out}"


# Cuánto tiempo sigue visible un kill por OOM en el reporte. Es un EVENTO
# puntual, no una condición persistente: se alerta una vez (recordar=False) y
# un kill nuevo alerta de inmediato porque cambia el detalle del chequeo.
OOM_HORAS = 30
# Noches de mantenimiento que se reportan (ver c_mantenimiento).
MANT_NOCHES = 7


def c_oom_recientes():
    """Procesos que el kernel mató por falta de memoria en las últimas OOM_HORAS."""
    lineas = ssh(SSH_PROD,
                 f"journalctl -k --since '-{OOM_HORAS} hours' --no-pager -o short-iso 2>/dev/null "
                 "| grep 'Out of memory: Killed process'").splitlines()
    if not lineas:
        return "ok", f"sin kills por OOM en {OOM_HORAS}h"
    det = []
    for linea in lineas:
        m = re.search(r"Killed process \d+ \(([^)]+)\).*?anon-rss:(\d+)kB", linea)
        det.append(f"{linea[11:16]}Z {m.group(1)} {int(m.group(2))/1048576:.1f}GB" if m else linea[11:16])
    return "fail", f"{len(lineas)} kill(s) por OOM: " + ", ".join(det[-3:])


_NOCHES: list | None = None


def _noches_mantenimiento() -> list[dict]:
    """Últimas MANT_NOCHES corridas: inicio, pasos fallidos y si terminaron."""
    global _NOCHES
    if _NOCHES is not None:
        return _NOCHES
    out = ssh(SSH_PROD, "tail -n 6000 /var/log/aijusticia_mantenimiento.log 2>/dev/null")
    corridas, actual = [], None
    for linea in (out or "").splitlines():
        if "===== mantenimiento nocturno =====" in linea:
            actual = {"inicio": linea[:20], "fallos": [], "fin": False}
            corridas.append(actual)
        elif actual is not None:
            if "FALLO rc=" in linea:
                paso = re.sub(r".*FALLO rc=\S+: ", "", linea)
                for prefijo in (".venv/bin/python ", "scripts/quality/", "scripts/ingestion/"):
                    paso = paso.replace(prefijo, "")
                actual["fallos"].append(paso)
            elif "fin del mantenimiento" in linea:
                actual["fin"] = True
    _NOCHES = corridas[-MANT_NOCHES:]
    return _NOCHES


def c_noche_mala(noche: dict):
    """EVENTO: una noche cuyo mantenimiento tuvo pasos fallidos. Una alerta por noche."""
    return "fail", "falló: " + ", ".join(sorted(set(noche["fallos"])))


def c_mantenimiento():
    """Estado de la última corrida (las noches fallidas se reportan aparte, una por noche)."""
    corridas = _noches_mantenimiento()
    if not corridas:
        return None, None   # todavía no corre con el formato nuevo
    ultima = corridas[-1]
    if ultima["fallos"]:
        return "warn", f"última corrida ({ultima['inicio'][:10]}) con pasos fallidos"
    if not ultima["fin"]:
        # en curso es normal a media mañana; sin "fin" ni FALLO horas después,
        # la mataron por fuera (reinicio, corte de luz)
        try:
            inicio = datetime.strptime(ultima["inicio"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            horas = (datetime.now(timezone.utc) - inicio).total_seconds() / 3600
        except ValueError:
            horas = 0.0
        if horas > 6:
            return "fail", f"corrida del {ultima['inicio'][:10]} interrumpida (sin fin ni FALLO)"
        return "warn", "en curso"
    return "ok", "noche sin fallos"


def c_refresco_leyes():
    """Días desde el último refresco de las leyes federales clave (marca del script)."""
    out = ssh(SSH_PROD,
              "sudo -u postgres psql -d aijusticia -At -F '|' -c \"select current_date - ultima_fecha, "
              "ultima_fecha from ingestion_watermarks where fuente='LeyesBiblio'\"").strip()
    try:
        dias, desde = out.split("|")
        dias = int(dias)
    except ValueError:
        return "warn", "leyes federales clave: aún sin refresco (sin marca en ingestion_watermarks)"
    nota = f"leyes federales clave refrescadas hace {dias}d ({desde})"
    return ("ok" if dias <= LEYES_ALERTA_DIAS else "fail"), nota


def chequear_mantenimiento():
    """Una entrada por noche fallida de las últimas MANT_NOCHES + el estado de la última.

    Mirar sólo la última noche escondía el problema: el barrido dominical falló
    tres domingos seguidos (29-nov, 6-dic, 13-dic 2026) y el lunes a las 08:31
    el chequeo volvía a decir "noche sin fallos". Cada noche es un EVENTO
    (recordar=False): alerta una vez y sale del reporte sola a los 7 días.
    """
    try:
        noches = _noches_mantenimiento()
    except Exception as e:
        check("mantenimiento nocturno", lambda: ("fail", f"no se pudo leer el log: {str(e)[:100]}"))
        return
    for noche in noches:
        if noche["fallos"]:
            check(f"mantenimiento {noche['inicio'][:10]}",
                  lambda n=noche: c_noche_mala(n), recordar=False)
    check("mantenimiento nocturno", c_mantenimiento, recordar=False)


def c_backup():
    out = ssh(SSH_PROD, "stat -c %Y $(ls -t /opt/aijusticia/backups/aijusticia_*.sql.gz 2>/dev/null | head -1) 2>/dev/null")
    if not out.strip().isdigit():
        return "fail", "sin dumps locales (¿cron de backup roto?)"
    edad_h = (time.time() - int(out.strip())) / 3600
    return ("ok" if edad_h < 30 else "warn"), f"último dump hace {edad_h:.0f}h"


def c_backup_offsite():
    """Debe haber un dump COMPLETO y reciente en el storage.

    Completo = mismo nombre y mismo tamaño (rsync --partial deja un archivo
    incompleto con el nombre final: el nombre solo no prueba nada).
    La criticidad es si existe copia completa reciente, no si ya terminó la
    transferencia del día (que puede tardar horas con el enlace lento).
    Atrasado y SIN réplica en curso = fallo: así estuvo 5 días (19-23 nov 2026).
    """
    local = ssh(SSH_PROD, "f=$(ls -t /opt/aijusticia/backups/aijusticia_*.sql.gz 2>/dev/null | head -1); "
                          "[ -n \"$f\" ] && basename \"$f\" && stat -c %s \"$f\"")
    nombre, _, tam = local.partition("\n")
    if not nombre.startswith("aijusticia_") or not tam.strip().isdigit():
        return "fail", "sin dumps locales que comparar"
    tam = int(tam)

    remoto = ssh(SSH_STORAGE, f"stat -c %s /srv/backups/{nombre} 2>/dev/null", timeout=30)
    if remoto.strip().isdigit() and int(remoto) == tam:
        return "ok", f"al día ({nombre})"

    # el más nuevo no está completo allá: ¿cuál es el último completo y de cuándo?
    anterior = ssh(SSH_STORAGE,
                   f"f=$(ls -t /srv/backups/aijusticia_*.sql.gz 2>/dev/null | grep -v '{nombre}' | head -1); "
                   "[ -n \"$f\" ] && stat -c '%Y' \"$f\"", timeout=30)
    try:
        edad_d = (time.time() - int(anterior.split()[0])) / 86400
    except (ValueError, IndexError):
        edad_d = 99.0
    n_vuelo = ssh(SSH_PROD, "pgrep -fc '[r]sync -a --partial --append-verify'").strip()
    en_vuelo = n_vuelo.isdigit() and int(n_vuelo) > 0
    pct = f"{int(remoto) / tam * 100:.0f}%" if remoto.strip().isdigit() else "0%"
    # "FALLO definitivo" = 6 intentos agotados; "ABANDON (6h limit)" = tope global
    # de la réplica. Ambos dejan ese dump sin copia completa.
    fallo = ssh(SSH_PROD, "grep -E 'off-site (FALLO definitivo|ABANDON)' /var/log/aijusticia_offsite.log 2>/dev/null | tail -1")
    if f" {nombre}" in fallo:
        return ("fail" if edad_d > 2 else "warn"), \
            f"réplica de {nombre} abandonada · último completo hace {edad_d:.0f}d"
    if edad_d <= 2:
        detalle = f"último completo hace {edad_d:.0f}d · {nombre} "
        return "ok", detalle + (f"replicando ({pct})" if en_vuelo else "aún sin replicar")
    if en_vuelo:
        return "warn", f"alcanzando: {pct} de {nombre} · último completo hace {edad_d:.0f}d"
    return "fail", f"off-site con {edad_d:.0f}d de retraso y sin réplica en curso"


def c_disco_storage():
    out = ssh(SSH_STORAGE, "df -Pm /srv | awk 'NR==2{print $5, $4}'", timeout=30)
    try:
        pct, libre_gb = int(out.split()[0].rstrip("%")), int(out.split()[1]) // 1024
    except (ValueError, IndexError):
        return "fail", "sin lectura del storage"
    return ("ok" if pct < 80 else "warn" if pct < 90 else "fail"), f"disco storage {pct}% · {libre_gb}GB libres"


def c_host_aux():
    out = ssh(SSH_AUX, "uptime -p")
    return ("ok", f"66 alcanzable ({out})") if out else ("warn", "66 no responde (auxiliar)")


def c_bateria_reciente():
    import glob as g
    runs = sorted(g.glob(os.path.join(os.path.dirname(__file__), "..", "eval", "runs", "bateria_*.json")))
    if not runs:
        return None, None   # sólo aplica donde se corre la batería (la Mac)
    d = json.load(open(runs[-1]))
    # la fecha sale del NOMBRE del archivo (bateria_YYYYmmdd_HHMMSS.json), no del
    # mtime: en CI el checkout es nuevo y el mtime diría "hace 0h" de una
    # corrida de hace semanas.
    m = re.search(r"bateria_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", runs[-1])
    if not m:
        return None, None
    from datetime import datetime as _dt
    edad_h = (time.time() - _dt(*map(int, m.groups())).timestamp()) / 3600
    nota = f"{d.get('ok')}/{d.get('total')} hace {edad_h:.0f}h"
    return ("ok" if edad_h <= 72 else "warn"), f"batería {nota}"


# ---- main --------------------------------------------------------------------

def correr(sin_ssh: bool = False, full: bool = False) -> list[dict]:
    """Ejecuta todos los chequeos, imprime el reporte y devuelve los resultados."""
    RESULTADOS.clear()
    print("== SALUD AI JUSTICIA ==", datetime.now().strftime("%Y-%m-%d %H:%M %Z"), flush=True)
    check("web aijusticia.mx", c_web)
    check("certificado TLS", c_certificado)
    check("engine /health + LLM", c_engine_health)
    check("corpus (docs/chunks)", c_corpus)
    check("página corpus recalcula", c_corpus_pagina)
    check("frescura DOF (cron diario)", lambda: c_frescura_dof(sin_ssh))
    check("office Nextcloud :8080", c_office, critico=False)
    if not sin_ssh:
        check("servicios 162 (engine/web/pg)", c_servicios_162)
        check(f"OOM recientes ({OOM_HORAS}h)", c_oom_recientes, recordar=False)
        chequear_mantenimiento()
        check("refresco leyes federales", c_refresco_leyes)
        check("disco 162", c_disco_162)
        check("carga 162", c_carga_162)
        check("dump local", c_backup)
        check("réplica off-site", c_backup_offsite)
        check("disco storage", c_disco_storage)
        check("host auxiliar 66", c_host_aux, critico=False)
        check("batería de evaluación", c_bateria_reciente, critico=False)
    if full:
        check("smoke chat /chat/stream", c_chat_stream)
    fails = [r for r in RESULTADOS if r["estado"] == "fail"]
    warns = [r for r in RESULTADOS if r["estado"] == "warn"]
    print(f"\n== {len(RESULTADOS) - len(fails) - len(warns)} ok · {len(warns)} warn · {len(fails)} FAIL ==")
    return list(RESULTADOS)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--full", action="store_true", help="+ smoke del chat (consume tokens)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    res = correr(sin_ssh=os.environ.get("SALUD_SIN_SSH") == "1", full=args.full)
    fails = [r for r in res if r["estado"] == "fail"]
    warns = [r for r in res if r["estado"] == "warn"]
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    sys.exit(2 if fails else (1 if warns else 0))


if __name__ == "__main__":
    main()

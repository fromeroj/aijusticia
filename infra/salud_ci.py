#!/usr/bin/env python3
"""infra/salud.py para CI: alerta UNA vez por conjunto de fallos.

Un monitor cada 30 min sobre una falla que dura horas manda decenas de correos
idénticos, y eso entrena a la gente a ignorarlos. Este wrapper conserva la
memoria de lo ya alertado y decide el exit code así:

  - hay un fallo que NO estaba en el último aviso            → exit 1 (correo)
  - hay fallos, ninguno nuevo y pasaron 12h del aviso        → exit 1 (recordatorio)
  - hay fallos, ninguno nuevo y aún no pasan 12h             → exit 0 (el fallo
    queda impreso en el log; no se repite el correo)
  - un fallo que SALE del reporte (se arregló, o una noche mala cumple 7 días)
    no es noticia: nunca vuelve a alertar por eso
  - si TODOS los fallos son de evento puntual (un kill por OOM ya ocurrido),
    nunca hay recordatorio: se avisó una vez y ya
  - sin fallos → exit 0 y se limpia la memoria

El conjunto de fallos incluye el detalle: un kill por OOM a una hora nueva es
un fallo nuevo y vuelve a alertar de inmediato.

La memoria es un archivo JSON (--estado) que el workflow guarda y recupera de
la cache de Actions (ver .github/workflows/ci.yml).

Uso:
  python3 infra/salud_ci.py --estado .salud-alerta.json [--sin-ssh]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import salud  # noqa: E402

RECORDAR_CADA_H = 12


def decidir(fallos: list[str], previo: dict, ahora: float, recordables: bool = True) -> tuple[dict, int, str]:
    """Devuelve (estado nuevo, exit code, motivo).

    `recordables`: si hay algún fallo de condición persistente. Los chequeos de
    evento puntual (salud.check(..., recordar=False)) no generan recordatorios:
    ya ocurrieron y ya pasaron; repetir el correo cada 12h mientras sigan
    visibles es ruido.
    """
    if not fallos:
        return {}, 0, "sin fallos" + (" — se limpia la memoria de alertas" if previo else "")
    previos = previo.get("fallos", [])
    nuevos = [f for f in fallos if f not in previos]
    if nuevos:
        return ({"fallos": fallos, "desde": ahora, "notificado": ahora}, 1,
                f"fallo(s) NUEVO(S) ({len(nuevos)}): se alerta")
    # sin fallos nuevos: si el conjunto cambió es sólo porque salió lo ya avisado
    if not recordables:
        return dict(previo, fallos=fallos), 0, (f"evento puntual ya alertado; sigue visible "
                                                 f"(sin recordatorios)")
    if ahora - previo.get("notificado", 0) >= RECORDAR_CADA_H * 3600:
        estado = dict(previo, fallos=fallos, notificado=ahora)
        return estado, 1, f"persiste desde hace {(ahora - previo.get('desde', ahora)) / 3600:.1f}h: recordatorio"
    estado = dict(previo, fallos=fallos)
    return estado, 0, (f"ya alertado hace {(ahora - previo.get('notificado', ahora)) / 3600:.1f}h: "
                       "no se repite el correo")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--estado", required=True, help="archivo JSON con la memoria de alertas")
    ap.add_argument("--sin-ssh", action="store_true")
    args = ap.parse_args()

    res = salud.correr(sin_ssh=args.sin_ssh or os.environ.get("SALUD_SIN_SSH") == "1")
    fallos = sorted(f"{r['check']}: {r['detalle']}" for r in res if r["estado"] == "fail")
    recordables = any(r.get("recordar", True) for r in res if r["estado"] == "fail")
    try:
        previo = json.load(open(args.estado, encoding="utf-8"))
        if not isinstance(previo, dict):
            previo = {}
    except (OSError, ValueError):
        previo = {}

    estado, codigo, motivo = decidir(fallos, previo, time.time(), recordables)
    with open(args.estado, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False)
    print(f"\n[alertas] {motivo}" + (f" · exit {codigo}" if codigo else ""), flush=True)
    return codigo


if __name__ == "__main__":
    sys.exit(main())

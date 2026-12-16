#!/bin/bash
# Mantenimiento nocturno de PRODUCCIÓN (162) — 02:30 CDMX / 08:30 UTC, vía cron.
#
# Cada paso corre con TOPE DE MEMORIA y TIEMPO LÍMITE: si un paso se desborda o
# se cuelga, muere solo y la producción no se entera.
#
# Lecciones que dan forma a este archivo (nov 2026 — todo salió de fallas reales):
#  - La fase "documentos" de la limpieza cargaba de golpe un rango de tesis UNAM
#    y llegaba a 10.5GB: el kernel mató procesos con la máquina asfixiada.
#  - Los pasos "reanudar SIVEPJ/UNAM" volvían a ingerir fuentes ya completas:
#    ~4.6 millones de chunks borrados y reinsertados CADA noche, además de
#    pisar el texto ya limpio con texto crudo. NADA de re-ingestas de fuentes
#    completas: se corren a mano si la fuente cambia.
#  - Lo que corre de noche sin tope ni plazo acaba corriendo a las 11:00 UTC.
#
# Si una fuente TERMINADA recibe datos nuevos, se re-ingiere a mano y acotada:
#   systemd-run --scope -p MemoryMax=1500M -p MemorySwapMax=0 nice -n 19 \
#     timeout 120m .venv/bin/python scripts/ingestion/<ingester> ...
set -u
cd /opt/aijusticia/engine
PY=.venv/bin/python
LOG=/var/log/aijusticia_mantenimiento.log

# Tope por paso: 1.5GB de RAM, sin swap, baja prioridad.
CAP=(systemd-run --scope --quiet -p MemoryMax=1500M -p MemorySwapMax=0 nice -n 19)

run() {  # run <minutos máx> <log> <comando...>   (con PAUSA_OK=1, rc=124 se anota como pausa)
  local mins="$1" log="$2"; shift 2
  echo "$(date -u +%FT%TZ) inicio (máx ${mins} min): $*" >> "$log"
  local rc=0
  timeout "${mins}m" "${CAP[@]}" "$@" >> "$log" 2>&1 || rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "$(date -u +%FT%TZ) ok: $*" >> "$log"
  elif [ "$rc" -eq 124 ] && [ "${PAUSA_OK:-0}" = 1 ]; then
    # agotó su plazo un paso REANUDABLE: no es fallo (sigue mañana donde iba)
    echo "$(date -u +%FT%TZ) pausa rc=124 (sin plazo; reanuda la próxima noche): $*" >> "$log"
  else
    echo "$(date -u +%FT%TZ) FALLO rc=$rc: $*" >> "$log"
  fi
  return "$rc"
}

echo "$(date -u +%FT%TZ) ===== mantenimiento nocturno =====" >> "$LOG"

# 1) Limpieza del corpus. Cada noche: incremental (lo actualizado en 7 días; la
#    ventana de una semana cubre noches fallidas o cortadas).
#    Sólo cuando existe la marca limpieza_full_pendiente: barrido completo
#    reanudable de toda la tabla. Ya no corre solo los domingos: reescribe ~90%
#    de los chunks a ~45/s (≈50 h para 8M) y agotaba su plazo cada noche. La
#    marca se borra sólo si terminó; sin plazo, sigue a la noche siguiente.
ESTADO=/opt/aijusticia/.estado_limpieza
if [ -e "$ESTADO/limpieza_full_pendiente" ]; then
  PAUSA_OK=1 run 360 "$LOG" $PY scripts/quality/limpieza_profunda.py --completo
  if [ $? -eq 0 ]; then rm -f "$ESTADO/limpieza_full_pendiente"; fi
else
  run 180 "$LOG" $PY scripts/quality/limpieza_profunda.py
fi

# 2) SJF del día (con watermark: segundos si no hay nada nuevo)
run 30 /var/log/aijusticia_sjf.log $PY scripts/ingestion/ingest_all.py --fuentes SJF

# 3) Número de artículo de los chunks de leyes nuevas (lo usa el localizador
#    "artículo N" de la recuperación). Incremental, segundos.
run 30 "$LOG" $PY scripts/quality/rellenar_articulo_num.py

# 4) Barrido completo de UNA VEZ sobre todas las leyes, si existe la marca.
#    Reanudable: si no alcanza a terminar, sigue la noche siguiente.
MARCA=/opt/aijusticia/.estado_limpieza/articulos_full_pendiente
if [ -e "$MARCA" ]; then
  if run 150 "$LOG" $PY scripts/quality/rellenar_articulo_num.py --completo; then
    rm -f "$MARCA"
    echo "$(date -u +%FT%TZ) barrido completo de articulo_num terminado" >> "$LOG"
  fi
fi

# 5) Leyes federales clave (25): refresco semanal, los lunes. Sólo reescribe las
#    que cambiaron y deja marca en ingestion_watermarks (la vigila infra/salud.py).
if [ "$(date +%u)" = "1" ]; then
  run 45 /var/log/aijusticia_leyes.log $PY scripts/ingestion/refrescar_leyesbiblio.py
fi

# 6) Leyes: deshacer lo que la limpieza vieja borró (líneas de sólo números) y
#    volver a trocear con el troceador corregido. Cuatro pasos reanudables y en
#    orden. El texto de la mayoría de los documentos que SÍ tienen texto perdió
#    esas líneas antes del 15-dic (limpieza incremental): sólo quedan en los
#    chunks del dump. Como el re-troceo regenera los chunks desde
#    documentos.texto, primero se cosen ahí (coser); después los pocos
#    documentos cuyo texto sí las tenía (aplicar documentos); después el
#    re-troceo (lento); y al final los chunks de los documentos SIN texto, que
#    no se re-trocean (aplicar chunks). La marca se borra cuando acabaron los
#    cuatro. Requiere /opt/aijusticia/restauracion/candidatos.jsonl.gz
#    (restaurar_numeros --fase extraer --solo-leyes, corrido el 16-dic-2026).
if [ -e "$ESTADO/leyes_reparar_pendiente" ]; then
  rc=0
  PAUSA_OK=1 run 120 "$LOG" $PY scripts/quality/restaurar_numeros.py --fase coser --aplicar || rc=$?
  if [ "$rc" -eq 0 ]; then
    PAUSA_OK=1 run 90 "$LOG" $PY scripts/quality/restaurar_numeros.py --fase aplicar --aplicar --solo documentos || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    PAUSA_OK=1 run 300 "$LOG" $PY scripts/quality/retranchar_leyes.py || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    PAUSA_OK=1 run 60 "$LOG" $PY scripts/quality/restaurar_numeros.py --fase aplicar --aplicar --solo chunks || rc=$?
  fi
  if [ "$rc" -eq 0 ]; then
    rm -f "$ESTADO/leyes_reparar_pendiente"
    echo "$(date -u +%FT%TZ) leyes reparadas: restauración + re-troceo terminados" >> "$LOG"
  fi
fi

echo "$(date -u +%FT%TZ) ===== fin del mantenimiento =====" >> "$LOG"

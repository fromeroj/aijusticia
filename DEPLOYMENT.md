# Runbook de Producción — AI Justicia

> Última actualización: 14 diciembre 2026
> Estado: **LIVE** en https://aijusticia.mx y https://laley.com.mx

> ## ⚠️ TOPOLOGÍA REAL (verificada 14-dic-2026)
>
> | Servidor | Rol |
> |---|---|
> | **162.35.113.166** (vps3603848.trouble-free.net) | **PRODUCCIÓN** — app + engine + **postgres LOCAL** (501,279 docs, 19.5M chunks, 67 GB). El Caddy manda aijusticia.mx AQUÍ. |
> | 192.227.167.147 (RackNerd) | Caddy TLS, reverse_proxy → 162.35.113.166:6234 |
> | 148.135.106.227 (tlamatini) | **STORAGE**: `/srv/backups` (10 dumps), `/srv/archive`, `/srv/corpus`; NFS hacia 162 |
> | 66.154.100.25 (bandit) | auxiliar de harvests; hoy ocioso (sin cron, sin cosechas desde 6-nov) |
> | 182.255.84.124 | VPS viejo, **congelado** (su contenido útil ya está en producción; disco al 99%) |
>
> **Consecuencias:** (1) deploy de producción = `root@162.35.113.166`;
> (2) la DB canónica para retrieval/corpus es la LOCAL de 162; (3) export CPT de
> Tlamatini debe salir de 162.

---

## 1. Arquitectura

```
                        INTERNET
                           │
        DNS: aijusticia.mx, www, laley.com.mx, www
                           │
                           ▼
┌─────────────────────────────────────────────────┐
│  RACKNERD — 192.227.167.147                     │
│  hostname: netmaker.konen.guru                  │
│                                                 │
│  Caddy (Docker, :80/:443)                       │
│  ├─ TLS Let's Encrypt automático                │
│  └─ reverse_proxy → 162.35.113.166:6234         │
└───────────────────────┬─────────────────────────┘
                        │ HTTP interno (sin TLS)
                        ▼
┌─────────────────────────────────────────────────┐
│  PRODUCCIÓN — 162.35.113.166                    │
│  (vps3603848.trouble-free.net)                  │
│                                                 │
│  nginx :6234 (edge interno)                     │
│  ├─ API (FastAPI :8000, systemd aijusticia-     │
│  │   engine): /chat/stream /corpus/status       │
│  │   /query/ /dossiers/ /auth/ /admin/ …        │
│  └─ / (resto)     → Next.js :3000 (aijusticia-  │
│                     web)                        │
│                                                 │
│  LLM: MiniMax-M3.1-Flash vía https://api.minimax.io/v1 (reasoning_effort: low) │
│  DB: PostgreSQL LOCAL 127.0.0.1:5432            │
│  501,279 docs · 19.5M chunks                    │
│  Cron: DOF diario 11:30 CDMX (dof_diario.sh),   │
│  backup_db.sh 04:00                             │
└─────────────────────────────────────────────────┘

  AUXILIARES:
  ├─ 66.154.100.25 — harvest ordenjuridico (32 estados
  │   → DB archivo 182) + limpieza del archivo
  └─ Mac Studio — túnel vestigial, cosechas con
      navegador (Playwright/CDP), entrenamiento Soup
```

**Regla de oro (v2)**: producción es autónoma (LLM cloud + DB local de 162).
La Mac solo hace cosechas que requieren navegador y entrenamiento (Soup/Tlamatini).

---

## 2. Dominios y DNS

| Dominio | DNS | Estado |
|---------|-----|--------|
| aijusticia.mx | A → 192.227.167.147 | ✅ live |
| www.aijusticia.mx | A → 192.227.167.147 | ✅ live |
| laley.com.mx | A → 192.227.167.147 | ✅ live |
| www.laley.com.mx | A → 192.227.167.147 | ✅ live |
| aijusticia.com.mx | **sin registro** | ⚠ crear A → 192.227.167.147 (Caddy ya lo tiene listo) |
| aijusticia.com | Cloudflare (terceros) | no es nuestro |

El frontend es **same-origin** (`NEXT_PUBLIC_API_URL=""`) → funciona igual
por cualquier dominio que apunte al Caddy.

---

## 3. Configuración por servidor

### 3.1 RackNerd (192.227.167.147) — NO TOCAR Caddy salvo para agregar dominios

Caddyfile dentro del contenedor `caddy` (`docker exec caddy cat /etc/caddy/Caddyfile`):
```
# Aijusticia
aijusticia.com.mx, www.aijusticia.com.mx, aijusticia.mx, www.aijusticia.mx {
	reverse_proxy http://162.35.113.166:6234
}

# LaLey
laley.com.mx, www.laley.com.mx {
	reverse_proxy http://162.35.113.166:6234
}
```
Cambios: editar `/tmp/Caddyfile` en el host (bind mount), luego
`docker restart caddy`. TLS se emite/renueva solo.

**Renovación de TLS atorada para 12 certificados (detectada 14-dic-2026).** El
24-oct los metadatos (`<dominio>.json`) de varios certificados quedaron a 0 bytes
en el storage de Caddy; desde entonces Caddy ponía la renovación en cola en cada
chequeo (cada 10 min, 700+ veces) sin intentarla, y esos certificados sólo vivían
en la memoria del proceso. Afectaba a `aijusticia.mx`, `www.laley.com.mx` y diez
de konen.guru (Netmaker dashboard/API, b2b-mim, materialesdelsureste, micsacv,
mim-design, mimty, darkserver, konen.guru, biow.com.mx, api.erp, mailpit).

**No hace falta recargar ni reiniciar Caddy** (el 14-dic este documento decía
lo contrario: era una conclusión sacada a los 13 min de esperar). Con el
`.json` reconstruido a mano, Caddy renueva solo en alguno de sus chequeos
siguientes (≈100 min), sin caída: así se renovaron `aijusticia.mx` y
`www.laley.com.mx` el 14-dic a las 22:52Z (vencen 14-mar-2027); los otros diez
se reconstruyeron el 16-dic a las 19:15Z.

Receta, sin caída y por certificado: verificar que `.crt` y `.key` correspondan
(mismo hash de llave pública), respaldarlos en `/root/cert-backup-<fecha>/` y
escribir con modo 600
`{"sans":["<dominio>"],"issuer_data":{"url":"https://acme-v02.api.letsencrypt.org/acme/cert/<serie>","ca":"https://acme-v02.api.letsencrypt.org/directory"}}`
(serie = `openssl x509 -noout -serial`; `sans` = los del propio certificado).
Quitar sólo el `.json` vacío NO basta: sigue sin intentarlo. Verificación:

```bash
docker logs caddy --since 3h 2>&1 | grep -E 'renewing certificate|renewed successfully|could not get certificate'
for d in aijusticia.mx konen.guru; do echo | openssl s_client -servername $d -connect 127.0.0.1:443 2>/dev/null | openssl x509 -noout -enddate; done
```

Respaldos: `/root/cert-backup-20261214/` y `/root/cert-backup-20261216/`. El
chequeo "certificado TLS" de `infra/salud.py` falla cuando queden ≤21 días.

### 3.2 VPS Producción (162.35.113.166)

**nginx** — `/etc/nginx/sites-available/aijusticia` (symlink en sites-enabled):
un solo `server { listen 6234; }` con los location de API → :8000 y el resto
→ :3000. `nginx -t && systemctl reload nginx` tras editar.

**systemd**:
```bash
systemctl status|restart|stop aijusticia-engine   # FastAPI
systemctl status|restart|stop aijusticia-web      # Next.js
journalctl -u aijusticia-engine -f                # logs
```

**Engine .env** — `/opt/aijusticia/engine/.env`:
```
LMSTUDIO_BASE_URL=https://api.minimax.io/v1    # MiniMax-M3.1-Flash (cloud); reasoning_effort: low lo fija chat_stream.py
PG_HOST=127.0.0.1                              # Postgres LOCAL de 162
PG_PORT=5432
PG_DB=aijusticia
PG_USER=aijusticia
PG_PASSWORD=<ver .env, NO commitear>
```
⚠ El túnel autossh de la Mac (`com.aijusticia.tunnel`) ya NO es necesaria
para el sitio; sigue instalada para los harvesters locales. Si quitas el
forward `5433`, verificar que nada use `127.0.0.1:5433` en el VPS.

### 3.3 Mac (casa)

| Servicio | Cómo arranca | Notas |
|----------|--------------|-------|
| Túnel | launchd `com.aijusticia.tunnel` | forward `-R 5433→Mac:5432` (fix 12-oct; el plist viejo apuntaba a 5433→5433 y la DB nunca llegaba) |
| Harvesters pesados | manual / setsid | ordenjuridico, estados (ver §5) |
| Entrenamiento Tlamatini | Soup CLI | `tohil/` (configs + Makefile) |

### 3.4 DB de producción (LOCAL en 162)

PostgreSQL 16 — 501,279 documentos, 19.5M chunks, 67 GB. De esos documentos,
450,955 tienen chunks (son los buscables); 50,324 no tienen texto ni chunks
(50,306 son tesis SJF sólo con rubro — ver §5).
Columnas clave añadidas el 12-oct-2026 (ver scripts):
- `documentos.titulo_search` — tsvector GENERATED de `titulo`
- `documentos_chunks.articulo_num` — int, primer artículo del chunk (backfill
  por rangos con regex; índice parcial)

**Clave primaria de `documentos` (restaurada 14-dic-2026).** La tabla de
producción NO tenía PK ni índice en `id` (el DDL de `setup_db.py` sí lo declara:
producción se creó con otro DDL). Dos consecuencias, ambas arregladas:
(1) cada búsqueda por `id` era un seq scan de ~250ms con 2 workers — ahora
0.13ms; (2) el 27-ago-2026 una copia de otra DB insertó filas con `id` explícito
y 7,102 ids quedaron repetidos (una tesis SJF y un aviso DOF/gaceta bajo el mismo
id: la recuperación unía cada chunk a los dos documentos). Se dio id nuevo a la
fila intrusa (la del 27-ago); el viejo se quedó con su tesis SJF y sus chunks.
Mapeo viejo→nuevo en la tabla `_rep_ids_duplicados_20261214` (rollback:
`UPDATE documentos d SET id = r.id_viejo FROM _rep_ids_duplicados_20261214 r
WHERE d.id = r.id_nuevo`, quitando antes la PK). Las 7,102 filas re-llavadas no
tienen chunks propios; en ~220 ids los chunks mezclados siguen bajo el id SJF.

Estado por fuente: `GET /corpus/status` (o ver https://aijusticia.mx/estado).

---

## 4. Operación diaria

### Arranque tras mantenimiento
```bash
ssh root@162.35.113.166 "systemctl restart aijusticia-engine aijusticia-web"
curl -s https://aijusticia.mx/health
curl -s -o /dev/null -w '%{http_code}\n' https://aijusticia.mx/estado
```
El sitio es autónomo (LLM cloud + DB remota): si la Mac se apaga, el sitio
sigue funcionando completo. La Mac solo hace harvesting y entrenamiento.

### Actualizar código — CI/CD (14-oct)

**El push a `main` deploya solo** (GitHub Actions): compila Python, build de
Next.js, deploy por rsync con la llave de CI, y gate de salud post-deploy.
Monitoreo externo cada 30 min (job `monitor` — falla solo en críticos).

```bash
make deploy       # manual, igual que CI (rsync + restart + gate de salud)
make salud        # chequeo integral (~15s, exit≠0 si algo crítico falla)
make salud-full   # + smoke real del chat
make bateria      # batería de evaluación contra producción
make deploy-data  # sincroniza data/ a 162 y 66
```

⚠ No borrar el `.env` del engine en el VPS (el rsync lo excluye).

**Nada a mano en los servidores.** Si algo se edita directamente en un server
(sin pasar por el repo), hay que traerlo al repo en el mismo cambio: el 23-nov
dos sesiones trabajaron a la vez sobre los mismos servidores y una dejó
`backup_db.sh` y la retención del storage fuera del repo. Comparar con:
`md5sum /opt/aijusticia/data/ingestion/backup_db.sh` contra `git show HEAD:data/ingestion/backup_db.sh | md5sum`.
Para exigir aprobación antes de deployar: GitHub → Environments → production →
required reviewers (la llave de CI vive en el secret `CI_SSH_KEY`).

### Verificar salud
```bash
make salud          # chequeo integral (~30s): HTTP + servidores, por SSH
make salud-full     # + un smoke real del chat
```
Lo mismo corre solo cada 30 min en CI (job `monitor`) y alerta una sola vez
por fallo (`infra/salud_ci.py`): repite a las 12h si persiste, y un fallo que
sale del reporte no vuelve a alertar. Incluye lo que antes pasaba inadvertido:
kills por OOM, resultado del mantenimiento nocturno, réplica off-site y disco
del storage.
- El mantenimiento se mira **7 noches atrás**, una entrada por noche fallida
  (evento: una alerta por noche). Con sólo la última, el barrido dominical falló
  tres domingos seguidos y el lunes decía "noche sin fallos".
- Si `/corpus/status` no recalcula, el chequeo de frescura del DOF FALLA en vez
  de dar un "ok" con datos viejos (su caché estuvo congelada del 23-nov al
  14-dic por un error del propio endpoint).

### Diagnóstico rápido
| Síntoma | Causa probable | Fix |
|---------|---------------|-----|
| 502 en dominio | app caída en 162 | `systemctl restart aijusticia-engine aijusticia-web` |
| `/health` ok pero sin respuesta | MiniMax cloud caído / API key | revisar `LMSTUDIO_BASE_URL` en el .env del VPS |
| Chat sin eventos `laws` | buscar_en_ley falla (col falta) | revisar `journalctl -u aijusticia-engine \| grep buscar_en_ley` |
| DB connection refused/fatal | postgres local de 162 caído | `ssh root@162.35.113.166 "pg_isready -h 127.0.0.1"` |
| Correo "OOM recientes" | un proceso nocturno se desbordó | `journalctl -k --since "-30 hours" | grep "Out of memory"`; todo paso nocturno debe correr bajo `systemd-run --scope -p MemoryMax=1500M` |
| Correo "réplica off-site … sin réplica en curso" | la réplica al storage no se lanzó | `tail /var/log/aijusticia_offsite.log`; espacio en el storage (`backup_db.sh` no lanza con <20GB libres) |
| `/corpus/status` lento | no debería: recalcula en segundo plano | `journalctl -u aijusticia-engine | grep corpus_status` |
| `/corpus/status` con `generado` viejo, o "frescura DOF: corpus/status congelado" | un worker no refresca su caché | `systemctl restart aijusticia-engine` y mirar `corpus_status.py` (bandera `_REFRESCANDO`) |
| ❌ "mantenimiento <fecha>" | un paso nocturno falló esa noche | `grep -B3 -A12 '<fecha>T08:30' /var/log/aijusticia_mantenimiento.log`; si es el barrido `--completo`, dejar la marca `/opt/aijusticia/.estado_limpieza/limpieza_full_pendiente` para que reintente al día siguiente (reanuda donde iba) |
| Correo "corrida … interrumpida" | el mantenimiento murió sin dejar FALLO ni fin (reinicio del server) | mirar `journalctl -b -1` y relanzar a mano bajo el tope de memoria |
| El app se reinició solo de madrugada | `apt-daily-upgrade` (dbus/cloud-init/libc) | normal: los servicios vuelven solos; si hay `/var/run/reboot-required`, el kernel nuevo NO aplica hasta reiniciar |

---

## 5. Corpus — estado y scripts (17 dic 2026)

Fuente de verdad: `https://aijusticia.mx/corpus/status` (el campo `generado`
dice cuándo se calculó) y `docs/components/data-consumer.md`.

"Con chunks" = documentos que la búsqueda puede devolver. En la mayoría de las
fuentes `documentos.texto` queda vacío a propósito y el texto vive en los
chunks: **todo lo que exporte texto (p.ej. el CPT de Tlamatini) debe leer los
chunks, no `documentos.texto`.**

| Fuente | Docs | Con chunks | Último ingreso | Estado |
|--------|------|-----------:|----------------|--------|
| DOF | 162,251 | 155,803 | diario (última edición 11-dic) | ✅ cron 17:30 UTC; cada edición entra el día siguiente. **6,448 filas sin chunks propios** (ids 4,604,453–4,611,554, sin tocar desde septiembre; ver «Ids duplicados» en §8): no las devuelve la búsqueda |
| SJF | 150,678 | 100,372 | diario | ⚠️ cron nocturno con watermark; **50,306 son sólo rubro** (sin texto ni chunks) |
| SentenciasEdomex | 63,211 | 63,211 | 23-sep | completa |
| SentenciasCDMX | 42,947 | 42,932 | 15-sep | completa |
| OrdenJuridico (32 estados) | 29,261 | 29,261 | 23-nov | estática (leyes estatales); re-troceada con el troceador corregido el 17-dic (ver abajo) |
| GacetaEstatal | 21,056 | 20,507 | **7-nov** | ❌ **sin cosecha en producción** (el scheduler sólo existió en 182); diagnóstico por estado del 17-dic: §5. Las 549 sin chunks son las que no tienen texto |
| UNAM-Tesis | 17,616 | 17,616 | 6-nov | completa |
| GacetaCDMX | 4,397 | 4,396 | 18-sep | estática |
| Sentencias Chiapas, BC, Qro, Sonora | 7,174 | 7,174 | sep | completas de su manifiesto |
| LeyesBiblio | 1,138 | 1,138 | **16-dic** | ✅ refresco semanal (lunes) de las 24 leyes clave, paso 5 del mantenimiento; las otras ~800 son copias de GitHub (18-sep) sin código oficial |
| Otras (SCJN-Libros, JustiaEstatal, LexMX, doctrina, preguntas) | 1,579 | 1,579 | ago–sep | estáticas |
| **Total** | **501,308** | **443,989** | | 20.09M chunks (medido el 17-dic; sin chunks: 50,306 tesis SJF sólo rubro, 6,448 DOF re-llavadas, 549 GacetaEstatal sin texto, 16 sueltas) |

Las 50,306 tesis SJF sin cuerpo tienen `registro_sjf` y `url_origen`: se
recuperan con `data/ingestion/enriquecer_sjf.py` (descarga el texto del endpoint
de detalle). Antes de correrlo hay que corregir su criterio de "ya enriquecida"
(hoy mira `texto`; debe mirar si tiene chunks, o volverá a bajar 90 mil tesis
que ya los tienen).

### Mantenimiento del corpus (cada paso con tope de memoria y plazo)
```bash
cd /opt/aijusticia/engine
# incremental (lo que corre cada noche):
systemd-run --scope -p MemoryMax=1500M -p MemorySwapMax=0 nice -n 19 \
  timeout 180m .venv/bin/python scripts/quality/limpieza_profunda.py
# barrido completo reanudable: SÓLO cuando existe la marca limpieza_full_pendiente
# (ya no corre solo: reescribe ~90% de los chunks y agotaba su plazo cada noche)
#   ... --completo
# traer documentos de otra DB sin pisar nada:
  ... scripts/ingestion/importar_jsonl_documentos.py <export.jsonl.gz>
```
Nunca re-ingerir una fuente completa con los ingesters: reescriben todos sus
chunks y pisan texto limpio con texto crudo (Nov 2026: 4.6M de filas por noche).

### Troceador corregido y restauración de líneas de números (16 dic 2026)

Dos defectos del troceador (`engine/ai_justicia/corpus/store.py`), corregidos el
16-dic y con pruebas en `engine/tests/test_troceador.py`:
- sólo partía por "Artículo N" escrito exactamente así: 6,553 leyes estatales lo
  escriben en MAYÚSCULAS y ~4,000 sin acento, y ~4,000 usan "Art.";
- las rebanadas de un texto largo cortaban a media palabra.

Corregir el troceador no re-trocea lo que ya está dentro: lo hace
`data/quality/retranchar_leyes.py` (paso 6 del mantenimiento). La pasada
completa del 17-dic tardó 60 minutos (40,470 documentos; 3.80M de chunks
borrados y 4.40M insertados): ~2,300 filas por segundo, no las 410 que daba
una prueba corta. Sólo cuesta donde hay que escribir: en modo `--sin-escribir`
comparar las cuatro fuentes de leyes tarda 5 minutos.

**Lo que la limpieza vieja borró.** Hasta el 15-dic `limpiar()` borraba toda
línea que sólo contenía un número ("es un folio"). En gacetas y ordenamientos
también son datos: años modelo, columnas de tablas, números de cargos. La regla
ya no existe. Lo borrado se restaura desde el dump previo
(`PRE_BARRIDO.sql.gz`, 04:00 del 15-dic) con `data/quality/restaurar_numeros.py`:
1. `--fase extraer --solo-leyes`: recorre el dump y deja los textos originales
   con líneas de números en `candidatos.jsonl.gz` (467,479 chunks de 23,512
   documentos de leyes).
2. `--fase coser`: para los documentos que SÍ tienen texto. La limpieza
   incremental de antes del 15-dic ya les había quitado las líneas a
   `documentos.texto`: sólo quedaban en los chunks del dump. Vuelve a poner cada
   corrida de números con sus líneas vecinas, en orden, copiando el trozo exacto
   del chunk. **Verificación fuerte**: cada chunk del dump debe quedar
   literalmente dentro del texto cosido; si no, el documento no se toca.
   Resultado del 16-dic: **15,273 documentos cosidos y verificados, 554,175
   líneas**; 1,217 sin texto (van por sus chunks); 3,719 con alguna línea que
   quedaría fuera de lugar y 1,321 donde no encaja (sin tocar); 1,979 cuyas
   líneas sólo están en el borde de un chunk (sin tocar).
3. `--fase aplicar --aplicar --solo documentos|chunks`: escribe el texto original
   limpio con la limpieza de hoy, sólo si el texto actual es EXACTAMENTE el que
   dejó la limpieza vieja. Al final de la cadena, para los chunks de los
   documentos sin texto.

Orden en el mantenimiento (marca `leyes_reparar_pendiente`, paso 6): coser →
aplicar documentos → re-trocear → aplicar chunks. Reanudable, cada paso con
plazo. **OJO:** el re-troceo regenera los chunks desde `documentos.texto`; si
ese texto perdió líneas hay que coserlas antes. Si algún día se vuelve a armar
esta cadena, después de `aplicar chunks` faltan dos pasos que esta vez se
corrieron a mano: `coser_chunks_exactos.py --aplicar` y otro re-troceo (el
motivo, en «Resultado»).

**Resultado (17-dic-2026; la marca ya se retiró).** Coser: 15,273 documentos
(16-dic). Re-troceo: completo en una noche, 40,470 documentos (OrdenJuridico
29,250, GacetaEstatal 10,424, LeyesBiblio 796); 3.80M de chunks borrados y
4.40M insertados. Aplicar chunks: 11,725 chunks con sus líneas de vuelta.
Esa noche salieron tres defectos, los tres corregidos el mismo día:
- `retranchar_leyes.py` se caía al terminar con una fuente sin texto (LexMX
  nunca crea el archivo de avance) y cortó la cadena antes del último paso;
- `--sin-escribir` guardaba igual el archivo de avance: una corrida verdadera
  posterior habría reanudado casi al final y se habría saltado los documentos.
  Ya no lo guarda;
- `aplicar --solo chunks` estaba pensado para los documentos sin texto, pero
  alcanzó a 4,010 chunks de documentos CON texto (filtra por tipo de
  candidato, no por si el documento tiene texto): 1,076 documentos quedaron
  con las líneas en el chunk y no en el texto, y un re-troceo las habría
  borrado. Los cerró `data/quality/coser_chunks_exactos.py`: sustituye en
  `documentos.texto` la pieza exacta que dejó la limpieza vieja (comprobada
  por hash) por el texto restaurado del dump y vuelve a trocear (1,076
  documentos, 5,235 líneas). En otros 10 documentos el trozo nuevo coincidía
  con el limpio viejo y `aplicar` repuso una línea que el texto sí tenía:
  bastó volver a correr el re-troceo.
Verificado después: ninguna ley con texto sin chunks; en una muestra de 154
documentos con líneas de números, todas están en sus chunks; una pasada
completa en `--sin-escribir` sobre las cuatro fuentes no encuentra nada que
cambiar.

Lo que falta: los ~7,000 documentos con texto que no se pudieron coser (la
causa más común es que el texto del documento y sus chunks del dump ya no son
el mismo contenido, o líneas vecinas repetidas como "Aguascalientes"); 883
documentos SIN texto (10,053 chunks) cuyos chunks se volvieron a trocear
después del dump, así que la restauración exacta los rechaza (hay que coser
sobre los chunks unidos, guardar el resultado como su texto y re-trocear); y
las fuentes que
no son leyes: en el dump había 3 millones de chunks con líneas de números
(UNAM-Tesis 1.2M y SentenciasEdomex 1.0M, casi todas folios; OrdenJuridico
433,709, GacetaCDMX 159,413, SentenciasCDMX 25,843 y LexMX 739 con muchas tablas).
Para ésas conviene restaurar sólo los chunks tipo tabla, no los folios.

### Fuentes estatales: diagnóstico por estado (17 dic 2026)

`source_health` marcaba 26 fuentes de `GacetaEstatal` como degradadas. Se midieron
las 31 a mano — la sonda `data/harvesters/probar_fuentes_estatales.py` (sólo
lectura) desde 162 y `curl` desde la Mac — **sin cambiar nada en producción**.
Conclusión: casi ningún portal está muerto. 24 se pueden cosechar y la mayoría
de los fallos son nuestros.

Lo que falla de nuestro lado:
1. **Nada corre.** El último turno programado de una fuente estatal fue el 5-sep
   en 182 (`ingestion_runs`: 592 filas del 27-ago al 5-sep, 3 en `running`).
   Los errores que guarda `source_health` son de entonces; el de 11 estados
   ("ON CONFLICT… no unique index") ya no aplica: `uq_doc_fuente_dedup` existe.
2. **Aun corriendo no serviría.** `dedup_key = titulo + fecha_publicacion` y los
   adaptadores ponen `fecha_publicacion = hoy`: cada turno crea OTRA copia de
   cada documento (21,056 filas para 8,052 URLs distintas), vuelve a bajar todo
   y reescribe todos sus chunks con texto crudo.
3. **Word en Linux.** El adaptador genérico convierte .doc/.docx con `textutil`,
   que sólo existe en macOS: en 162 quedan vacíos. Son ~1,050 entre las fuentes
   que sí listan hoy (Tlaxcala 202, Nuevo León 175, Hidalgo 173, Nayarit 172,
   Baja California 166, Durango 151) más los 334 de BCS. En 162 están las
   herramientas: `antiword` (probado: Código Civil de BCS, 1.0M caracteres) y
   zip para .docx (probado: Constitución de Tlaxcala, 396K).
4. **El adaptador genérico sólo ve `href="….pdf|.doc|.docx"`.** No ve `onclick`,
   enlaces sin extensión ni leyes en páginas HTML, y toma cualquier documento:
   los 7 "docs" que hoy lista de Zacatecas son avisos de transparencia y los 2
   de Aguascalientes, formatos administrativos.
5. Cinco adaptadores (Sonora, Sinaloa, Chiapas, SLP, Veracruz) piden Playwright,
   que no está instalado en 162. Para Chiapas ya no hace falta (ver tabla).
6. **Los servidores están en EE. UU.**: dos portales sólo responden a IPs de México.

| Grupo / estado | Medido el 17-dic | Qué le falta |
|---|---|---|
| **A. El listado funciona hoy desde 162 con el código actual (15)** | | |
| Durango | 354 docs (203 PDF, 151 Word) | Word en Linux + escritura segura |
| Nayarit | 370 (198 PDF, 172 Word) | ídem |
| Baja California | 333 (167 PDF, 166 .doc) | ídem |
| Tlaxcala | 405 (203 PDF, 202 .docx) | ídem |
| Nuevo León | 177 (175 Word; adaptador propio) | ídem |
| Hidalgo | 345 (172 PDF, 173 Word) | ídem |
| Guanajuato | 329 | escritura segura (el error de SSL es de la sonda: el adapter usa `verify_tls=False`) |
| Michoacán | 185 PDF | escritura segura |
| Tabasco | 195 PDF | escritura segura |
| Querétaro | 112 (111 PDF, 1 .doc) | escritura segura |
| Quintana Roo | 56 PDF | escritura segura |
| Chihuahua | 13 (8 PDF, 5 .doc), paginado | escritura segura |
| Colima | 28 (21 PDF, 7 .docx) | escritura segura |
| Yucatán | 2,260 enlaces a documentos en el listado | escritura segura |
| Jalisco | el listado responde desde 162 (adaptador propio) | escritura segura; volver a medir la paginación completa (la sonda se pasó de plazo) |
| **B. El portal vive, pero el adaptador mira donde ya no están o no ve sus enlaces (9)** | | |
| Morelos | `portal_url` apunta al inicio; las leyes están en `/normatividad/` (28 docs, visto también desde 162) | corregir la URL |
| Guerrero | ídem; son 5 páginas (`/legislacion/leyes-ordinarias.php` sola trae 274 PDF; 162 la alcanza) | varias páginas de listado |
| Chiapas | 151 enlaces en `onclick="goToUrl('…pdf')"`; 162 bajó uno (186 págs.) sin navegador | leer el `onclick`; no necesita Playwright |
| Campeche | 157 enlaces sin extensión `…/~documents/leyes/<nombre>/?layout=file` → PDF (7 págs. desde 162) | seguir ese enlace |
| Puebla | 137 enlaces `option=com_docman&task=doc_download&gid=N` + 37 categorías → PDF (20 págs. desde 162). Desde la Mac `curl` recibe un reto de Cloudflare; 162 no | seguir esos enlaces |
| Baja California Sur | listado mudado a `/index.php/trabajos-legislativos/leyes`: 334 .doc | URL + Word |
| Oaxaca | mudado a `/legislaciones/legislacion_estatal.html` (más `marco-normativo.html` y `legislacion_municipal.html`): 224 docs | URL |
| Zacatecas | 144 leyes, una página HTML por ley (`/65/ley&cual=N`) con su PDF | dos pasos (listado → ley → PDF) |
| Aguascalientes | tabla de 145 leyes con fechas de reforma en el HTML, sin enlace por renglón (la descarga va por script) | encontrar cómo descarga |
| **C. Sólo responde a IPs de México (2)** | | |
| Veracruz | 200 en 0.5 s desde la Mac (13 docs); 162 agota el plazo en 80 y 443 | cosechar desde la Mac (OrdenJuridico: 2,446) |
| Estado de México | sólo negocia TLS 1.2 sencillo: `curl --tls-max 1.2 --ciphers ECDHE-RSA-AES256-GCM-SHA384 --no-alpn` → 470 KB en 0.3 s; el handshake normal se cae y 162 no conecta. Adaptador por patrón `leyvig001..268.pdf` | cosechar desde la Mac (OrdenJuridico: 2,449) |
| **D. Cerrado a lo que no sea navegador, desde ambos países (4)** | | |
| Tamaulipas | 403 en `/LegislacionEstatal/` también desde la Mac con encabezados de navegador | navegador real, y no es seguro; de momento OrdenJuridico (718) |
| San Luis Potosí | Sucuri: 307 «Javascript is required» | ídem (OrdenJuridico: 251) |
| Sonora | lista renderizada en el navegador (`_leyesView.js`) con reCAPTCHA | ídem (OrdenJuridico: 269) |
| Sinaloa | app Angular en un iframe (`gaceta.congresosinaloa.gob.mx/#/leyes`); no se halló su fuente de datos | hallar su API o navegador (OrdenJuridico: 474) |
| **E. Su sitio está caído (1)** | | |
| Coahuila | el dominio sirve la página por defecto del hosting y `/portal/…` no responde, desde ambos países | reintentar más adelante (OrdenJuridico: 2,429) |

Plan propuesto (pendiente de aprobación; nada aplicado):
1. Antes de escribir cualquier cosa, rehacer la escritura: identidad por
   `url_origen` (no por título + fecha), no bajar lo que no cambió
   (Last-Modified / ETag / tamaño), Word con `antiword` y zip, filtro de sólo
   leyes (sección y título), tope de tiempo y memoria por fuente, y correr como
   paso del mantenimiento nocturno, no como scheduler residente.
2. Adaptadores pequeños para el grupo B, cada uno verificado con un listado en
   seco antes de su primer turno.
3. Veracruz y Estado de México: desde la Mac, a mano o mensual.
4. Grupo D y Coahuila: se quedan con OrdenJuridico; reintentar cada trimestre.
5. Antes del primer turno: quitar las ~13,000 copias redundantes de
   GacetaEstatal. **BORRA filas y sus chunks: requiere visto bueno del dueño.**

---

## 6. Modelo en producción

| Componente | Valor |
|------------|-------|
| LLM | MiniMax-M3.1-Flash (cloud, `reasoning_effort: low`; M3 forzaba razonamiento y devolvía streams vacíos) |
| Chat | 2 agentes: Izel (conversacional, streaming SSE) + Bibliotecario (leyes) |
| Streaming | `POST /chat/stream` — eventos `token`/`laws`/`done`/`reset` |
| Embeddings | desactivados; recuperación 100% FTS español (GIN tsvector) |
| DB | PostgreSQL 16 local de 162 — 501,279 docs, 19.5M chunks (ver §3.4 y §5) |

### Guardas del chat (implementadas en chat_stream.py)
- Purga de caracteres CJK por token (M3 desliza chino en español)
- Detección de repetición degenerada → reintento + evento `reset`
- `enable_thinking` off en llamadas cortas
- Prompt anti-voseo (español mexicano, de tú)

### Entrenamiento Tlamatini (en la Mac)
Ver `tohil/` (Makefile, configs Soup, eval_bateria.py) y `docs/`.

---

## 7. Seguridad

- **SSH sólo con llave en los cinco servidores** (aplicado 23-nov-2026). Hasta
  ese día los cinco tenían `PasswordAuthentication yes` + `PermitRootLogin yes`
  — este documento ya decía "sólo con llave" y era falso — y la producción
  estaba bajo fuerza bruta como root (5,500 intentos fallidos en 3 horas). Ninguna
  contraseña llegó a aceptarse. Drop-in `/etc/ssh/sshd_config.d/00-solo-llave.conf`
  (`PasswordAuthentication no`, `PermitRootLogin prohibit-password`).
  **Rollback:** borrar ese archivo y `systemctl reload ssh`.
  Llaves en uso: la del dueño (Mac) y `ci@aijusticia` (162, 66, storage).
- Un VPS que no está en este runbook entra a 182 por SSH: llave
  `root@vps3610288.trouble-free.net`, desde 162.35.184.145 (Interserver), una
  sesión cada ~9 segundos. Está autorizado en el `authorized_keys` de 182 y
  **el dueño lo confirmó como propio (23-nov-2026)**. Si se cancela 182, ese
  trabajo empezará a fallar: revisarlo antes.
- El :6234 del VPS es HTTP plano — solo aceptable porque viaja entre
  servidores propios; si se expone a internet directo, poner TLS o restricción
  por IP en nginx (`allow 192.227.167.147; deny all;`)
- PostgreSQL de producción: localhost + 66.154.100.25 únicamente (scram).
- La frase de recuperación NUNCA sale del navegador del usuario (solo hash Argon2/PBKDF2 en DB)
- Bóveda de archivos: cifrada en cliente (fase C)
- Tokens de dispositivo: SHA-256 hasheados en `actores.token_dispositivo_hash`
- Google OAuth: listo pero inactivo — requiere `NEXT_PUBLIC_GOOGLE_CLIENT_ID` +
  `GOOGLE_CLIENT_SECRET` en el VPS (`/opt/aijusticia/app/.env.production`) y
  rebuild; callback: `https://aijusticia.mx/api/auth/google/callback`

---

## 8. Pendientes conocidos
- [x] ~~Decidir retención del storage~~ — 10 dumps (23-nov-2026).
      `/usr/local/bin/backups_retention.sh` + `/etc/cron.d/backups-retention`
      en el storage; copias en `infra/storage/`.
- [ ] **Cosecha de leyes estatales**: nada corre desde el 5-sep (182). Diagnosticado
      el 17-dic (§5): 24 portales se pueden cosechar; lo que estorba es de nuestro
      lado (identidad por fecha, Word con `textutil`, adaptador que sólo ve
      `href` a .pdf/.doc). Plan de 5 puntos en §5, pendiente de aprobación. El
      punto que borra (las ~13,000 copias redundantes) necesita visto bueno.
- [x] ~~Refresco automático de leyes federales~~ — semanal, los lunes (paso 5 del
      mantenimiento, 16-dic-2026): 24 leyes clave con su fecha de última reforma.
      Hasta ese día 7 claves eran inventadas y daban 404 (Código de Comercio, Ley
      de Amparo, Concursos Mercantiles, Migración, Agraria, LNSIJPA, CFPC).
- [ ] Cancelar el VPS de 182 (su contenido útil ya está en producción).
- [ ] DNS aijusticia.com.mx → 192.227.167.147 (Caddy ya listo)
- [ ] Google OAuth: crear proyecto Google Cloud + secrets
- [ ] Fase C: bóveda cifrada de documentos (UI + WebCrypto)
- [ ] Fase D: compartir dossiers con abogados + audit log + directorio
- [x] ~~Monitoreo externo~~ — CI monitor cada 30 min, integral, con alertas deduplicadas
- [x] ~~Respaldos de la DB~~ — diario, verificado, con réplica off-site
- [ ] **50,306 tesis SJF sin cuerpo** (sólo rubro): corregir `enriquecer_sjf.py`
      (saltar las que ya tienen chunks) y correrlo bajo el tope del mantenimiento.
- [ ] **Ids duplicados, segunda parte**: las 7,102 filas re-llavadas el 14-dic
      (DOF/gaceta) no tienen chunks propios y en ~220 ids los chunks siguen
      mezclados bajo la tesis SJF: re-ingerir esos documentos desde su `url_origen`.
      Medido el 17-dic: **6,448 documentos DOF sin chunks** (ids 4,604,453–4,611,554,
      notas del 30-jul-2021 al 27-ago-2026, sin tocar desde septiembre), de ellos
      842 con texto (basta re-trocearlos) y 5,606 sin texto (volver a bajarlos: los
      6,448 conservan su `nota_detalle` de dof.gob.mx).
- [ ] **Reinicios pendientes de kernel** (unattended-upgrades ya instaló): 162
      (corre 7.0.0-38, instalados hasta -48 + libc6 + dbus), storage (5.15.0-88),
      RackNerd. Un reinicio son ~1–2 min de caída: elegir el momento.
- [x] ~~Recargar Caddy~~ — no hacía falta: metadatos reconstruidos (§3.1) y
      Caddy renueva solo. La cola de 12 quedó resuelta el 17-dic (10:30 UTC):
      diez los renovó Caddy solo entre el 16-dic 18:00 y el 17-dic 10:30, y los
      otros dos (`mailpit.konen.guru`, `api.erp.konen.guru`) ya no están en el
      Caddyfile: certificados huérfanos, no los sirve ni los renueva nadie. El
      próximo vencimiento de un sitio configurado es `erpv2.konen.guru`
      (25-ene-2027; Caddy lo renueva por sí solo hacia el 26-dic).
- [x] ~~Re-troceo de leyes con el troceador corregido~~ — hecho el 17-dic en una
      noche (60 min); la marca `leyes_reparar_pendiente` se retiró ese día (§5).
- [ ] **Restauración de líneas de números que falta** (§5): ~7,000 documentos de
      leyes con texto que no se pudieron coser con verificación; 883 documentos
      sin texto (10,053 chunks re-troceados después del dump: coser sobre los
      chunks unidos y guardar el resultado como su texto); y las fuentes que no
      son leyes (para ésas conviene restaurar sólo las tablas, no los folios).
      El dump `PRE_BARRIDO` y `candidatos.jsonl.gz` se conservan para eso.
- [x] ~~Restaurar celdas de tablas borradas por la limpieza~~ — hecho para las
      leyes el 16-dic (§5): 15,273 documentos cosidos y verificados; lo que
      queda, en el punto anterior. La regla "línea de sólo números = folio"
      borró datos en gacetas y ordenamientos; el barrido del 15→16-dic pasó por
      los documentos con id ≤ 3,175,029. El texto anterior a ese barrido está en
      el dump `aijusticia_20261215_0400.sql.gz`, preservado fuera de la retención
      como `/srv/archive/aijusticia_20261215_0400_PRE_BARRIDO.sql.gz` en el
      storage (copia local en `/opt/aijusticia/restauracion/` de 162).
- [ ] RackNerd (Caddy): disco al 73% tras limpieza (2.4 GB libres; era 85%);
      swap casi lleno. Su journal y los logs de contenedores vuelven a crecer.
      Entradas muertas que Caddy todavía intenta renovar (sin DNS o sin
      certificado): `erp.konen.guru` y `erpdemo.konen.guru` (certificados
      vencidos en sep/oct, ya no resuelven), `vozclara.online` y `www.vozclara.online`
      (sin llave). Certificados huérfanos de sitios que ya no están en el
      Caddyfile: `mailpit.konen.guru` y `api.erp.konen.guru`. No afectan a
      ningún visitante; limpiarlas del Caddyfile es
      del dueño (regla: NO TOCAR Caddy).
- [ ] 182: disco al 99% y sigue corriendo su cron diario (06:30 UTC) y el
      engine/web; cancelar el VPS (antes, revisar qué hace `vps3610288` ahí).
- [ ] 66 (bandit): ocioso desde el 6-nov (sin cron, sin cosechas); decidir si se
      apaga o se usa para la cosecha de gacetas.
- [ ] Export CPT: `prep_cpt_completo.py` lee `documentos.texto`, vacío en 334K
      documentos — debe armar el texto desde los chunks.
- [ ] CPT Tlamatini v1: exportar el corpus desde 162 (`prep_cpt_completo.py`)
- [ ] Voz (TTS/STT) en el chat — sesión 3 del plan de rediseño

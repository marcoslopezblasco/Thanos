# Documentación técnica del backend de Arbitroly

> Estado auditado: 18 de julio de 2026. Esta documentación describe el código presente en este paquete, no el README histórico. No contiene secretos ni valores del `.env` operativo.

## 1. Resumen ejecutivo

Arbitroly es un servicio monolítico Python/FastAPI que descubre mercados binarios equivalentes en Polymarket y Kalshi, mantiene precios y libros en tiempo real, calcula arbitrajes netos de comisiones, abre y cierra posiciones en ambos venues y reconcilia el resultado económico al liquidarse los mercados.

El mismo proceso ejecuta cinco responsabilidades:

1. API REST y WebSocket para el dashboard.
2. Adaptadores REST/WebSocket de Polymarket y Kalshi.
3. Motor automático de arbitraje y ejecución de órdenes.
4. Persistencia SQLite, ledger de P&L y auditoría.
5. Workers de redención Polymarket y reconciliación de settlements.

No hay cola, Redis ni servicio separado. El estado durable está en SQLite; cachés, locks y snapshots de mercado están en memoria. El despliegue incluido ejecuta una única instancia detrás de nginx mediante systemd.

## 2. Arquitectura

```text
React/Vite
   |  REST /api + WS /ws/markets
nginx (Basic Auth opcional, TLS opcional)
   |
FastAPI main.py
   +-- market_stream.py ---- WS Polymarket / WS Kalshi
   |       +--------------- REST bootstrap/fallback
   +-- bot_engine.py ------- arb_math.py + depth.py
   |       +--------------- trading.py -> órdenes reales
   +-- ai_pair_review.py --- heurística + proveedor LLM opcional
   +-- polymarket_redeemer.py -> relayer Polymarket
   +-- settlement_reconciler.py
   +-- store.py ------------ SQLite
```

En el evento `startup`, FastAPI arranca `MarketStream`, `BotController`, `PolymarketRedeemer` y `SettlementReconciler`. En `shutdown` los cancela en orden inverso. Todos son singletons importados por `main.py`.

### Restricción de escalado

El diseño asume un proceso. Los locks de escaneo, caches, claims transitorios y conexiones WebSocket son locales. Aunque `live_pair_claims` reduce duplicados de apertura en SQLite, ejecutar varias réplicas produciría streams y workers duplicados y no ofrece una elección de líder distribuida. No escalar horizontalmente sin separar workers y añadir coordinación.

El despliegue active-passive usa `ARBITROLY_NODE_ROLE`. `primary` ejecuta todos
los workers; `standby` solo mantiene market data y dashboard, bloquea endpoints
de ejecución y no arranca bot, redeemer ni reconciliador. Es un failover manual:
no sustituye la copia consistente de SQLite ni implementa elección distribuida.

## 3. Flujos principales

### 3.1 Descubrimiento y datos en vivo

- Los endpoints generales consultan Gamma (Polymarket) y Trade API v2 (Kalshi), normalizan cada mercado y usan un caché TTL en memoria.
- Una respuesta upstream fallida puede devolver la última caché expirada con `warning`; sin caché devuelve HTTP 502.
- Las parejas de la whitelist se convierten en targets de `MarketStream`.
- El stream hace bootstrap REST de mercados y libros, se suscribe a ambos WebSockets y mantiene libros normalizados.
- Polymarket aporta libros por token YES/NO. Kalshi expone bids; el código deriva los asks como `1 - bid` del lado opuesto.
- Cada cambio incrementa una secuencia y despierta al WebSocket del dashboard y, si está habilitado, al bot dirigido por eventos.
- Si un libro Kalshi aparece cruzado se agenda un resync REST. Si el cache de libro no sirve, el análisis de profundidad cae a REST.

### 3.2 Selección de pares

La UI propone candidatos con matching local. `ai_pair_review.py` aporta una segunda revisión:

- Normaliza texto y extrae entidades, competición, género, tipo de mercado, empate, props, línea, etapa y periodo.
- La heurística detecta incompatibilidades y produce verdict, confidence, `yesMapping` y flags.
- Opcionalmente consulta proveedores OpenAI-compatible, OpenAI Responses/Chat, Gemini, OpenRouter, Groq, DeepSeek u Ollama.
- Los resultados se cachean en `ai_pair_reviews` usando `pair_key`, hash de reglas y hashes de ambos mercados.
- `yesMapping=kalshi_yes` significa que YES de Polymarket representa el mismo suceso que YES de Kalshi; `kalshi_no` invierte la semántica y cambia las combinaciones de cobertura.

La whitelist es la fuente de universo para el bot. Un par suele tener ID `polyId::kalshiId`.

### 3.3 Matemática de arbitraje

Para cada pareja se evalúan dos direcciones:

- Mapping normal: A compra Poly YES + Kalshi NO; B compra Poly NO + Kalshi YES.
- Mapping invertido: A compra YES + YES; B compra NO + NO.

La ventaja bruta por contrato es `1 - ask_poly - ask_kalshi`.

La ventaja neta descuenta:

- Comisión Polymarket específica del mercado si Gamma/CLOB aporta schedule; si no, usa el fallback configurado. La fórmula soporta `rate * (p * (1-p))^exponent`.
- Comisión Kalshi `fee_rate * p * (1-p)`.

`arb_math.py` calcula edge, contratos, capital, fees, profit bloqueado y P&L no realizado. `depth.py` simula VWAP de ambos libros y hace búsqueda binaria del máximo tamaño que mantiene edge mínimo, slippage por pierna y límite en dólares.

### 3.4 Ciclo del bot

Modos persistidos:

- `off`: observa, no ejecuta.
- `test`: pasa por el flujo operativo habilitado por el código; no debe confundirse con `TRADING_MODE=dry_run`, variable que el motor actual no lee.
- `on`: habilita operación live si pasa el execution-health gate.

Cada cambio de modo reinicia el warm-up. El primer scan no ejecuta; arma la ejecución para el siguiente. El loop puede despertar por eventos de mercado con debounce o por intervalo.

Orden del scan:

1. Carga settings, whitelist y posiciones abiertas.
2. Limita el scope a mercados modificados cuando el trigger es event-driven.
3. Refresca snapshots dirigidos y balances.
4. Evalúa recuperación de posiciones one-sided y sustitutos análogos.
5. Evalúa cierres.
6. Evalúa nuevas aperturas, límites de riesgo y duplicados.
7. Registra resumen, rechazos, errores y siguiente ejecución.

Guardas principales:

- Edge neto mínimo y datos suficientemente recientes.
- Profundidad, slippage y tamaño mínimo de compra Polymarket.
- Balance por venue, capital total y máximo de posiciones.
- Mínimo de horas hasta cierre y cooldown por miss de liquidez.
- Límite diario de operaciones/pérdida.
- Fallos consecutivos y circuit breaker.
- Preflight de geoblock Polymarket.
- Smoke test live cuando está requerido.
- Posiciones live one-sided, opcionalmente bloqueantes.
- Claim durable para impedir dos aperturas simultáneas del mismo par.

### 3.5 Ejecución de órdenes

`trading.py` contiene la frontera de riesgo. Los handlers async delegan trabajo bloqueante a threads.

Antes de abrir:

- Vuelve a leer mercados/libros y valida edad.
- Recalcula caps de precio y edge si se permite ajuste edge-aware.
- Reduce tamaño únicamente ante misses tipados de liquidez si `allow_shrink` está activo.
- Comprueba geoblock antes de enviar primero a Kalshi.
- Con `first_venue=auto` prioriza la pierna más delgada para reducir exposición unilateral.

Estrategias:

- `sequential`: envía una pierna y luego la otra.
- `concurrent_fok`: lanza ambas FOK concurrentemente y verifica fills.

Las órdenes Polymarket usan el SDK/cliente seguro y token IDs cacheados. Kalshi usa REST firmado RSA-PSS y client order IDs. Los precios se cuantizan y se verifican fills.

Si solo llena una pierna, se intenta unwind. Si no puede neutralizarse, se lanza `OneSidedOpenError`; el bot persiste una posición con `recoveryState=one_sided` y reintenta completar la contraparte. Puede detener recuperación o buscar una pareja análoga compatible. Esta es la condición operacional de mayor riesgo.

Los misses de precio/liquidez anteriores a fills son recuperables y no disparan automáticamente el circuit breaker. Errores tras un fill se consideran críticos.

### 3.6 Cierres y settlement

Los cierres activos venden ambas piernas mediante límites mínimos y FOK. El bot puede cerrar por take profit, stop loss, múltiplo del spread, proximidad al cierre o reversión del edge, sujeto a profit mínimo configurado.

`SettlementReconciler` corre independientemente:

- Carga posiciones abiertas y obtiene mercados específicos.
- Infiere ganador Polymarket por outcome/estado/precio terminal tras el cierre.
- Lee settlement de Kalshi por result/settlement value.
- Registra settlements por venue en `pnl_ledger`.
- Para posiciones one-sided puede cerrar cuando la única exposición real está liquidada.
- Cuando ambas exposiciones requeridas están confirmadas crea una fila final `position_realized` y cierra la posición.

`PolymarketRedeemer` también es independiente del modo del bot:

- Consulta posiciones `redeemable=true` para el wallet configurado.
- Agrupa por condition ID.
- Codifica `redeemPositions(..., [1,2])` y envía por relayer.
- Persiste pendientes en `bot_state`, reconcilia el estado del relayer y cruza actividad de redención.
- Escribe entradas idempotentes en el ledger mediante `ref_id` único.

`corrected_settlement_backfill.py` es una utilidad offline para reparar ledger y posiciones históricas con actividad verificada.

## 4. Persistencia

Ruta: `ARBITROLY_DB_PATH`, alias legacy `THANOS_DB_PATH`; por defecto `data/arbitroly.sqlite3`, o `data/thanos.sqlite3` si existe.

SQLite se abre con `check_same_thread=False` y un `threading.RLock`. Cada mutación hace commit inmediato. No hay ORM ni migrador formal; `_init()` crea tablas y aplica una migración puntual para `yes_mapping`.

| Tabla | Propósito |
|---|---|
| `app_settings` | JSON key/value; contiene `bot_settings`. |
| `whitelisted_pairs` | Parejas aprobadas y mapping YES. |
| `positions` | Índice de estado/fechas y payload completo JSON. |
| `live_pair_claims` | Exclusión por combinación Poly/Kalshi. |
| `bot_logs` | Auditoría de scans, órdenes, warnings y breakers. |
| `bot_state` | Runtime, warm-up, cooldowns, smoke, pendientes del redeemer. |
| `ai_pair_reviews` | Revisión semántica cacheada y hash de reglas. |
| `pnl_ledger` | Eventos económicos idempotentes; índice único parcial sobre `ref_id`. |

Los payloads públicos usan mayormente camelCase, mientras columnas y código interno mezclan snake_case. `store.py` es el adaptador de esa frontera.

### Settings efectivos por defecto

Los settings guardados en SQLite prevalecen sobre defaults de código. Valores clave: modo `off`, scan 5 s, event-driven activo, debounce 250 ms, edge mínimo 5%, slippage 1%, trade fijo USD 100, capital máximo USD 1.000, tres posiciones, 24 h mínimas al cierre, fees fallback Poly 2% y Kalshi 7%, pérdida diaria USD 100, 20 trades/día, tres fallos consecutivos, estrategia secuencial y smoke test requerido por defecto.

Para conocer producción, usar `GET /api/bot/status`; no deducirla del `.env`.

## 5. Contrato HTTP y WebSocket

FastAPI expone OpenAPI automáticamente en `/docs` y `/openapi.json` si nginx permite esas rutas. La mayoría de payloads dinámicos no tiene schema Pydantic estricto.

### Mercados e IA

| Método | Ruta | Función |
|---|---|---|
| GET | `/api/markets/polymarket` | Descubrimiento con search, fechas, volumen, liquidez, páginas y refresh. |
| GET | `/api/markets/kalshi` | Igual para Kalshi. |
| GET | `/api/markets/pairs` | Snapshot dirigido por listas CSV `poly_ids`, `kalshi_ids`. |
| GET | `/api/markets/depth` | Tamaño ideal y edge por dirección. |
| GET | `/api/market-data/status` | Salud, targets, conexiones, secuencia y timestamps del stream. |
| POST | `/api/ai/pair-reviews/batch` | Revisa lote de candidatos y devuelve cache/resultados. |
| GET | `/api/ai/status` | Proveedores y configuración de revisión. |
| POST | `/api/cache/invalidate` | Vacía el caché general REST. |

`WS /ws/markets`: el cliente envía `{"type":"subscribe","polyIds":[],"kalshiIds":[]}`. El servidor responde primero `ready` y después `market_snapshot` con `sequence`, arrays por venue y estado del stream.

### Trading y bot

| Método | Ruta | Función |
|---|---|---|
| GET | `/api/balances` | Balances Poly USDC y Kalshi USD. |
| POST | `/api/trades/open` | Abre dos piernas tras claim y validaciones. |
| POST | `/api/trades/close` | Vende ambas piernas. |
| GET | `/api/trades/status` | Versión del executor. |
| GET | `/api/bot/status` | Settings saneados, runtime, logs, P&L diario y health gate. |
| PATCH | `/api/bot/settings` | Actualización parcial validada. |
| POST | `/api/bot/mode` | Body `{"mode":"off|test|on"}`. |
| POST | `/api/bot/scan` | Scan manual. |
| POST | `/api/bot/telegram/test` | Prueba de notificación. |
| POST | `/api/bot/execution-smoke/pass` | Registra aprobación del smoke live. |
| GET | `/api/diagnostics/kalshi?ticker=...` | Posición y órdenes, solo lectura. |

`OpenTradeRequest` requiere IDs, acciones YES/NO, contratos, máximos por pierna y coste total. Admite estrategia, primera venue, antigüedad máxima, slippage, buffer, shrink, fees y edge mínimo.

`CloseTradeRequest` requiere IDs, acciones, contratos, precios mínimos y proceeds mínimos; admite estrategia y primera venue.

### Estado y reconciliación

| Método | Ruta | Función |
|---|---|---|
| GET/POST/DELETE | `/api/whitelist...` | CRUD e importación de pares. |
| GET/POST/DELETE | `/api/positions...` | CRUD/import y cierre administrativo. |
| GET | `/api/pnl/ledger` | Filtra por `event_type`, `status`, `limit`. |
| GET | `/api/polymarket/redeemer/status` | Runtime y configuración del redeemer. |
| POST | `/api/polymarket/redeemer/scan?execute=false` | Scan manual, ejecutable o dry. |
| GET | `/api/settlements/status` | Runtime del reconciliador. |
| POST | `/api/settlements/scan` | Reconciliación manual. |

## 6. Configuración real

El `.env` operativo fue usado como referencia. Los valores son secretos y no se documentan. `load_dotenv()` se ejecuta antes de importar módulos en `main.py`; lanzar módulos por otra entrada puede cambiar esta expectativa.

### Variables que usa el backend actual

- Kalshi: `KALSHI_API_KEY` o `KALSHI_API_KEY_ID`; `KALSHI_SECRET`, `KALSHI_PRIVATE_KEY` o `KALSHI_PRIVATE_KEY_PATH`; `KALSHI_BASE_URL_OVERRIDE`; `KALSHI_WS_URL`.
- Polymarket trading: `POLYMARKET_PRIVATE_KEY`, `POLYMARKET_FUNDER_ADDRESS`, `POLYMARKET_SIGNATURE_TYPE`; credenciales CLOB con prefijo `POLYMARKET_CLOB_*` o aliases antiguos sin `CLOB`.
- Geoblock: `POLYMARKET_GEOBLOCK_URL`, `POLYMARKET_GEOBLOCK_CACHE_SECONDS`.
- Redeemer: `POLYMARKET_AUTO_REDEEM_*`, `POLYMARKET_RELAYER_*`, `POLYMARKET_BUILDER_*`, `POLYMARKET_RPC_URL`. La dirección acepta `POLYMARKET_RELAYER_API_KEY_ADDRESS`, `POLYMARKET_RELAYER_KEY_ADDRESS` o `RELAYER_API_KEY_ADDRESS`.
- Streams: `POLYMARKET_WS_URL`, `KALSHI_WS_URL`.
- Settlement/health defaults: `SETTLEMENT_RECONCILIATION_ENABLED`, `SETTLEMENT_RECONCILIATION_INTERVAL_SECONDS`, `REQUIRE_EXECUTION_SMOKE_TEST`, `BLOCK_LIVE_TRADING_ON_ONE_SIDED`.
- IA: `PAIR_REVIEW_*` y credenciales/modelos por proveedor.
- Persistencia: `ARBITROLY_DB_PATH` o `THANOS_DB_PATH`.
- nginx/provisioning: `ARBITROLY_BASIC_AUTH_USER`, `ARBITROLY_BASIC_AUTH_PASSWORD`, `ARBITROLY_PUBLIC_HOST`.

### Diferencias verificadas con el `.env` operativo

- El operativo usa correctamente `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH`, credenciales `POLYMARKET_CLOB_*` y `POLYMARKET_RELAYER_KEY_ADDRESS`; el código contempla esos aliases aunque `.env.example` no los refleja todos.
- `KALSHI_ENVIRONMENT` y `KALSHI_WS_URL_OVERRIDE` aparecen en el entorno actual pero el backend no los lee. Para cambiar el WebSocket debe usarse `KALSHI_WS_URL`; el REST usa `KALSHI_BASE_URL_OVERRIDE`.
- `TRADING_MODE`, `BOT_CHECK_INTERVAL_MINUTES`, `BOT_TAKE_PROFIT_PCT`, `BOT_STOP_LOSS_PCT`, `BOT_MIN_DAYS_TO_CLOSE` y `DISCORD_WEBHOOK_URL` son vestigios no consumidos por el backend actual.
- Los tokens Telegram del `.env` tampoco se importan automáticamente a los settings: el bot lee `telegram_*` desde SQLite, actualizados por API.
- `.env.example` no es fuente de verdad y debe alinearse antes de onboarding o rotación de secretos.

## 7. Seguridad y riesgos

### Controles existentes

- Firmas RSA-PSS para Kalshi y SDK/firmas CLOB para Polymarket.
- Clave PEM por archivo y permisos restringidos en provisioning.
- Basic Auth nginx opcional y helper TLS Certbot.
- Servicio systemd con usuario no root, `NoNewPrivileges`, `PrivateTmp` y `UMask=0077`.
- Price caps, FOK, fresh-data guard, geoblock, claims, warm-up, smoke gate y circuit breaker.
- El token Telegram se oculta en `GET /api/bot/status`.

### Riesgos que el lead debe priorizar

1. Hay un archivo de clave privada bajo `secrets/` en el paquete. Debe confirmarse que nunca entra en control de versiones, rotarse si fue compartido y moverse a Secret Manager o `/etc/arbitroly`.
2. FastAPI usa CORS `*` con credentials y no tiene autenticación propia. La seguridad depende de nginx; ejecutar Uvicorn públicamente expone endpoints de trading y administración.
3. Basic Auth solo existe si provisioning encuentra usuario/clave. No abrir firewall antes de verificar `/etc/nginx/snippets/arbitroly-auth.conf` y HTTPS.
4. Los endpoints de importación/edición aceptan `dict` sin schemas estrictos. Falta validación de dominio y autorización por rol.
5. SQLite y un solo proceso son un SPOF. Se necesitan backups consistentes del DB y pruebas de restore.
6. Se capturan excepciones amplias en múltiples fronteras; algunos errores se reducen a mensajes y podrían ocultar causas.
7. El health gate puede configurarse para permitir nuevas aperturas con exposición one-sided. En el `.env.example` figura `true`, pero el default de código es `false`; manda el setting persistido.

## 8. Operación y despliegue

Desarrollo documentado actualmente:

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn main:app --reload --port 8000
```

Producción Google Cloud:

- `deploy.ps1` empaqueta y sube el proyecto; opcionalmente `.env`, DB y PEM referenciada.
- `provision.sh` instala Python, npm y nginx, crea usuario `arbitroly`, venv y build React.
- Fuerza bot `off` por defecto mediante `set_bot_off.py`.
- systemd escucha en `127.0.0.1:8001`; nginx sirve frontend y proxifica `/api` y `/ws`.
- SQLite reside en `/opt/arbitroly/data`.
- `setup_https.sh` configura Certbot para el host indicado.
- El despliegue por defecto usa `europe-north2-a` y ejecuta el endpoint oficial
  de geoblock antes de instalar/arrancar el servicio; cualquier resultado que
  no sea `blocked: false` aborta el provisioning.

Checklist de cutover:

1. Parar el bot anterior y verificar que solo existe un worker.
2. Backup consistente de DB y `.env`; restaurar con permisos.
3. Confirmar Basic Auth/TLS antes de firewall público.
4. Verificar `/api/balances`, stream, targets, whitelist, posiciones y ledger.
5. Ejecutar tests no destructivos y smoke por venue.
6. Ejecutar un scan con modo off y revisar rechazos/health.
7. Marcar smoke solo tras validar credenciales y región.
8. Activar `on` y vigilar journal, órdenes y posibles one-sided.

## 9. Tests y verificación

Tests presentes:

- `test_trading_guards.py`: caps edge-aware, fees, clasificación de liquidez, health gate, geoblock, orden de piernas, timings, balances y rescope dirigido.
- `test_settlement_reconciler.py`: inferencia de settlement y cierre one-sided.
- `scripts/live_trade_smoke.py`: preflight y operaciones explícitas Poly/Kalshi, incluidas comprobaciones y flatten. Algunas acciones son reales y deben invocarse de forma consciente.

Resultado de la verificación de la ruta de baja latencia:

- `python3 -m compileall` completó correctamente.
- La suite backend completó con 35 tests aprobados.
- El build frontend debe ejecutarse en el entorno de despliegue o CI con Node/npm; el host de esta verificación no tenía `npm` disponible.

Dependencias declaradas insuficientes: el código importa directamente `requests`, `eth_utils` y los tests requieren `pytest`, pero no constan en `backend/requirements.txt`. `py-builder-relayer-client` puede traer alguna transitivamente, pero no conviene depender de ello. Deben fijarse versiones y separar requirements runtime/dev.

## 10. Deuda técnica y plan recomendado

Prioridad alta:

1. Rotar/sacar secretos del árbol, añadir secret scanning y verificar historial.
2. Alinear `.env.example` y `deploy/google-cloud/arbitroly.env.example` con aliases y variables realmente leídas.
3. Añadir auth a la aplicación o garantizar red privada; restringir CORS.
4. Fijar dependencias reproducibles e incorporar CI con lint, typecheck y pytest.
5. Probar recuperación one-sided, idempotencia y restart/crash con mocks de ambos venues.

Prioridad media:

1. Dividir `bot_engine.py`, `trading.py` y `ai_pair_review.py` en servicios de dominio más pequeños.
2. Introducir schemas Pydantic para whitelist, positions, IA y responses.
3. Crear migraciones versionadas SQLite y política automática de backup/restore.
4. Sustituir prints/JSON heterogéneo por logging estructurado con correlation/execution IDs y métricas.
5. Documentar formalmente semántica de modo `test` y retirar variables legacy.

Antes de cualquier optimización, preservar estas invariantes: ninguna apertura duplicada por par; ninguna segunda pierna fuera de límites; todo fill unilateral debe persistirse; ledger idempotente; bot off ante breaker; y nunca inferir settlement sin señal terminal suficiente.
## Latency-sensitive execution path

Live entries use one synchronized execution snapshot from `MarketStream`.
WebSocket books are accepted only when both venue ages and their timestamp skew
fit the configured budgets. Otherwise the worker refreshes the exact two
Polymarket token books and exact Kalshi order book concurrently over a persistent
HTTP client. The broad market-list APIs are never called from the open hot path.

Relevant bot settings:

- `market_data_max_age_ms`: maximum age of either execution book.
- `execution_max_book_skew_ms`: maximum timestamp skew between venue books.
- `execution_exact_book_fallback`: enable exact concurrent book refresh.
- `execution_latency_warn_ms`: emit a warning event above this open latency.
- `dynamic_minimum_sizing`: round up to Polymarket's $1 minimum when capital and
  balances permit.

Candidates are ordered by fee-adjusted net edge. A candidate is discarded when
a newer market sequence arrives before submission. Successful opens log their
snapshot ages, skew, refresh mode, validation time, and per-venue order latency;
recoverable misses retain the same timing data.

Run the read-only exact-request benchmark from the primary VM:

```bash
python3 scripts/benchmark_execution_reads.py POLY_MARKET_ID KALSHI_TICKER --runs 20
```

The primary should use a dedicated-vCPU VM. The shared-core `e2-micro` profile is
appropriate for standby or dashboard use, not the live execution worker.

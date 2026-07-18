# Contexto del proyecto para Claude

## Objetivo

Arbitroly compara mercados binarios de Polymarket y Kalshi y ejecuta arbitraje cubierto. El backend FastAPI es también el worker: mantiene order books, decide entradas/salidas, ejecuta órdenes, recupera fills unilaterales, redime Polymarket y reconcilia P&L en SQLite.

Lee primero `docs/BACKEND_TECHNICAL.md`. El README raíz es histórico y contiene afirmaciones obsoletas (`no database`, `no AI`, refresh manual).

## Reglas críticas para modificar código

- Tratar todo cambio en `trading.py`, `bot_engine.py`, `arb_math.py`, `depth.py`, settlement o store como código financiero de alto riesgo.
- No enviar órdenes ni ejecutar ramas `live` para probar cambios sin autorización explícita.
- No leer, imprimir, copiar ni editar valores de `.env` o `secrets/`. Usar solo nombres de variables.
- No asumir que `.env.example` refleja producción. Los settings efectivos del bot están en SQLite y se consultan con `/api/bot/status`.
- Conservar camelCase en payloads públicos existentes y snake_case en modelos/config internos salvo migración coordinada con frontend.
- Mantener idempotencia de `pnl_ledger.ref_id`, claims de pares y persistencia inmediata de posiciones one-sided.
- El diseño es single-process. No introducir múltiples workers Uvicorn sin coordinación de leader/locks distribuida.
- Añadir tests para toda modificación de ejecución, fees, mapping YES, recuperación o settlement.

## Comandos seguros

```bash
# API local (desde backend, tras instalar dependencias)
python -m uvicorn main:app --reload --port 8000

# Tests unitarios; no ejecutan el smoke live
python -m pytest -q

# Frontend
cd frontend && npm ci && npm run build
```

No ejecutar `scripts/live_trade_smoke.py` a ciegas: contiene modos capaces de crear/vender órdenes reales y aplanar posiciones.

## Mapa de archivos

### Raíz y datos

| Archivo | Contexto |
|---|---|
| `.env` | Configuración operativa y secretos. Funciona actualmente; nunca incluir valores en respuestas o commits. |
| `.env.example` | Plantilla desalineada: mezcla aliases válidos y variables legacy no consumidas. No usar como fuente de verdad. |
| `.gitignore` | Exclusiones locales; comprobar que cubra DB, `.env`, PEM, builds y caches antes de inicializar/publicar Git. |
| `README.md` | Introducción histórica. Parte del stack y comportamiento ya no coincide con el código. |
| `arb_trading_ui_+_bot_8c12b0ce.plan.md` | Plan de implementación original; útil para intención, no para comportamiento actual. |
| `Plan`, `RULES` | Archivos vacíos sin efecto. |
| `TODO` | Nota mínima heredada; comprobar vigencia antes de usarla como backlog. |
| `data/*.json` | Snapshots/exportaciones de whitelist para recuperación o comparación manual; no son el store activo. |
| `data/arbitroly.sqlite3` / `data/thanos.sqlite3` | DB runtime si existen; generados, sensibles y fuera del inventario fuente actual. |
| `secrets/kalshi_private_key.pem` | Clave sensible local. No leer ni versionar; preferir Secret Manager o `/etc/arbitroly`. |

### Backend

| Archivo | Responsabilidad y relaciones |
|---|---|
| `backend/main.py` | Composition root FastAPI. Carga `.env`, registra CORS, lifecycle, 35 endpoints y WS. Importa los singletons de stream, bot, redeemer, reconciler y store. Mantener fino; schemas nuevos deberían vivir en módulos de dominio. |
| `backend/store.py` | Única capa SQLite. Define schema, defaults del bot, CRUD, claims, ledger, logs, state y cache de revisiones IA. Cambios requieren migración compatible y pruebas de restart/idempotencia. |
| `backend/cache.py` | Caché TTL en memoria para endpoints de descubrimiento general Poly/Kalshi. No es el cache de libros del stream. |
| `backend/polymarket_data.py` | Adaptador REST Gamma/CLOB para descubrir/normalizar mercados, token IDs, fees y balance. Acepta credenciales `POLYMARKET_CLOB_*` y aliases legacy. |
| `backend/kalshi.py` | Adaptador Trade API v2: firma RSA-PSS, lectura de PEM, paginación/eventos, normalización y balance. `KALSHI_API_KEY_ID` es alias válido. |
| `backend/market_stream.py` | Estado vivo de markets/order books y subscriptions WebSocket. Bootstrap/fallback REST, resync Kalshi, targets de whitelist, secuencias y snapshots para UI/bot. |
| `backend/arb_math.py` | Funciones puras de mapping, fees, edge, sizing, posición y P&L. Fuente canónica para semántica A/B y `yesMapping`. |
| `backend/depth.py` | Simulación de fills VWAP y tamaño máximo bajo edge/slippage/capital. Consume libros cacheados o REST. Mantener fórmula consistente con `arb_math.py`. |
| `backend/trading.py` | Executor live. Modelos Pydantic de open/close/recovery, fresh-price guards, geoblock, estrategia secuencial/concurrent FOK, SDK Poly, REST Kalshi, fill verification y unwind. Frontera más sensible. |
| `backend/bot_engine.py` | Orquestador de scans. Settings, warm-up, health gate, opens/closes, límites, balance, cooldown, recovery one-sided/análoga, breaker, logs y Telegram. Consume todos los módulos de mercado/trading/store. |
| `backend/ai_pair_review.py` | Revisión semántica de pares. Heurística local extensa, descubrimiento de modelos, clientes de múltiples proveedores, prompts, parsing y cache en store. No permitir que un verdict IA salte guardas financieras. |
| `backend/polymarket_redeemer.py` | Worker gasless de redención: consulta posiciones, agrupa condition IDs, codifica calldata, usa relayer, reconcilia pendientes y escribe ledger. Corre aunque el bot esté off. |
| `backend/settlement_reconciler.py` | Worker de settlements Poly/Kalshi; infiere resultados terminales, registra eventos de venue y cierra posición con `position_realized`. Corre independientemente del modo. |
| `backend/corrected_settlement_backfill.py` | CLI offline de reparación histórica basada en actividad redeem verificada. Probar contra copia de DB antes de producción. |
| `backend/test_trading_guards.py` | Unit tests de guards y regresiones críticas del executor/bot. Usa monkeypatch/fakes; ampliar con cada cambio financiero. |
| `backend/test_settlement_reconciler.py` | Unit tests de inferencia y posiciones one-sided. |
| `backend/requirements.txt` | Runtime deps sin pins. Actualmente omite imports directos (`requests`, `eth-utils`) y dev dep `pytest`; corregir para builds reproducibles. |

### Script operacional

| Archivo | Contexto |
|---|---|
| `scripts/live_trade_smoke.py` | CLI de diagnóstico y smoke por venue. Incluye preflight, no-fill, live buy/sell, inspección, flatten y sell-all. Varias ramas son destructivas/económicas: revisar argumentos y pedir autorización. |

### Despliegue Google Cloud

| Archivo | Contexto |
|---|---|
| `deploy/google-cloud/README.md` | Runbook de VM e2-micro, túnel, Basic Auth, TLS y cutover live. Más fiable que README raíz para producción. |
| `deploy/google-cloud/deploy.ps1` | Empaquetador/deployer desde Windows usando gcloud u OpenSSH; puede incluir `.env`, DB y PEM referenciada. Para el backend antes de reemplazar archivos. |
| `deploy/google-cloud/provision.sh` | Provisiona Debian/Ubuntu: usuario, paquetes, venv, npm build, permisos, auth nginx, systemd y TLS opcional. Fuerza bot off por defecto. |
| `deploy/google-cloud/arbitroly-backend.service` | Uvicorn single worker en 127.0.0.1:8001 bajo usuario `arbitroly`, restart automático y hardening básico. |
| `deploy/google-cloud/nginx-arbitroly.conf` | Sirve SPA y proxifica `/api` y `/ws`; incluye snippet Basic Auth generado. |
| `deploy/google-cloud/arbitroly.env.example` | Plantilla específica de VM; también debe sincronizarse con variables realmente consumidas. |
| `deploy/google-cloud/set_bot_off.py` | Abre el store desplegado y persiste modo `off` durante provisioning. |
| `deploy/google-cloud/setup_https.sh` | Ajusta server_name y ejecuta Certbot para un hostname. Requiere DNS/firewall correctos. |
| `deploy/google-cloud/check_polymarket_region.py` | Preflight fail-closed contra el endpoint oficial de geoblock. Provisioning no continúa si la IP está bloqueada o no puede verificarse. |

### Frontend: relación con backend

| Archivo | Contexto backend relevante |
|---|---|
| `frontend/src/types.ts` | Contratos TypeScript para Market, whitelist, posición, IA, settings/status del bot. Actualizar junto a schemas/responses backend. |
| `frontend/src/hooks/useMarkets.ts` | Consume descubrimiento REST general. |
| `frontend/src/hooks/useLivePairMarkets.ts` | Suscribe `/ws/markets` y cae a `/api/markets/pairs`. |
| `frontend/src/hooks/usePairReviews.ts` | Cliente batch de revisión IA. |
| `frontend/src/hooks/useWhitelistedPairs.ts` | CRUD/import/delete de whitelist. |
| `frontend/src/hooks/usePositions.ts` | CRUD/import/cierre administrativo de posiciones. |
| `frontend/src/hooks/useBot.ts` | Status, mode, settings, scan y Telegram. |
| `frontend/src/hooks/useInterestedMarkets.ts` | Estado derivado de mercados seleccionados; no llama directamente al backend. |
| `frontend/src/components/WhitelistedPanel.tsx` | Consume depth y abre trades live desde confirmación UI. Cambios en OpenTradeRequest deben reflejarse aquí. |
| `frontend/src/components/PositionsPanel.tsx` | Consume balances y precios dirigidos de posiciones. |
| `frontend/src/components/BotPanel.tsx` | Edita settings y muestra health/runtime. No exponer token Telegram devuelto. |
| `frontend/src/components/MarketTable.tsx` | Presentación de markets normalizados. |
| `frontend/src/components/MarketModal.tsx` | Detalle de mercado. |
| `frontend/src/components/FilterBar.tsx` | Construye filtros REST. |
| `frontend/src/App.tsx` | Orquesta hooks, matching, whitelist, posiciones y paneles. |
| `frontend/src/utils/marketMatcher.ts` | Genera matches candidatos del lado cliente. |
| `frontend/src/utils/pairRanking.ts` | Ranking cliente; complementa, no reemplaza, revisión IA/backend. |
| `frontend/src/utils/settlement.ts` | Helpers semánticos de settlement de UI; mantener alineados con backend. |
| `frontend/src/main.tsx`, `index.css` | Bootstrap y estilos; sin lógica backend. |
| `frontend/index.html` | Shell Vite. |
| `frontend/package.json`, `package-lock.json` | Scripts/dependencias reproducibles frontend. |
| `frontend/vite.config.ts` | Build/dev proxy; relevante para `/api` y `/ws`. |
| `frontend/tsconfig.json`, `tailwind.config.js`, `postcss.config.js` | Tooling; sin contrato de dominio. |

## Variables y aliases a recordar

- Kalshi REST: `KALSHI_BASE_URL_OVERRIDE`; WS: `KALSHI_WS_URL`. `KALSHI_WS_URL_OVERRIDE` no se usa.
- El deploy GCP predetermina `europe-north2-a`; no retirar el preflight geográfico ni convertir sus errores en warnings.
- Kalshi key ID: `KALSHI_API_KEY` o `KALSHI_API_KEY_ID`.
- Relayer address: `POLYMARKET_RELAYER_API_KEY_ADDRESS`, `POLYMARKET_RELAYER_KEY_ADDRESS` o `RELAYER_API_KEY_ADDRESS`.
- `TRADING_MODE` y variables `BOT_*` antiguas del `.env` no controlan el bot actual.
- Telegram efectivo está persistido en `app_settings.bot_settings`, no se inicializa desde `TELEGRAM_*` del entorno.

## Invariantes de dominio

1. Una pareja no puede tener dos posiciones live/claims simultáneos.
2. Una orden nunca debe superar price caps ni usar datos stale.
3. A y B dependen de `yesMapping`; no codificar lados manualmente fuera de `arb_math.direction_actions`.
4. Un fill unilateral debe intentar unwind y, si falla, persistirse antes de continuar.
5. Errores pre-fill de liquidez son recuperables; errores post-fill son críticos.
6. Settlement y redeem deben ser idempotentes y trazables por referencia externa.
7. `mode=on` requiere health gate; el primer scan tras cambio es warm-up.
8. El redeemer y reconciliador no dependen de que el bot esté `on`.

## Estrategia recomendada para optimizar

Antes de refactorizar, crear characterization tests. Extraer gradualmente de los tres archivos grandes:

- `bot_engine.py`: policy/eligibility, recovery, closing, health y notifications.
- `trading.py`: venue adapters, orchestration y error taxonomy.
- `ai_pair_review.py`: feature extraction, provider clients y response parsing.

Evitar reescrituras simultáneas. Comparar snapshots de decisiones y payloads antes/después, y mantener una ruta de rollback de DB/config.

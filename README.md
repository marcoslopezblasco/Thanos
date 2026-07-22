# Arbitroly - Arb Market Explorer

A lightweight tool to browse and compare prediction markets from Polymarket and Kalshi side by side.

## What it does

- Fetches all active markets from both Polymarket and Kalshi public APIs
- Displays them in a two-column layout for easy comparison
- Client-side search filter across market titles
- Sortable columns (title, bid, ask, volume, end date)
- Manual refresh — no background polling

## Quick start

```bash
# Terminal 1 - Backend
cd backend
pip install -r requirements.txt
uvicorn main:app --reload --port 8000

# Terminal 2 - Frontend
cd frontend
npm install
npm run dev
```

Open http://localhost:5173 and click "Refresh" to load markets.

## Precision-First Proposed Markets

The backend runs an additional pairing pipeline without replacing the broad
client-side suggestions. It retrieves candidate pairs from the persisted market
catalog, sends the complete titles and resolution rules through isolated
proposer and adversarial-verifier passes, and persists the result. The
`PROPOSED MARKETS` card only receives pairs when both reviews agree on the
mapping, confidence clears the configured threshold, and neither review emits a
risk flag.

Venue close dates and settlement-confirmation timestamps are deliberately not
used for retrieval, rejection, or cache invalidation. Only a time window stated
in the resolution rules can make otherwise similar propositions incompatible.
Candidate similarity scores are diagnostic retrieval metadata only. Acceptance
and ordering are controlled by the completed AI resolution-rule consensus.

```bash
GET  /api/proposed-markets
GET  /api/proposed-markets/status
POST /api/proposed-markets/scan?max_pairs=60
```

Configure a pair-review provider as documented by the deployment environment.
Without one, candidates are processed conservatively but none are surfaced.
The default acceptance threshold is `PROPOSED_MARKETS_MIN_CONFIDENCE=0.97`.

## Polymarket Auto-Redemption

The backend starts a Polymarket redeemer loop automatically. It polls
`data-api.polymarket.com/positions` for `redeemable=true` positions on the
configured Polymarket proxy/funder wallet, groups them by condition ID, and
submits `redeemPositions(pUSD, bytes32(0), conditionId, [1, 2])` through
Polymarket's relayer.

Required env vars:

```bash
POLYMARKET_PRIVATE_KEY=
POLYMARKET_FUNDER_ADDRESS=
POLYMARKET_RELAYER_API_KEY=
POLYMARKET_RELAYER_API_KEY_ADDRESS=
```

Builder auth is also supported if you use builder keys instead of relayer keys:

```bash
POLYMARKET_BUILDER_API_KEY=
POLYMARKET_BUILDER_SECRET=
POLYMARKET_BUILDER_PASSPHRASE=
```

Optional controls:

```bash
POLYMARKET_AUTO_REDEEM_ENABLED=true
POLYMARKET_AUTO_REDEEM_INTERVAL_SECONDS=300
POLYMARKET_RELAYER_TX_TYPE=SAFE # or PROXY
```

Check status with `GET /api/polymarket/redeemer/status`. Run a manual dry scan
with `POST /api/polymarket/redeemer/scan?execute=false`.

## Settlement Reconciliation and P&L

The backend also runs a settlement reconciler. It records confirmed Polymarket
redemptions, Kalshi settlement outcomes, and one final `position_realized`
ledger row per completed live position.

Useful endpoints:

```bash
GET  /api/settlements/status
POST /api/settlements/scan
GET  /api/pnl/ledger
```

Live trading is guarded by an execution-health gate. New live opens are blocked
while one-sided live positions exist, or after critical execution failures until
a live smoke test is marked passed:

```bash
POST /api/bot/execution-smoke/pass
```

## Google Cloud e2-micro deployment

Deployment files for a lightweight Always Free-style Compute Engine VM live in
`deploy/google-cloud/`. Start with `deploy/google-cloud/README.md`.

## Stack

- **Backend:** Python, FastAPI, httpx
- **Frontend:** React, Vite, Tailwind CSS, TypeScript
- **External APIs:** Polymarket Gamma API, Kalshi Trade API v2
- **No database, no Docker, no AI**

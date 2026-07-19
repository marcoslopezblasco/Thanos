import { useMemo, useState } from "react";
import type { ArbitragePosition, Market, WhitelistedPair } from "../types";
import { getSettlingState, hasMarketClosed, terminalOutcome, type SettlingState } from "../utils/settlement";

interface DepthResult {
  ideal_bet: number;
  best_direction: "A" | "B";
  yes_mapping?: "kalshi_yes" | "kalshi_no";
  edge_threshold_used: number;
  poly_yes_levels: number;
  poly_no_levels: number;
  kalshi_yes_levels: number;
  kalshi_no_levels: number;
  fee_adjusted?: boolean;
  A?: DepthSide;
  B?: DepthSide;
}

interface DepthSide {
  ideal_bet: number;
  initial_edge?: number;
  effective_edge?: number;
  initial_net_edge?: number;
  effective_net_edge?: number;
  slippage?: number;
  max_shares?: number;
  reason?: string;
}

type SortField = "polymarket" | "kalshi" | "edge" | "apy" | "closes" | "addedAt";
type SortDir = "asc" | "desc";

interface FeeConfig {
  /** Polymarket taker fee: charged as a % of the dollar value of each trade.
   *  e.g. 0.02 → you pay 2¢ extra per $1 of contracts bought. */
  polyFee: number;
  /** Kalshi taker fee: charged as fee_rate × P × (1-P) per contract.
   *  e.g. 0.07 → max 1.75¢/contract at 50¢; 1.3¢ at 25¢; 0.63¢ at 10¢.
   *  Maker (limit order) rate is 0.0175. S&P/Nasdaq markets use 0.035. */
  kalshiFee: number;
}

const DEFAULT_FEES: FeeConfig = { polyFee: 0.02, kalshiFee: 0.07 };
const FEE_STORAGE_KEY = "arbitroly:fees";
const LEGACY_FEE_STORAGE_KEY = "thanos:fees";
const POLY_MIN_MARKET_BUY_DOLLARS = 1;
const EXPECTED_EXECUTION_VERSION = "open-close-polymarket-sdk-v2-buy-sell";

function loadFees(): FeeConfig {
  try {
    const raw = localStorage.getItem(FEE_STORAGE_KEY) ?? localStorage.getItem(LEGACY_FEE_STORAGE_KEY);
    if (raw) return { ...DEFAULT_FEES, ...JSON.parse(raw) };
  } catch { /* ignore */ }
  return DEFAULT_FEES;
}

interface TradeCalc {
  direction: "A" | "B";
  polyAction: "YES" | "NO";
  kalshiAction: "YES" | "NO";
  polyAsk: number;
  kalshiAsk: number;
  grossEdge: number;
  netEdge: number;
  polyFeePerContract?: number;
  polyFeeSource?: string;
  contracts: number;        // units purchased
  polySpend: number;        // includes Poly taker fee
  kalshiSpend: number;      // includes Kalshi at-risk fee
  totalCost: number;        // betSize (polySpend + kalshiSpend)
  polyFeesPaid: number;     // dollars paid to Polymarket as fees
  kalshiFeesPaid: number;   // dollars paid to Kalshi as fees
  totalFees: number;
  grossProfit: number;      // profit in a fee-free world (raw market edge)
  grossProfitPct: number;
  netProfit: number;        // profit after all entry-side fees (deterministic)
  netProfitPct: number;
}

interface EdgeCandidate {
  direction: "A" | "B";
  polyAction: "YES" | "NO";
  kalshiAction: "YES" | "NO";
  polyAsk: number;
  kalshiAsk: number;
  grossEdge: number;
  netEdge: number;
  polyFeePerContract?: number;
  polyFeeSource?: string;
}

interface TradeModal {
  pair: WhitelistedPair;
  poly: Market;
  kalshi: Market;
  calc: TradeCalc;
  mode: "open" | "close";
}

interface WhitelistedPanelProps {
  pairs: WhitelistedPair[];
  allMarkets: Market[];
  liveMarkets?: Market[];
  selectedPoly: Market | null;
  selectedKalshi: Market | null;
  onRemovePair: (pairId: string) => void;
  onRemovePairs?: (pairIds: string[]) => Promise<void> | void;
  onRefreshPairs: () => void;
  onRefreshWhitelist?: () => Promise<void> | void;
  pairsRefreshing?: boolean;
  pairsStreamConnected?: boolean;
  pairsSnapshotReady?: boolean;
  pairsStreamStatus?: Record<string, unknown> | null;
  onRecordPosition?: (pos: Omit<ArbitragePosition, "id" | "addedAt" | "status">) => void;
}

export function WhitelistedPanel({
  pairs,
  allMarkets,
  liveMarkets = [],
  selectedPoly,
  selectedKalshi,
  onRemovePair,
  onRemovePairs,
  onRefreshPairs,
  onRefreshWhitelist,
  pairsRefreshing = false,
  pairsStreamConnected = false,
  pairsSnapshotReady = false,
  pairsStreamStatus = null,
  onRecordPosition,
}: WhitelistedPanelProps) {
  const [sortField, setSortField] = useState<SortField>("addedAt");
  const [sortDir, setSortDir] = useState<SortDir>("desc");
  const [betSizes, setBetSizes] = useState<Record<string, string>>({});
  const [tradeModal, setTradeModal] = useState<TradeModal | null>(null);
  const [depthResults, setDepthResults] = useState<Record<string, DepthResult>>({});
  const [depthScanning, setDepthScanning] = useState<Record<string, boolean>>({});
  const [removingOldPairs, setRemovingOldPairs] = useState(false);
  const [fees] = useState<FeeConfig>(loadFees);
  const polyStreamConnected = pairsStreamStatus?.polymarketConnected === true;
  const kalshiStreamConnected = pairsStreamStatus?.kalshiConnected === true;
  const venuesLive = polyStreamConnected && kalshiStreamConnected;

  // liveMarkets take priority over allMarkets for price display
  const liveById = useMemo(() => {
    const map = new Map<string, Market>();
    for (const m of liveMarkets) map.set(`${m.source}:${m.id}`, m);
    return map;
  }, [liveMarkets]);

  const marketById = (id: string, source: "polymarket" | "kalshi"): Market | undefined =>
    liveById.get(`${source}:${id}`) ?? allMarkets.find((m) => m.id === id && m.source === source);

  function handleSort(field: SortField) {
    if (sortField === field) {
      setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    } else {
      setSortField(field);
      setSortDir(field === "edge" || field === "apy" ? "desc" : "asc");
    }
  }

  function SortIcon({ field }: { field: SortField }) {
    if (sortField !== field) return <span className="text-gray-600 ml-0.5">↕</span>;
    return <span className="ml-0.5">{sortDir === "asc" ? "↑" : "↓"}</span>;
  }

  function closeSortDate(poly?: Market, kalshi?: Market) {
    const dates = [poly?.end_date, kalshi?.end_date].filter(Boolean) as string[];
    return dates.sort()[0] ?? "";
  }

  const sortedPairs = useMemo(() => {
    return [...pairs].sort((a, b) => {
      const polyA = marketById(a.polyId, "polymarket");
      const polyB = marketById(b.polyId, "polymarket");
      const kalshiA = marketById(a.kalshiId, "kalshi");
      const kalshiB = marketById(b.kalshiId, "kalshi");

      let cmp = 0;
      if (sortField === "polymarket") {
        cmp = a.polyTitle.localeCompare(b.polyTitle);
      } else if (sortField === "kalshi") {
        cmp = a.kalshiTitle.localeCompare(b.kalshiTitle);
      } else if (sortField === "edge") {
        const edgeA = polyA && kalshiA ? computeEdge(polyA, kalshiA, fees, a.yesMapping) : null;
        const edgeB = polyB && kalshiB ? computeEdge(polyB, kalshiB, fees, b.yesMapping) : null;
        cmp = (edgeA ?? -Infinity) - (edgeB ?? -Infinity);
      } else if (sortField === "apy") {
        const candidateA = venuesLive && polyA && kalshiA ? bestEdgeCandidate(polyA, kalshiA, fees, a.yesMapping) : null;
        const candidateB = venuesLive && polyB && kalshiB ? bestEdgeCandidate(polyB, kalshiB, fees, b.yesMapping) : null;
        const apyA = candidateA ? projectedApy(candidateA, polyA?.end_date, kalshiA?.end_date) : null;
        const apyB = candidateB ? projectedApy(candidateB, polyB?.end_date, kalshiB?.end_date) : null;
        cmp = (apyA?.annualYield ?? -Infinity) - (apyB?.annualYield ?? -Infinity);
      } else if (sortField === "closes") {
        const dateA = closeSortDate(polyA, kalshiA);
        const dateB = closeSortDate(polyB, kalshiB);
        cmp = dateA.localeCompare(dateB);
      } else {
        cmp = a.addedAt.localeCompare(b.addedAt);
      }
      return sortDir === "asc" ? cmp : -cmp;
    });
  }, [pairs, sortField, sortDir, allMarkets, liveById, fees, venuesLive]);

  const cleanupPairIds = useMemo(() => {
    if (!pairsSnapshotReady) return [];
    return pairs
      .filter((pair) => {
        // Cleanup must use the targeted snapshot. The broad market lists only
        // contain active markets, so absence there cannot distinguish a stale
        // market from data that has not loaded yet.
        const poly = liveById.get(`polymarket:${pair.polyId}`);
        const kalshi = liveById.get(`kalshi:${pair.kalshiId}`);
        return isCleanupEligiblePair(pair, poly, kalshi);
      })
      .map((pair) => pair.id);
  }, [pairs, liveById, pairsSnapshotReady]);

  async function handleRemoveOldPairs() {
    if (!cleanupPairIds.length || !onRemovePairs) return;
    setRemovingOldPairs(true);
    try {
      await onRemovePairs(cleanupPairIds);
    } finally {
      setRemovingOldPairs(false);
    }
  }

  async function handleRefreshPairs() {
    await Promise.resolve(onRefreshWhitelist?.());
    await Promise.resolve(onRefreshPairs());
  }

  async function handleScanDepth(pair: WhitelistedPair) {
    setDepthScanning((prev) => ({ ...prev, [pair.id]: true }));
    try {
      // Require a small positive net edge after venue-specific fees.
      const minNetEdge = 0.005;
      const res = await fetch(
        `/api/markets/depth?poly_id=${encodeURIComponent(pair.polyId)}&kalshi_id=${encodeURIComponent(pair.kalshiId)}&edge_threshold=${minNetEdge.toFixed(4)}&poly_fee=${fees.polyFee.toFixed(4)}&kalshi_fee=${fees.kalshiFee.toFixed(4)}&yes_mapping=${normalizedYesMapping(pair.yesMapping)}`,
      );
      if (res.ok) {
        const data: DepthResult = await res.json();
        setDepthResults((prev) => ({ ...prev, [pair.id]: data }));
        // Pre-fill bet size with ideal bet if not already set
        if (data.ideal_bet > 0 && !betSizes[pair.id]) {
          setBetSizes((prev) => ({ ...prev, [pair.id]: String(Math.floor(data.ideal_bet)) }));
        }
      }
    } finally {
      setDepthScanning((prev) => ({ ...prev, [pair.id]: false }));
    }
  }

  function handleOpenTrade(pair: WhitelistedPair, poly: Market, kalshi: Market) {
    const betRaw = parseFloat(betSizes[pair.id] ?? "");
    if (!betRaw || betRaw <= 0) return;
    const calc = calcTrade(poly, kalshi, betRaw, fees, pair.yesMapping);
    if (!calc) return;
    setTradeModal({ pair, poly, kalshi, calc, mode: "open" });
  }

  return (
    <div className="bg-gray-900 border border-gray-800 rounded-lg overflow-hidden">
      {/* Header */}
      <div className="px-4 py-2.5 border-b border-gray-800 bg-gray-900/50 flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <h2 className="font-semibold text-white">Whitelisted Pairs</h2>
          <span className="text-xs text-gray-500">{pairs.length} pair{pairs.length !== 1 ? "s" : ""}</span>
          {(selectedPoly || selectedKalshi) && (
            <div className="flex items-center gap-1.5 text-xs text-gray-400">
              <span className="text-gray-600">|</span>
              {selectedPoly ? (
                <span className="text-blue-400 truncate max-w-[180px]" title={selectedPoly.title}>
                  ✓ {selectedPoly.title.slice(0, 30)}{selectedPoly.title.length > 30 ? "…" : ""}
                </span>
              ) : (
                <span className="text-gray-600 italic">select Polymarket…</span>
              )}
              <span className="text-gray-600">+</span>
              {selectedKalshi ? (
                <span className="text-green-400 truncate max-w-[180px]" title={selectedKalshi.title}>
                  ✓ {selectedKalshi.title.slice(0, 30)}{selectedKalshi.title.length > 30 ? "…" : ""}
                </span>
              ) : (
                <span className="text-gray-600 italic">select Kalshi…</span>
              )}
            </div>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {pairs.length > 0 && (
            <span
              className={`rounded border px-2 py-1 text-[10px] font-bold ${
                pairsStreamConnected && venuesLive
                  ? "border-green-800 bg-green-950/30 text-green-300"
                  : pairsStreamConnected
                    ? "border-red-800 bg-red-950/40 text-red-300"
                  : "border-gray-700 bg-gray-800/50 text-gray-500"
              }`}
              title={
                !pairsStreamConnected
                  ? "Browser websocket disconnected"
                  : venuesLive
                    ? "Browser, Polymarket, and Kalshi websocket feeds are connected"
                    : `Venue feed disconnected: ${!polyStreamConnected ? "Polymarket" : "Kalshi"}; spreads are suppressed`
              }
            >
              {pairsStreamConnected && !venuesLive ? "WS PARTIAL" : "WS"}
            </span>
          )}
          <button
            onClick={handleRefreshPairs}
            disabled={pairsRefreshing || pairs.length === 0}
            title="Refresh whitelisted pairs and live prices"
            className={`px-3 py-1.5 rounded text-sm font-semibold transition-colors flex items-center gap-1.5 ${
              pairsRefreshing || pairs.length === 0
                ? "bg-gray-700 text-gray-500 cursor-not-allowed"
                : "bg-gray-700 hover:bg-gray-600 text-gray-300"
            }`}
          >
            <span className={`inline-block text-base leading-none ${pairsRefreshing ? "animate-spin" : ""}`}>
              ↻
            </span>
            {pairsRefreshing ? "Refreshing…" : "Refresh"}
          </button>
          <button
            onClick={handleRemoveOldPairs}
            disabled={!onRemovePairs || removingOldPairs || cleanupPairIds.length === 0}
            title={
              cleanupPairIds.length > 0
                ? `Remove ${cleanupPairIds.length} closed or stale whitelisted pair${cleanupPairIds.length !== 1 ? "s" : ""}`
                : pairsSnapshotReady
                  ? "No closed or stale whitelisted pairs detected"
                  : "Waiting for a complete whitelisted-market snapshot"
            }
            className={`px-3 py-1.5 rounded text-sm font-semibold transition-colors whitespace-nowrap ${
              onRemovePairs && cleanupPairIds.length > 0 && !removingOldPairs
                ? "bg-red-950/70 text-red-200 border border-red-800 hover:bg-red-900"
                : "bg-gray-800 text-gray-600 cursor-not-allowed border border-gray-800"
            }`}
          >
            {removingOldPairs ? "REMOVING..." : "REMOVE CLOSED PAIRS"}
          </button>
        </div>
      </div>

      {pairs.length === 0 ? (
        <div className="h-[180px] flex items-center justify-center text-gray-600 text-sm">
          No whitelisted pairs yet — tick one Polymarket and one Kalshi market, then click WHITELIST
        </div>
      ) : (
        <div className="overflow-y-auto overflow-x-auto" style={{ maxHeight: "360px" }}>
          <table className="w-full text-xs" style={{ minWidth: "900px" }}>
            <thead className="sticky top-0 bg-gray-900 z-10">
              <tr className="border-b border-gray-700 text-left text-[11px] uppercase tracking-wide">
                {(["polymarket", "kalshi", "edge", "apy", "closes"] as SortField[]).map((field) => (
                  <th
                    key={field}
                    onClick={() => handleSort(field)}
                    className={`px-2 py-1.5 cursor-pointer select-none hover:text-white transition-colors ${
                      sortField === field ? "text-gray-200" : "text-gray-500"
                    } ${field === "edge" || field === "apy" ? "w-[8%] text-center" : field === "closes" ? "w-[12%] text-right" : "w-[20%]"}`}
                    title={field === "apy" ? "Net return on deployed capital, prorated to one year using the later closing leg" : undefined}
                  >
                    {field.charAt(0).toUpperCase() + field.slice(1)}
                    <SortIcon field={field} />
                  </th>
                ))}
                <th className="px-2 py-1.5 text-gray-500 w-[13%] text-center whitespace-nowrap" title="Scan order book depth to find ideal position size">Ideal / Bet</th>
                <th className="px-1.5 py-1.5 w-[6%]" />
                <th className="px-1.5 py-1.5 w-[4%]" />
              </tr>
            </thead>
            <tbody>
              {sortedPairs.map((pair) => {
                const poly = marketById(pair.polyId, "polymarket");
                const kalshi = marketById(pair.kalshiId, "kalshi");
                const yesMapping = normalizedYesMapping(pair.yesMapping);
                const edgeCandidate = poly && kalshi && venuesLive ? bestEdgeCandidate(poly, kalshi, fees, yesMapping) : null;
                const edgeGross = edgeCandidate?.grossEdge ?? null;
                const edgeNet = edgeCandidate?.netEdge ?? null;
                const apy = edgeCandidate ? projectedApy(edgeCandidate, poly?.end_date, kalshi?.end_date) : null;
                const edgeUnavailableReason = !poly
                  ? "Polymarket live data unavailable for this whitelisted ID"
                  : !kalshi
                    ? "Kalshi live data unavailable for this whitelisted ticker"
                    : !venuesLive
                      ? `Live venue feed unavailable (${!polyStreamConnected ? "Polymarket" : "Kalshi"})`
                      : "Neither direction has complete buyable ask prices";
                const settling = getSettlingState(poly, kalshi, poly?.end_date ?? "", kalshi?.end_date ?? "");
                const oldPair = isOldPair(poly, kalshi);
                const polyEndDate = poly?.end_date ?? "";
                const kalshiEndDate = kalshi?.end_date ?? "";
                const betRaw = parseFloat(betSizes[pair.id] ?? "");
                const betValid = betRaw > 0;
                const calc = betValid && poly && kalshi && venuesLive ? calcTrade(poly, kalshi, betRaw, fees, yesMapping) : null;
                const hasEdge = edgeNet !== null && edgeNet > 0;
                const canOpen = betValid && calc !== null && hasEdge && !oldPair;
                const depthResult = depthResults[pair.id];

                return (
                  <tr key={pair.id} className="border-b border-gray-800 hover:bg-gray-800/40 transition-colors" style={{ height: "52px" }}>
                    {/* Polymarket */}
                    <td className="px-2 py-1 align-top">
                      <div className="truncate text-xs font-medium leading-tight text-blue-300" title={pair.polyTitle}>
                        {pair.polyTitle}
                      </div>
                      {poly && (
                        <div className="mt-0.5 font-mono text-[10px] leading-tight text-gray-500">
                          Y: {fmtQuote(poly.yes_bid, poly.yes_ask)}
                          &nbsp;·&nbsp;
                          N: {fmtQuote(poly.no_bid, poly.no_ask)}
                        </div>
                      )}
                      {calc && (
                        <div className="mt-0.5 text-[10px] leading-tight text-gray-600">
                          → Buy {calc.polyAction} · ${calc.polySpend.toFixed(2)}
                        </div>
                      )}
                    </td>

                    {/* Kalshi */}
                    <td className="px-2 py-1 align-top">
                      <div className="truncate text-xs font-medium leading-tight text-green-300" title={pair.kalshiTitle}>
                        {pair.kalshiTitle}
                      </div>
                      {kalshi && (
                        <div className="mt-0.5 font-mono text-[10px] leading-tight text-gray-500">
                          Y: {fmtQuote(kalshi.yes_bid, kalshi.yes_ask)}
                          &nbsp;·&nbsp;
                          N: {fmtQuote(kalshi.no_bid, kalshi.no_ask)}
                        </div>
                      )}
                      {calc && (
                        <div className="mt-0.5 text-[10px] leading-tight text-gray-600">
                          → {calc.kalshiAction === "YES" ? "Buy YES" : "Buy NO"} · ${calc.kalshiSpend.toFixed(2)}
                        </div>
                      )}
                    </td>

                    {/* Edge */}
                    <td className="px-2 py-1 text-center align-top">
                      {edgeNet !== null ? (
                        <span
                          className={`rounded px-1.5 py-[1px] font-mono text-[11px] font-bold ${
                            edgeNet > 0.02
                              ? "bg-green-900/50 text-green-300"
                              : edgeNet < -0.02
                                ? "bg-red-900/50 text-red-300"
                                : "bg-gray-700 text-gray-400"
                          }`}
                          title={poly && kalshi ? edgeTooltip(poly, kalshi, fees, yesMapping) : edgeUnavailableReason}
                        >
                          {edgeNet > 0 ? "+" : ""}{(edgeNet * 100).toFixed(1)}%
                        </span>
                      ) : (
                        <span className="text-gray-600 text-xs cursor-help" title={edgeUnavailableReason}>—</span>
                      )}
                      {edgeGross !== null && edgeNet !== null && (
                        <div className="mt-0.5 font-mono text-[10px] leading-tight text-gray-600">
                          gross {edgeGross > 0 ? "+" : ""}{(edgeGross * 100).toFixed(1)}%
                        </div>
                      )}
                      {edgeCandidate && (
                        <div className="mt-0.5 font-mono text-[9px] leading-tight text-gray-600">
                          {edgeCandidate.polyAction} Poly / {edgeCandidate.kalshiAction} Kalshi
                        </div>
                      )}
                      {calc && (
                        <div className={`mt-0.5 font-mono text-[10px] leading-tight ${calc.netProfit > 0 ? "text-green-500" : "text-red-400"}`}>
                          {calc.netProfit >= 0 ? "+" : ""}${calc.netProfit.toFixed(2)}
                        </div>
                      )}
                    </td>

                    {/* Annualized yield, held until the later-closing leg */}
                    <td className="px-2 py-1 text-center align-top">
                      {apy ? (
                        <span
                          className={`rounded px-1.5 py-[1px] font-mono text-[11px] font-bold ${
                            apy.annualYield > 0.2
                              ? "bg-green-900/50 text-green-300"
                              : apy.annualYield < 0
                                ? "bg-red-900/50 text-red-300"
                                : "bg-gray-700 text-gray-400"
                          }`}
                          title={`Net ROI: ${formatSignedPercent(apy.netRoi)}\nHolding period: ${apy.days.toFixed(1)} days\nLater close: ${formatDate(apy.laterClose)}\nAPY projection: net ROI × 365 / holding days (simple prorating, no reinvestment assumed)`}
                        >
                          {formatProjectedYield(apy.annualYield)}
                        </span>
                      ) : (
                        <span className="text-gray-600 text-xs cursor-help" title="APY requires a live edge and a future closing date for both legs">—</span>
                      )}
                    </td>

                    {/* Closes */}
                    <td className="px-2 py-1 text-right text-[11px] text-gray-400 whitespace-nowrap align-top">
                      <div className="flex flex-col gap-0.5 leading-tight">
                        <div title={`Polymarket closes ${formatDate(polyEndDate)}`}>
                          <span className="text-blue-500/80 mr-1">Poly</span>
                          <span>{formatDate(polyEndDate)}</span>
                        </div>
                        <div title={`Kalshi closes ${formatDate(kalshiEndDate)}`}>
                          <span className="text-green-500/80 mr-1">Kalshi</span>
                          <span>{formatDate(kalshiEndDate)}</span>
                        </div>
                        {settling.settling && settling.fullResolutionDate && (
                          <div className="text-amber-200" title={settlingTitle(settling)}>
                            Settling until {formatDate(settling.fullResolutionDate)}
                          </div>
                        )}
                      </div>
                    </td>

                    {/* Ideal / Bet Size */}
                    <td className="px-2 py-1 align-top">
                      <div className="flex items-center gap-1.5 whitespace-nowrap">
                        <div className="flex items-center gap-1 min-w-0 flex-1">
                          <span className="text-gray-500 text-xs shrink-0">$</span>
                          <input
                            type="number"
                            min="0"
                            step="10"
                            placeholder="0"
                            value={betSizes[pair.id] ?? ""}
                            onChange={(e) =>
                              setBetSizes((prev) => ({ ...prev, [pair.id]: e.target.value }))
                            }
                            className="w-full min-w-[82px] rounded border border-gray-700 bg-gray-800 px-2 py-0.5 text-right text-xs text-gray-100 placeholder-gray-600 focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
                          />
                        </div>
                        <button
                          onClick={() => handleScanDepth(pair)}
                          disabled={depthScanning[pair.id]}
                          title="Scan order book depth to find ideal bet size"
                          className={`flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold transition-colors ${
                            depthScanning[pair.id]
                              ? "bg-gray-700 text-gray-500 cursor-not-allowed"
                              : "bg-gray-700 hover:bg-gray-600 text-gray-400 hover:text-gray-200"
                          }`}
                        >
                          <span className={depthScanning[pair.id] ? "animate-spin inline-block" : ""}>⚡</span>
                          Scan
                        </button>
                        {depthResult && (
                          <DepthBadge result={depthResult} />
                        )}
                      </div>
                    </td>

                    {/* OPEN */}
                    <td className="px-1.5 py-1 text-center align-top">
                      <button
                        onClick={() => poly && kalshi && handleOpenTrade(pair, poly, kalshi)}
                        disabled={!canOpen}
                        title={
                          settling.settling
                            ? settlingTitle(settling)
                            : oldPair
                              ? "Pair appears fully settled or stale expired"
                            : !poly || !kalshi
                              ? edgeUnavailableReason
                              : !betValid
                                ? "Enter a bet size first"
                                : !hasEdge
                                  ? "No positive edge"
                                  : "Preview trade"
                        }
                        className={`rounded px-2 py-0.5 text-[10px] font-bold tracking-wide transition-colors whitespace-nowrap ${
                          canOpen
                            ? "bg-green-700 hover:bg-green-600 text-white"
                            : settling.settling
                              ? "border border-amber-800 bg-amber-950/40 text-amber-200 cursor-not-allowed"
                              : oldPair
                                ? "border border-gray-700 bg-gray-800 text-gray-500 cursor-not-allowed"
                            : "bg-gray-800 text-gray-600 cursor-not-allowed"
                        }`}
                      >
                        {settling.settling ? "SETTLING" : oldPair ? "OLD" : "OPEN"}
                      </button>
                    </td>

                    {/* Remove */}
                    <td className="px-1 py-1 text-center align-top">
                      <button
                        onClick={() => onRemovePair(pair.id)}
                        aria-label="Remove pair"
                        className="inline-flex h-6 w-6 items-center justify-center rounded text-base leading-none text-gray-500 transition-colors hover:bg-red-950/50 hover:text-red-300 focus:outline-none focus:ring-1 focus:ring-red-500"
                        title="Remove pair"
                      >
                        ×
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* Trade preview modal */}
      {tradeModal && (
        <TradePreviewModal
          modal={tradeModal}
          fees={fees}
          onClose={() => setTradeModal(null)}
          onRecordPosition={onRecordPosition}
        />
      )}
    </div>
  );
}

// ─── Depth Badge ─────────────────────────────────────────────────────────────

function DepthBadge({ result }: { result: DepthResult }) {
  const best = result.best_direction === "A" ? result.A : result.B;
  const ideal = result.ideal_bet;

  if (ideal <= 0) {
    const label = depthFailureLabel(result);
    const tooltip = depthFailureTooltip(result);
    return (
      <span className="text-[10px] text-red-400 font-mono" title={tooltip}>
        {label}
      </span>
    );
  }

  const slippage = best?.slippage ?? 0;
  const edge = result.fee_adjusted ? best?.effective_net_edge : best?.effective_edge;
  const inverse = result.yes_mapping === "kalshi_no";
  const levels = result.best_direction === "A"
    ? Math.min(result.poly_yes_levels, inverse ? result.kalshi_yes_levels : result.kalshi_no_levels)
    : Math.min(inverse ? result.kalshi_no_levels : result.kalshi_yes_levels, result.poly_no_levels);

  const color = ideal >= 5000 ? "text-green-400" : ideal >= 1000 ? "text-yellow-400" : "text-orange-400";
  const label = ideal >= 1_000_000
    ? `$${(ideal / 1_000_000).toFixed(1)}M`
    : ideal >= 1_000
      ? `$${(ideal / 1_000).toFixed(1)}K`
      : `$${ideal.toFixed(0)}`;

  const tooltip = [
    `Ideal bet: ${label}`,
    edge !== undefined ? `${result.fee_adjusted ? "Net" : "Gross"} edge at max: ${(edge * 100).toFixed(2)}%` : "",
    `Slippage at max: ${(slippage * 100).toFixed(2)}%`,
    `Shares: ${best?.max_shares?.toFixed(0) ?? "?"}`,
    `Order book levels: ${levels}`,
    `Direction: ${depthDirectionLabel(result.best_direction, result.yes_mapping)}`,
  ].filter(Boolean).join("\n");

  return (
    <span className={`text-[10px] font-mono font-semibold ${color}`} title={tooltip}>
      {label}
    </span>
  );
}

function depthFailureLabel(result: DepthResult): string {
  const reasons = [result.A?.reason, result.B?.reason].filter(Boolean).join(" | ").toLowerCase();
  if (reasons.includes("missing prices")) return "missing";
  if (reasons.includes("no net edge") || reasons.includes("no edge")) return "no edge";
  if (reasons.includes("insufficient order book depth")) return "shallow";
  return "no depth";
}

function depthFailureTooltip(result: DepthResult): string {
  const aReason = result.A?.reason ?? "unavailable";
  const bReason = result.B?.reason ?? "unavailable";
  return [
    "No executable depth found.",
    `A: ${aReason}`,
    `B: ${bReason}`,
    `Levels Y/N: Poly ${result.poly_yes_levels}/${result.poly_no_levels}, Kalshi ${result.kalshi_yes_levels}/${result.kalshi_no_levels}`,
    result.fee_adjusted ? "Threshold is net of configured fees." : "Threshold is gross edge.",
  ].join("\n");
}


// ─── Trade Preview Modal ────────────────────────────────────────────────────

function TradePreviewModal({
  modal,
  fees,
  onClose,
  onRecordPosition,
}: {
  modal: TradeModal;
  fees: FeeConfig;
  onClose: () => void;
  onRecordPosition?: (pos: Omit<ArbitragePosition, "id" | "addedAt" | "status">) => void;
}) {
  const { pair, poly, kalshi, calc, mode } = modal;
  const [executing, setExecuting] = useState(false);
  const [executionError, setExecutionError] = useState<string | null>(null);
  const executableContracts = Math.floor(calc.contracts);
  const executionCalc = executableContracts > 0
    ? calcTradeForContracts(calc.direction, calc.polyAsk, calc.kalshiAsk, executableContracts, fees, pair.yesMapping, poly)
    : null;
  const displayCalc = executionCalc ?? calc;
  const minPolyContracts = calc.polyAsk > 0 ? Math.ceil(POLY_MIN_MARKET_BUY_DOLLARS / calc.polyAsk) : Infinity;
  const minTotalCost = Number.isFinite(minPolyContracts)
    ? minPolyContracts * (
      calc.polyAsk +
      polyFeePerContract(calc.polyAsk, fees, poly) +
      calc.kalshiAsk +
      fees.kalshiFee * calc.kalshiAsk * (1 - calc.kalshiAsk)
    )
    : Infinity;
  const sizeRuleMessage = executableContracts < minPolyContracts
    ? `Minimum for this pair is ${minPolyContracts} contracts, about ${fmtDollar(minTotalCost)} total at current prices.`
    : null;
  const canExecuteLiveOpen = mode === "open" && !executing && !sizeRuleMessage && !!executionCalc && !!onRecordPosition;

  async function executeOpenTrade() {
    if (sizeRuleMessage) {
      setExecutionError(sizeRuleMessage);
      return;
    }
    setExecuting(true);
    setExecutionError(null);
    try {
      if (!onRecordPosition) {
        throw new Error("Position recording is unavailable, so live open is disabled.");
      }
      const statusRes = await fetch("/api/trades/status");
      const status = await statusRes.json().catch(() => null);
      if (!statusRes.ok || status?.execution_version !== EXPECTED_EXECUTION_VERSION) {
        const actualVersion = typeof status?.execution_version === "string" ? status.execution_version : "unknown";
        throw new Error(
          `Backend trading code is stale. Restart the backend; expected ${EXPECTED_EXECUTION_VERSION}, got ${actualVersion}.`,
        );
      }
      const res = await fetch("/api/trades/open", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          poly_id: pair.polyId,
          kalshi_id: pair.kalshiId,
          poly_action: calc.polyAction,
          kalshi_action: calc.kalshiAction,
          contracts: executableContracts,
          max_poly_price: calc.polyAsk,
          max_kalshi_price: calc.kalshiAsk,
          max_total_cost: executionCalc?.totalCost ?? calc.totalCost,
          first_venue: "auto",
          market_data_max_age_ms: 300,
          execution_strategy: "sequential",
          max_leg_slippage: 0.01,
          liquidity_buffer: 0.75,
          allow_shrink: true,
          poly_fee: fees.polyFee,
          kalshi_fee: fees.kalshiFee,
          min_net_edge: 0,
        }),
      });

      const data = await res.json().catch(() => null);
      if (!res.ok) {
        throw new Error(formatTradeError(data?.detail, res.status));
      }

      const openedContracts = Number(data?.contracts ?? executableContracts);
      const polyPrice = Number(data?.poly?.price ?? calc.polyAsk);
      const kalshiPrice = Number(data?.kalshi?.price ?? calc.kalshiAsk);
      const polySpend = Number(data?.poly?.spend ?? openedContracts * polyPrice);
      const kalshiSpend = Number(data?.kalshi?.spend ?? openedContracts * kalshiPrice);
      const polyFeesPaid = openedContracts * polyPrice * fees.polyFee;
      const kalshiFeesPaid = openedContracts * fees.kalshiFee * kalshiPrice * (1 - kalshiPrice);
      const totalFeesPaid = polyFeesPaid + kalshiFeesPaid;
      const polyCapital = polySpend + polyFeesPaid;
      const kalshiCapital = kalshiSpend + kalshiFeesPaid;
      const totalCapital = polyCapital + kalshiCapital;
      const lockedProfit = openedContracts * (1 - polyPrice - kalshiPrice) - totalFeesPaid;
      const lockedProfitPct = totalCapital > 0 ? (lockedProfit / totalCapital) * 100 : 0;

      onRecordPosition?.({
        polyId:          pair.polyId,
        polyTitle:       pair.polyTitle,
        polyEndDate:     poly.end_date ?? "",
        kalshiId:        pair.kalshiId,
        kalshiTitle:     pair.kalshiTitle,
        kalshiEndDate:   kalshi.end_date ?? "",
        direction:       calc.direction,
        yesMapping:      pair.yesMapping,
        polyAction:      calc.polyAction,
        kalshiAction:    calc.kalshiAction,
        polyEntryAsk:    polyPrice,
        kalshiEntryAsk:  kalshiPrice,
        contracts:       openedContracts,
        polyCapital,
        kalshiCapital,
        totalCapital,
        polyFeesPaid,
        kalshiFeesPaid,
        totalFeesPaid,
        lockedProfit,
        lockedProfitPct,
      });
      onClose();
    } catch (err) {
      setExecutionError(err instanceof Error ? err.message : "Live open failed");
    } finally {
      setExecuting(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70"
      onClick={() => {
        if (!executing) onClose();
      }}
    >
      <div
        className="bg-gray-900 border border-gray-700 rounded-xl shadow-2xl w-[480px] max-w-[95vw] p-6"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-start justify-between mb-5">
          <div>
            <h3 className="text-base font-bold text-white">
              {mode === "open" ? "Open Position" : "Close Position"}
            </h3>
            <p className="text-xs text-gray-500 mt-0.5">
              {mode === "open"
                ? "Arbitrage entry — buy both sides simultaneously"
                : "Exit both positions to realise profit"}
            </p>
          </div>
          <button
            onClick={onClose}
            disabled={executing}
            className="text-gray-500 hover:text-white disabled:hover:text-gray-500 disabled:cursor-not-allowed text-xl leading-none ml-4"
          >
            ×
          </button>
        </div>

        {/* Live execution banner */}
        <div className="mb-5 px-3 py-2 rounded-lg bg-red-950/40 border border-red-800/60 text-red-200 text-xs flex items-center gap-2">
          <span className="text-base">⚡</span>
          <span>Live trading enabled. This places direct buy orders on both venues using these price caps.</span>
        </div>

        {/* Trade breakdown */}
        {mode === "open" ? (
          <div className="space-y-3">
            <div className="rounded-lg bg-gray-800 p-4 space-y-3">
              <div className="flex items-center justify-between">
                <div>
                  <div className="text-xs text-gray-500 mb-0.5">Polymarket</div>
                  <div className="text-sm text-blue-300 font-medium truncate max-w-[260px]" title={pair.polyTitle}>
                    {pair.polyTitle}
                  </div>
                </div>
                <div className="text-right shrink-0 ml-3">
                  <div className={`text-sm font-bold ${calc.polyAction === "YES" ? "text-green-400" : "text-red-400"}`}>
                    Buy {calc.polyAction}
                  </div>
                  <div className="text-xs text-gray-400 font-mono">{fmtCent(calc.polyAsk)} ask · ${displayCalc.polySpend.toFixed(2)}</div>
                </div>
              </div>

              <div className="border-t border-gray-700" />

              <div className="flex items-center justify-between">
                <div>
                  <div className="text-xs text-gray-500 mb-0.5">Kalshi</div>
                  <div className="text-sm text-green-300 font-medium truncate max-w-[260px]" title={pair.kalshiTitle}>
                    {pair.kalshiTitle}
                  </div>
                </div>
                <div className="text-right shrink-0 ml-3">
                  <div className={`text-sm font-bold ${calc.kalshiAction === "YES" ? "text-green-400" : "text-red-400"}`}>
                    Buy {calc.kalshiAction}
                  </div>
                  <div className="text-xs text-gray-400 font-mono">{fmtCent(calc.kalshiAsk)} ask · ${displayCalc.kalshiSpend.toFixed(2)}</div>
                </div>
              </div>
            </div>

            {/* Summary row */}
            <div className="rounded-lg bg-gray-800/60 px-4 py-3 space-y-2 text-sm">
              <div className="flex items-center justify-between">
                <div className="text-gray-400 text-xs">Executable contracts</div>
                <div className="font-mono text-xs text-gray-300">
                  {executableContracts.toLocaleString()} whole
                </div>
              </div>
              <div className="flex items-center justify-between">
                <div className="text-gray-400 text-xs">Total committed</div>
                <div className="font-bold text-white font-mono">${displayCalc.totalCost.toFixed(2)}</div>
              </div>
              <div className="flex items-center justify-between">
                <div className="text-gray-400 text-xs">Gross profit (before fees)</div>
                <div className="text-gray-300 font-mono text-xs">
                  +${displayCalc.grossProfit.toFixed(2)}&nbsp;
                  <span className="text-gray-500">({displayCalc.grossProfitPct.toFixed(1)}%)</span>
                </div>
              </div>
              <div className="flex items-center justify-between border-t border-gray-700 pt-2">
                <div className="text-gray-400 text-xs">
                  Poly fee ({displayCalc.polyFeeSource === "fallback" ? `fallback ${(fees.polyFee * 100).toFixed(1)}%` : "market schedule"})
                </div>
                <div className="text-red-400 font-mono text-xs">−${displayCalc.polyFeesPaid.toFixed(2)}</div>
              </div>
              <div className="flex items-center justify-between">
                <div className="text-gray-400 text-xs">
                  Kalshi fee (taker, {(fees.kalshiFee * 100).toFixed(1)}% × P×(1−P))
                </div>
                <div className="text-red-400 font-mono text-xs">−${displayCalc.kalshiFeesPaid.toFixed(2)}</div>
              </div>
              <div className="flex items-center justify-between">
                <div className="text-gray-400 text-xs">Total fees</div>
                <div className="text-red-400 font-mono text-xs">−${displayCalc.totalFees.toFixed(2)}</div>
              </div>
              <div className="flex items-center justify-between border-t border-gray-700 pt-2">
                <div className="text-gray-300 text-xs font-semibold">Net profit</div>
                <div className={`font-bold font-mono ${displayCalc.netProfit >= 0 ? "text-green-400" : "text-red-400"}`}>
                  {displayCalc.netProfit >= 0 ? "+" : ""}${displayCalc.netProfit.toFixed(2)}&nbsp;
                  <span className="text-xs">({displayCalc.netProfitPct.toFixed(1)}%)</span>
                </div>
              </div>
            </div>

            <p className="text-[11px] text-gray-600 leading-relaxed">
              Fees are charged at entry: Polymarket as a % of trade value, Kalshi as a % of the
              at-risk amount per contract. Adjust rates via the Fees button in the panel header.
            </p>
            {sizeRuleMessage && (
              <div className="rounded-lg border border-yellow-800 bg-yellow-950/40 px-3 py-2 text-xs text-yellow-100">
                {sizeRuleMessage}
              </div>
            )}
            {executionError && (
              <div className="rounded-lg border border-red-800 bg-red-950/40 px-3 py-2 text-xs text-red-200">
                {executionError}
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-3">
            <div className="rounded-lg bg-gray-800 p-4 space-y-3">
              <div className="flex items-center justify-between">
                <div>
                  <div className="text-xs text-gray-500 mb-0.5">Polymarket</div>
                  <div className="text-sm text-blue-300 font-medium truncate max-w-[260px]" title={pair.polyTitle}>
                    {pair.polyTitle}
                  </div>
                </div>
                <div className="text-right shrink-0 ml-3">
                  <div className="text-sm font-bold text-orange-400">Sell {calc.polyAction}</div>
                  <div className="text-xs text-gray-400 font-mono">~${calc.polySpend.toFixed(2)} position</div>
                </div>
              </div>

              <div className="border-t border-gray-700" />

              <div className="flex items-center justify-between">
                <div>
                  <div className="text-xs text-gray-500 mb-0.5">Kalshi</div>
                  <div className="text-sm text-green-300 font-medium truncate max-w-[260px]" title={pair.kalshiTitle}>
                    {pair.kalshiTitle}
                  </div>
                </div>
                <div className="text-right shrink-0 ml-3">
                  <div className="text-sm font-bold text-orange-400">Sell {calc.kalshiAction}</div>
                  <div className="text-xs text-gray-400 font-mono">~${calc.kalshiSpend.toFixed(2)} position</div>
                </div>
              </div>
            </div>

            <div className="rounded-lg bg-gray-800/60 px-4 py-3 text-sm">
              <p className="text-gray-400 text-xs mb-1">Note on closing</p>
              <p className="text-gray-300 text-xs leading-relaxed">
                Closing sells both sides at current market prices. Profit realised depends on
                how prices have moved since entry. Current spread at close may differ from entry.
              </p>
            </div>
          </div>
        )}

        <div className="mt-5 flex justify-end gap-2">
          <button
            onClick={onClose}
            disabled={executing}
            className="px-4 py-2 rounded text-sm text-gray-400 hover:text-white bg-gray-800 hover:bg-gray-700 disabled:hover:bg-gray-800 disabled:hover:text-gray-400 disabled:cursor-not-allowed transition-colors"
          >
            Cancel
          </button>
          {mode === "open" ? (
            <button
              onClick={executeOpenTrade}
              disabled={!canExecuteLiveOpen}
              title={sizeRuleMessage ?? undefined}
              className="px-5 py-2 rounded text-sm font-bold bg-green-700 hover:bg-green-600 disabled:bg-gray-700 disabled:text-gray-500 disabled:cursor-not-allowed text-white transition-colors"
            >
              {executing ? "Executing..." : "Execute Live Open"}
            </button>
          ) : (
            <button
              disabled
              title="Trading API not yet connected"
              className="px-5 py-2 rounded text-sm font-bold bg-gray-700 text-gray-500 cursor-not-allowed"
            >
              Execute Close — coming soon
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

// ─── Helpers ────────────────────────────────────────────────────────────────

function computeEdge(
  poly: Market,
  kalshi: Market,
  fees: FeeConfig | null,
  yesMapping?: WhitelistedPair["yesMapping"],
): number | null {
  const best = bestEdgeCandidate(poly, kalshi, fees ?? { polyFee: 0, kalshiFee: 0 }, yesMapping);
  return best?.netEdge ?? null;
}

function bestEdgeCandidate(
  poly: Market,
  kalshi: Market,
  fees: FeeConfig,
  yesMapping?: WhitelistedPair["yesMapping"],
): EdgeCandidate | null {
  return edgeCandidates(poly, kalshi, fees, yesMapping)[0] ?? null;
}

function edgeCandidates(
  poly: Market,
  kalshi: Market,
  fees: FeeConfig,
  yesMapping?: WhitelistedPair["yesMapping"],
): EdgeCandidate[] {
  const candidates: EdgeCandidate[] = [];
  for (const direction of ["A", "B"] as const) {
    const { polyAction, kalshiAction } = actionsForDirection(direction, yesMapping);
    const polyAsk = polyAction === "YES" ? poly.yes_ask : poly.no_ask;
    const kalshiAsk = kalshiAction === "YES" ? kalshi.yes_ask : kalshi.no_ask;
    if (polyAsk <= 0 || kalshiAsk <= 0) continue;

    candidates.push({
      direction,
      polyAction,
      kalshiAction,
      polyAsk,
      kalshiAsk,
      grossEdge: 1 - polyAsk - kalshiAsk,
      netEdge: feeAdjustedEdge(polyAsk, kalshiAsk, fees, poly),
      polyFeePerContract: polyFeePerContract(polyAsk, fees, poly),
      polyFeeSource: polyFeeSource(poly),
    });
  }
  return candidates.sort((a, b) => b.netEdge - a.netEdge);
}

function feeAdjustedEdge(polyAsk: number, kalshiAsk: number, fees: FeeConfig, poly?: Market): number {
  return 1 - polyAsk - polyFeePerContract(polyAsk, fees, poly) - (
    kalshiAsk + fees.kalshiFee * kalshiAsk * (1 - kalshiAsk)
  );
}

function numeric(value: unknown): number | null {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function coerceRate(value: unknown): number | null {
  const parsed = numeric(value);
  if (parsed === null) return null;
  return Math.max(0, parsed > 1 ? parsed / 100 : parsed);
}

function polyFeeSchedule(poly?: Market): { rate: number; exponent: number; source: string } | null {
  if (!poly) return null;
  if (poly.fees_enabled === false) return { rate: 0, exponent: 0, source: "market_fees_disabled" };

  const candidates = [
    { raw: poly.poly_fee_info, source: poly.poly_fee_source || "clob_fd" },
    { raw: poly.fee_schedule, source: "fee_schedule" },
  ];
  for (const candidate of candidates) {
    if (!candidate.raw) continue;
    const rate = coerceRate(candidate.raw.rate);
    if (rate === null) continue;
    const exponent = numeric(candidate.raw.exponent) ?? 0;
    return { rate, exponent: Math.max(0, exponent), source: candidate.source };
  }

  const takerBaseFee = coerceRate(poly.taker_base_fee);
  if (takerBaseFee !== null) return { rate: takerBaseFee, exponent: 0, source: "market_fee_rate" };
  return null;
}

function polyFeePerContract(polyAsk: number, fees: FeeConfig, poly?: Market): number {
  if (polyAsk <= 0) return 0;
  const schedule = polyFeeSchedule(poly);
  if (schedule) return schedule.rate * Math.pow(polyAsk * (1 - polyAsk), schedule.exponent);
  return polyAsk * Math.max(0, fees.polyFee);
}

function polyFeeSource(poly?: Market): string {
  return polyFeeSchedule(poly)?.source ?? "fallback";
}

function calcTrade(
  poly: Market,
  kalshi: Market,
  betSize: number,
  fees: FeeConfig,
  yesMapping?: WhitelistedPair["yesMapping"],
): TradeCalc | null {
  const best = bestEdgeCandidate(poly, kalshi, fees, yesMapping);
  if (!best) return null;

  const { direction, polyAction, kalshiAction, polyAsk, kalshiAsk, grossEdge, netEdge } = best;

  // Kalshi fee basis: P × (1-P) per contract (bell curve, max 0.25 at 50¢)
  const kalshiFeeBasis = kalshiAsk * (1 - kalshiAsk);

  // Effective entry costs including fees
  const polyFeeAmount = best.polyFeePerContract ?? polyFeePerContract(polyAsk, fees, poly);
  const polyEffCost   = polyAsk + polyFeeAmount;
  const kalshiEffCost = kalshiAsk + fees.kalshiFee * kalshiFeeBasis;
  const totalEffCost  = polyEffCost + kalshiEffCost;

  // Units = how many contracts we can buy with betSize
  const units = betSize / totalEffCost;

  // Fee breakdown
  const polyFeesPaid   = units * polyFeeAmount;
  const kalshiFeesPaid = units * fees.kalshiFee * kalshiFeeBasis;
  const totalFees      = polyFeesPaid + kalshiFeesPaid;

  // Spending breakdown (base position + fee)
  const polySpend   = units * polyEffCost;
  const kalshiSpend = units * kalshiEffCost;

  // Gross: profit if fees were zero (raw market edge × units)
  const grossProfit    = units * (1 - (polyAsk + kalshiAsk));
  const grossProfitPct = (grossProfit / betSize) * 100;

  // Net: payout ($1/unit) minus total effective entry cost
  const netProfit    = units * (1 - totalEffCost);
  const netProfitPct = (netProfit / betSize) * 100;

  return {
    direction,
    polyAction,
    kalshiAction,
    polyAsk,
    kalshiAsk,
    grossEdge,
    netEdge,
    polyFeePerContract: polyFeeAmount,
    polyFeeSource: best.polyFeeSource,
    contracts: units,
    polySpend,
    kalshiSpend,
    totalCost: betSize,
    polyFeesPaid,
    kalshiFeesPaid,
    totalFees,
    grossProfit,
    grossProfitPct,
    netProfit,
    netProfitPct,
  };
}

function calcTradeForContracts(
  direction: "A" | "B",
  polyAsk: number,
  kalshiAsk: number,
  contracts: number,
  fees: FeeConfig,
  yesMapping?: WhitelistedPair["yesMapping"],
  poly?: Market,
): TradeCalc | null {
  if (contracts <= 0 || polyAsk <= 0 || kalshiAsk <= 0) return null;
  const kalshiFeeBasis = kalshiAsk * (1 - kalshiAsk);
  const polyFeeAmount = polyFeePerContract(polyAsk, fees, poly);
  const polyFeesPaid = contracts * polyFeeAmount;
  const kalshiFeesPaid = contracts * fees.kalshiFee * kalshiFeeBasis;
  const totalFees = polyFeesPaid + kalshiFeesPaid;
  const polySpend = contracts * polyAsk + polyFeesPaid;
  const kalshiSpend = contracts * kalshiAsk + kalshiFeesPaid;
  const totalCost = polySpend + kalshiSpend;
  const grossProfit = contracts * (1 - polyAsk - kalshiAsk);
  const netProfit = contracts - totalCost;

  const { polyAction, kalshiAction } = actionsForDirection(direction, yesMapping);

  return {
    direction,
    polyAction,
    kalshiAction,
    polyAsk,
    kalshiAsk,
    grossEdge: 1 - polyAsk - kalshiAsk,
    netEdge: contracts > 0 ? netProfit / contracts : 0,
    polyFeePerContract: polyFeeAmount,
    polyFeeSource: polyFeeSource(poly),
    contracts,
    polySpend,
    kalshiSpend,
    totalCost,
    polyFeesPaid,
    kalshiFeesPaid,
    totalFees,
    grossProfit,
    grossProfitPct: totalCost > 0 ? (grossProfit / totalCost) * 100 : 0,
    netProfit,
    netProfitPct: totalCost > 0 ? (netProfit / totalCost) * 100 : 0,
  };
}

function fmtCent(value: number): string {
  return `${Math.round(value * 100)}¢`;
}

function fmtQuote(bid: number, ask: number): string {
  if (bid <= 0 && ask <= 0) return "—";
  const bidText = bid > 0 ? fmtCent(bid) : "0¢";
  const askText = ask > 0 ? fmtCent(ask) : "—";
  return `${bidText}/${askText}`;
}

function fmtDollar(value: number): string {
  if (!Number.isFinite(value)) return "unknown";
  return `$${value.toFixed(2)}`;
}

function edgeTooltip(
  poly: Market,
  kalshi: Market,
  fees: FeeConfig,
  yesMapping?: WhitelistedPair["yesMapping"],
): string {
  const candidates = edgeCandidates(poly, kalshi, fees, yesMapping);
  const byDirection = new Map(candidates.map((candidate) => [candidate.direction, candidate]));
  const line = (direction: "A" | "B") => {
    const candidate = byDirection.get(direction);
    const label = `${direction}: ${depthDirectionLabel(direction, normalizedYesMapping(yesMapping))}`;
    if (!candidate) return `${label}: missing ask price`;
    return [
      label,
      `gross ${formatSignedPercent(candidate.grossEdge)}`,
      `net ${formatSignedPercent(candidate.netEdge)}`,
      `asks ${fmtCent(candidate.polyAsk)} + ${fmtCent(candidate.kalshiAsk)}`,
    ].join(" | ");
  };

  const best = candidates[0];
  return [
    best
      ? `Best: ${best.direction} (${best.polyAction} Poly / ${best.kalshiAction} Kalshi)`
      : "No complete buyable direction",
    line("A"),
    line("B"),
  ].join("\n");
}

function formatSignedPercent(value: number): string {
  return `${value > 0 ? "+" : ""}${(value * 100).toFixed(1)}%`;
}

function projectedApy(
  candidate: EdgeCandidate,
  polyEndDate?: string,
  kalshiEndDate?: string,
): { annualYield: number; netRoi: number; days: number; laterClose: string } | null {
  const polyClose = Date.parse(polyEndDate ?? "");
  const kalshiClose = Date.parse(kalshiEndDate ?? "");
  if (!Number.isFinite(polyClose) || !Number.isFinite(kalshiClose)) return null;

  const laterCloseMs = Math.max(polyClose, kalshiClose);
  const holdingMs = laterCloseMs - Date.now();
  const netCostPerContract = 1 - candidate.netEdge;
  if (holdingMs <= 0 || netCostPerContract <= 0) return null;

  const days = holdingMs / 86_400_000;
  const netRoi = candidate.netEdge / netCostPerContract;
  const annualYield = netRoi * (365 / days);
  if (!Number.isFinite(annualYield)) return null;
  return {
    annualYield,
    netRoi,
    days,
    laterClose: new Date(laterCloseMs).toISOString(),
  };
}

function formatProjectedYield(value: number): string {
  const pct = value * 100;
  const sign = pct > 0 ? "+" : "";
  if (Math.abs(pct) >= 1_000_000) return `${sign}${(pct / 1_000_000).toFixed(1)}M%`;
  if (Math.abs(pct) >= 10_000) return `${sign}${(pct / 1_000).toFixed(1)}K%`;
  return `${sign}${pct.toFixed(1)}%`;
}

function normalizedYesMapping(value?: WhitelistedPair["yesMapping"]): "kalshi_yes" | "kalshi_no" {
  return value === "kalshi_no" ? "kalshi_no" : "kalshi_yes";
}

function actionsForDirection(
  direction: "A" | "B",
  yesMapping?: WhitelistedPair["yesMapping"],
): { polyAction: "YES" | "NO"; kalshiAction: "YES" | "NO" } {
  if (normalizedYesMapping(yesMapping) === "kalshi_no") {
    return direction === "A"
      ? { polyAction: "YES", kalshiAction: "YES" }
      : { polyAction: "NO", kalshiAction: "NO" };
  }
  return direction === "A"
    ? { polyAction: "YES", kalshiAction: "NO" }
    : { polyAction: "NO", kalshiAction: "YES" };
}

function depthDirectionLabel(direction: "A" | "B", yesMapping?: "kalshi_yes" | "kalshi_no"): string {
  const { polyAction, kalshiAction } = actionsForDirection(direction, yesMapping);
  return `${polyAction} Poly + ${kalshiAction} Kalshi`;
}

function isOldPair(poly?: Market, kalshi?: Market): boolean {
  if (getSettlingState(poly, kalshi, poly?.end_date ?? "", kalshi?.end_date ?? "").settling) {
    return true;
  }

  if ((hasMarketClosed(poly) && terminalOutcome(poly)) || (hasMarketClosed(kalshi) && terminalOutcome(kalshi))) {
    return true;
  }

  return bothMarketsClosed(poly, kalshi);
}

function isCleanupEligiblePair(pair: WhitelistedPair, poly?: Market, kalshi?: Market, now = new Date()): boolean {
  if (poly && kalshi) return bothMarketsClosed(poly, kalshi);

  // Old venue APIs commonly stop returning finalized markets. Treat one
  // missing leg as stale only when the other leg is demonstrably closed and
  // both the pair and that close are at least 24 hours old. Never infer stale
  // when both legs are missing: that can indicate an upstream outage.
  const available = poly ?? kalshi;
  if (!available || !hasMarketClosed(available)) return false;

  const graceMs = 24 * 60 * 60 * 1000;
  const addedAt = Date.parse(pair.addedAt);
  const closedAt = Date.parse(available.end_date);
  return Number.isFinite(addedAt)
    && Number.isFinite(closedAt)
    && addedAt <= now.getTime() - graceMs
    && closedAt <= now.getTime() - graceMs;
}

function bothMarketsClosed(poly?: Market, kalshi?: Market): boolean {
  if (!poly || !kalshi) return false;
  return isPastClosedMarket(poly) && isPastClosedMarket(kalshi);
}

function isPastClosedMarket(market?: Market): boolean {
  return hasMarketClosed(market);
}

function settlingTitle(settling: SettlingState): string {
  const settled = settling.settledVenue ? venueLabel(settling.settledVenue) : "One venue";
  const waiting = settling.waitingVenue ? venueLabel(settling.waitingVenue) : "the other venue";
  const date = settling.fullResolutionDate ? ` on ${formatDate(settling.fullResolutionDate)}` : "";
  return `${settled} appears resolved; waiting for ${waiting} full resolution${date}. Profit indicators are not updated from this theoretical state.`;
}

function venueLabel(venue: "polymarket" | "kalshi") {
  return venue === "polymarket" ? "Polymarket" : "Kalshi";
}

function formatTradeError(detail: unknown, status: number): string {
  if (typeof detail === "string") return friendlyTradeMessage(detail, status);
  if (detail && typeof detail === "object") {
    const obj = detail as { message?: unknown; execution_version?: unknown };
    const message = typeof obj.message === "string"
      ? friendlyTradeMessage(obj.message, status)
      : `Live open rejected with HTTP ${status}`;
    return typeof obj.execution_version === "string"
      ? `${message} (${obj.execution_version})`
      : message;
  }
  return `Live open rejected with HTTP ${status}`;
}

function friendlyTradeMessage(message: string, status: number): string {
  const lowered = message.toLowerCase();
  if (lowered.includes("fill_or_kill_insufficient_resting_volume") || lowered.includes("resting volume")) {
    return "FOK could not fill the whole size at current resting volume. The book moved or thinned; retry with the fresh depth-guarded size.";
  }
  if (lowered.includes("fresh order-book depth is too thin") || lowered.includes("fresh depth")) {
    return message;
  }
  return message || `Live open rejected with HTTP ${status}`;
}

function formatDate(dateStr: string): string {
  if (!dateStr) return "—";
  try {
    return new Date(dateStr).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
  } catch {
    return dateStr;
  }
}

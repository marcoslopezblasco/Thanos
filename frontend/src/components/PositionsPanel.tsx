import { useEffect, useMemo, useState } from "react";
import type { ArbitragePosition, Market } from "../types";
import { Fragment } from "react";
import { getSettlingState, type SettlingState } from "../utils/settlement";

const FEE_STORAGE_KEY = "arbitroly:fees";
const LEGACY_FEE_STORAGE_KEY = "thanos:fees";
const DEFAULT_FEES = { polyFee: 0.02, kalshiFee: 0.07 };
const COMPACT_TAG_CLASS = "rounded border px-1 py-[1px] text-[8px] font-bold leading-tight tracking-wide";

function loadFees() {
  try {
    return { ...DEFAULT_FEES, ...JSON.parse((localStorage.getItem(FEE_STORAGE_KEY) ?? localStorage.getItem(LEGACY_FEE_STORAGE_KEY)) ?? "{}") };
  } catch {
    return DEFAULT_FEES;
  }
}

interface LiveEntry {
  poly?: Market;
  kalshi?: Market;
}

interface Balance {
  total?: number;
  available?: number;
  reserved?: number;
  error?: string;
  note?: string;
}

interface Balances {
  polymarket?: Balance;
  kalshi?: Balance;
}

interface BalanceView {
  total: number;
  available: number;
  invested: number;
  hasNote: boolean;
  error?: string;
}

interface PositionsPanelProps {
  positions: ArbitragePosition[];
  onRemove: (id: string) => void;
  onClose?: (id: string, realizedPnl: number) => void;
}

export function PositionsPanel({ positions, onRemove }: PositionsPanelProps) {
  const [liveData, setLiveData] = useState<Record<string, LiveEntry>>({});
  const [refreshing, setRefreshing] = useState<Record<string, boolean>>({});
  const [refreshingAll, setRefreshingAll] = useState(false);
  const [balances, setBalances] = useState<Balances>({});
  const [balancesLoading, setBalancesLoading] = useState(false);
  const fees = loadFees();

  const openPositions = useMemo(
    () =>
      positions
        .filter((p) => p.status === "open" && p.executionMode !== "paper")
        .sort(recoveryFirstSort),
    [positions],
  );
  const botHistory = useMemo(
    () =>
      positions
        .filter((p) => p.source === "bot" && p.executionMode !== "paper")
        .sort(newestTradeFirstSort),
    [positions],
  );
  const botStats = useMemo(() => calcBotStats(botHistory), [botHistory]);
  const openPositionKey = useMemo(
    () => openPositions.map((pos) => pos.id).sort().join("|"),
    [openPositions],
  );

  const totals = useMemo(() => {
    const totalCapital = openPositions.reduce((s, p) => s + p.totalCapital, 0);
    const lockedProfit = openPositions.reduce((s, p) => s + p.lockedProfit, 0);
    const lockedPct = totalCapital > 0 ? (lockedProfit / totalCapital) * 100 : 0;
    return { totalCapital, lockedProfit, lockedPct };
  }, [openPositions]);
  const liveVenueCapital = useMemo(() => {
    return openPositions.reduce(
      (sum, pos) => ({
        polymarket: sum.polymarket + (pos.polyCapital ?? 0),
        kalshi: sum.kalshi + (pos.kalshiCapital ?? 0),
      }),
      { polymarket: 0, kalshi: 0 },
    );
  }, [openPositions]);
  const balanceViews = useMemo(
    () => ({
      polymarket: getBalanceView(balances.polymarket, liveVenueCapital.polymarket),
      kalshi: getBalanceView(balances.kalshi, liveVenueCapital.kalshi),
    }),
    [balances, liveVenueCapital],
  );

  async function fetchBalances() {
    setBalancesLoading(true);
    try {
      const res = await fetch("/api/balances");
      if (res.ok) setBalances(await res.json());
    } finally {
      setBalancesLoading(false);
    }
  }

  // Auto-fetch balances on first mount
  useEffect(() => { fetchBalances(); }, []);

  async function fetchLivePrices(pos: ArbitragePosition) {
    setRefreshing((prev) => ({ ...prev, [pos.id]: true }));
    try {
      const res = await fetch(
        `/api/markets/pairs?poly_ids=${encodeURIComponent(pos.polyId)}&kalshi_ids=${encodeURIComponent(pos.kalshiId)}`,
      );
      if (res.ok) {
        const data = await res.json();
        setLiveData((prev) => ({
          ...prev,
          [pos.id]: {
            poly:   (data.polymarket ?? [])[0] as Market | undefined,
            kalshi: (data.kalshi     ?? [])[0] as Market | undefined,
          },
        }));
      }
    } finally {
      setRefreshing((prev) => ({ ...prev, [pos.id]: false }));
    }
  }

  async function fetchAllLivePrices() {
    if (!openPositions.length) return;
    setRefreshingAll(true);
    try {
      const polyIds   = [...new Set(openPositions.map((p) => p.polyId))].join(",");
      const kalshiIds = [...new Set(openPositions.map((p) => p.kalshiId))].join(",");
      const res = await fetch(
        `/api/markets/pairs?poly_ids=${encodeURIComponent(polyIds)}&kalshi_ids=${encodeURIComponent(kalshiIds)}`,
      );
      if (res.ok) {
        const data = await res.json();
        const polyMap   = new Map<string, Market>((data.polymarket ?? []).map((m: Market) => [m.id, m]));
        const kalshiMap = new Map<string, Market>((data.kalshi     ?? []).map((m: Market) => [m.id, m]));
        const next: Record<string, LiveEntry> = {};
        for (const pos of openPositions) {
          next[pos.id] = { poly: polyMap.get(pos.polyId), kalshi: kalshiMap.get(pos.kalshiId) };
        }
        setLiveData(next);
      }
    } finally {
      setRefreshingAll(false);
    }
  }

  useEffect(() => {
    if (openPositionKey) void fetchAllLivePrices();
  }, [openPositionKey]);

  return (
    <div className="space-y-3">
      <TradeHistoryPanel positions={botHistory} stats={botStats} liveData={liveData} />

      <div className="bg-gray-900 border border-gray-800 rounded-lg overflow-hidden">
      {/* Header row 1: title + positions stats + refresh buttons */}
      <div className="px-4 py-2.5 border-b border-gray-800 bg-gray-900/50 flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-3 min-w-0 flex-wrap">
          <h2 className="font-semibold text-white shrink-0">Active Positions</h2>
          <span className="text-xs text-gray-500 shrink-0">
            {openPositions.length} position{openPositions.length !== 1 ? "s" : ""}
          </span>
          {openPositions.length > 0 && (
            <div className="flex items-center gap-3 text-xs ml-1">
              <span className="text-gray-500 shrink-0">
                Capital:{" "}
                <span className="text-gray-300 font-mono">${totals.totalCapital.toFixed(2)}</span>
              </span>
              <span className="text-gray-700">·</span>
              <span className="text-gray-500 shrink-0">
                Locked:{" "}
                <span className={`font-mono font-semibold ${totals.lockedProfit >= 0 ? "text-green-400" : "text-red-400"}`}>
                  {totals.lockedProfit >= 0 ? "+" : ""}${totals.lockedProfit.toFixed(2)}
                </span>
                <span className="text-gray-600 ml-1">({totals.lockedPct.toFixed(1)}%)</span>
              </span>
            </div>
          )}
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <button
            onClick={fetchBalances}
            disabled={balancesLoading}
            title="Refresh account balances"
            className={`px-3 py-1.5 rounded text-sm font-semibold transition-colors flex items-center gap-1.5 ${
              balancesLoading ? "bg-gray-700 text-gray-500 cursor-not-allowed" : "bg-gray-700 hover:bg-gray-600 text-gray-300"
            }`}
          >
            <span className={`inline-block text-base leading-none ${balancesLoading ? "animate-spin" : ""}`}>↻</span>
            Balances
          </button>
          <button
            onClick={fetchAllLivePrices}
            disabled={refreshingAll || openPositions.length === 0}
            title="Refresh live prices for all positions"
            className={`px-3 py-1.5 rounded text-sm font-semibold transition-colors flex items-center gap-1.5 ${
              refreshingAll || openPositions.length === 0
                ? "bg-gray-700 text-gray-500 cursor-not-allowed"
                : "bg-gray-700 hover:bg-gray-600 text-gray-300"
            }`}
          >
            <span className={`inline-block text-base leading-none ${refreshingAll ? "animate-spin" : ""}`}>↻</span>
            {refreshingAll ? "Refreshing…" : "Refresh P&L"}
          </button>
        </div>
      </div>

      {/* Header row 2: account balances */}
      <div className="px-4 py-2 border-b border-gray-800/60 bg-gray-900/30 flex items-center gap-6 flex-wrap">
        <BalancePill
          label="Polymarket"
          color="blue"
          view={balanceViews.polymarket}
          loading={balancesLoading}
        />
        <span className="text-gray-800 text-sm">|</span>
        <BalancePill
          label="Kalshi"
          color="green"
          view={balanceViews.kalshi}
          loading={balancesLoading}
        />
        <span className="text-gray-800 text-sm">|</span>
        <ArbitrolyBalancePill
          polymarket={balanceViews.polymarket}
          kalshi={balanceViews.kalshi}
          stats={botStats}
          loading={balancesLoading}
        />
      </div>

      {/* Body */}
      {openPositions.length === 0 ? (
        <div className="flex items-center justify-center h-24 text-gray-600 text-sm">
          No open positions — use the{" "}
          <span className="mx-1 px-1.5 py-0.5 rounded text-xs bg-green-900/40 text-green-400 font-semibold">
            OPEN
          </span>{" "}
          button on a whitelisted pair to open one.
        </div>
      ) : (
        <div className="overflow-auto" style={{ maxHeight: "272px" }}>
          <table className="w-full text-sm text-left">
            <thead className="sticky top-0 bg-gray-900/95 backdrop-blur z-10">
              <tr className="text-[11px] text-gray-500 uppercase tracking-wide border-b border-gray-800">
                <th className="px-2 py-1.5 w-[30%]">Pair</th>
                <th className="px-2 py-1.5 w-[12%]">Direction</th>
                <th className="px-2 py-1.5 w-[9%]">Entered</th>
                <th className="px-2 py-1.5 w-[8%] text-right">Contracts</th>
                <th className="px-2 py-1.5 w-[8%] text-right">Capital</th>
                <th className="px-2 py-1.5 w-[9%] text-right">Locked</th>
                <th className="px-2 py-1.5 w-[9%] text-right">Unrealized</th>
                <th className="px-2 py-1.5 w-[8%] text-center">Closes</th>
                <th className="px-2 py-1.5 w-[7%] text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-800/50">
              {openPositions.map((pos) => {
                const live       = liveData[pos.id];
                const isOneSided = pos.recoveryState === "one_sided";
                const isRecoveryStopped = pos.recoveryState === "recovery_stopped";
                const isTerminalOneSided = pos.recoveryState === "terminal_one_sided";
                const isUnpaired = isOneSided || isRecoveryStopped || isTerminalOneSided;
                const isRecovered = pos.recoveryState === "paired_after_recovery";
                const unrealized = !isUnpaired && live?.poly && live?.kalshi
                  ? calcUnrealizedPnl(pos, live.poly, live.kalshi, fees)
                  : null;
                const endDate = isUnpaired && pos.filledVenue === "kalshi"
                  ? pos.kalshiEndDate || pos.polyEndDate
                  : isUnpaired && pos.filledVenue === "polymarket"
                    ? pos.polyEndDate || pos.kalshiEndDate
                    : pos.polyEndDate || pos.kalshiEndDate;
                const isRefreshing = refreshing[pos.id];
                const isPaper = pos.executionMode === "paper";
                const settling: SettlingState = isTerminalOneSided
                  ? terminalOneSidedSettlingState(pos)
                  : isUnpaired
                    ? { settling: false }
                    : getSettlingState(live?.poly, live?.kalshi, pos.polyEndDate, pos.kalshiEndDate);

                return (
                  <tr key={pos.id} className="hover:bg-gray-800/30 transition-colors">
                    {/* Pair */}
                    <td className="px-2 py-1.5">
                      <div className="flex items-start gap-2">
                        <div className="min-w-0 flex-1 leading-tight">
                          <div
                            className="truncate text-[11px] text-blue-300"
                            title={pos.polyTitle}
                          >
                            {pos.polyTitle}
                          </div>
                          <div
                            className="truncate text-[11px] text-green-300"
                            title={pos.kalshiTitle}
                          >
                            {pos.kalshiTitle}
                          </div>
                        </div>
                        <div className="flex shrink-0 flex-wrap justify-end gap-1">
                          <span
                            className={`${COMPACT_TAG_CLASS} ${
                              isPaper
                                ? "border-yellow-700 bg-yellow-950/40 text-yellow-200"
                                : "border-red-800 bg-red-950/40 text-red-200"
                            }`}
                            title={isPaper ? "Paper/test position. Does not represent live exchange exposure." : "Live/dashboard position."}
                          >
                            {isPaper ? "TEST" : "LIVE"}
                          </span>
                          {pos.source === "bot" && (
                            <span className={`${COMPACT_TAG_CLASS} border-blue-900 bg-blue-950/30 text-blue-200`}>
                              BOT
                            </span>
                          )}
                          {isOneSided && (
                            <span
                              className={`${COMPACT_TAG_CLASS} border-red-800 bg-red-950/40 text-red-200`}
                              title={`Filled ${venueLabel(pos.filledVenue ?? "kalshi")}; bot is retrying the missing ${venueLabel(pos.missingVenue ?? "polymarket")} leg.`}
                            >
                              RECOVERY
                            </span>
                          )}
                          {isTerminalOneSided && (
                            <span
                              className={`${COMPACT_TAG_CLASS} border-amber-800 bg-amber-950/40 text-amber-200`}
                              title={terminalOneSidedTitle(pos)}
                            >
                              SETTLING
                            </span>
                          )}
                          {isRecoveryStopped && (
                            <span
                              className={`${COMPACT_TAG_CLASS} border-orange-800 bg-orange-950/40 text-orange-200`}
                              title={recoveryStoppedTitle(pos)}
                            >
                              UNPAIRED
                            </span>
                          )}
                          {isRecovered && (
                            <span
                              className={`${COMPACT_TAG_CLASS} border-emerald-800 bg-emerald-950/40 text-emerald-200`}
                              title="This position started one-sided and the bot later filled the missing counterpart."
                            >
                              RECOVERED
                            </span>
                          )}
                          {!isUnpaired && settling.settling && (
                            <span
                              className={`${COMPACT_TAG_CLASS} border-amber-800 bg-amber-950/40 text-amber-200`}
                              title={settlingTitle(settling)}
                            >
                              SETTLING
                            </span>
                          )}
                        </div>
                      </div>
                    </td>

                    {/* Direction + entry prices */}
                    <td className="px-2 py-1.5">
                      <div className="text-[10px] leading-tight">
                        <span className={pos.polyAction === "YES" ? "text-green-400" : "text-orange-400"}>
                          {pos.polyAction}
                        </span>
                        <span className="text-gray-500"> Poly · </span>
                        <span className="text-gray-400 font-mono">
                          {isUnpaired && pos.missingVenue === "polymarket" ? (isOneSided ? "pending" : "none") : fmtCent(pos.polyEntryAsk)}
                        </span>
                      </div>
                      <div className="text-[10px] leading-tight">
                        <span className={pos.kalshiAction === "YES" ? "text-green-400" : "text-orange-400"}>
                          {pos.kalshiAction}
                        </span>
                        <span className="text-gray-500"> Kalshi · </span>
                        <span className="text-gray-400 font-mono">
                          {isUnpaired && pos.missingVenue === "kalshi" ? (isOneSided ? "pending" : "none") : fmtCent(pos.kalshiEntryAsk)}
                        </span>
                      </div>
                    </td>

                    {/* Entered */}
                    <td className="px-2 py-1.5 font-mono text-[10px] text-gray-500">
                      {formatDate(pos.addedAt)}
                    </td>

                    {/* Contracts */}
                    <td className="px-2 py-1.5 text-right font-mono text-xs text-gray-300">
                      {pos.contracts.toFixed(1)}
                    </td>

                    {/* Capital */}
                    <td className="px-2 py-1.5 text-right">
                      <div className="font-mono text-xs text-gray-300">${pos.totalCapital.toFixed(2)}</div>
                      <div className="text-[10px] text-gray-600 font-mono">
                        fees −${pos.totalFeesPaid.toFixed(2)}
                      </div>
                    </td>

                    {/* Locked profit */}
                    <td className="px-2 py-1.5 text-right">
                      {isUnpaired ? (
                        <>
                          <div className={`text-xs font-mono font-semibold ${isTerminalOneSided ? "text-amber-200" : isRecoveryStopped ? "text-orange-200" : "text-red-300"}`}>
                            {isTerminalOneSided ? "settling" : isRecoveryStopped ? "unpaired" : "pending"}
                          </div>
                          <div className="text-[10px] text-gray-600 font-mono">
                            {isTerminalOneSided ? "one-sided" : isRecoveryStopped ? "stopped" : "recovering"}
                          </div>
                        </>
                      ) : (
                        <>
                          <div
                            className={`text-xs font-mono font-semibold ${pos.lockedProfit >= 0 ? "text-green-400" : "text-red-400"}`}
                          >
                            {pos.lockedProfit >= 0 ? "+" : ""}${pos.lockedProfit.toFixed(2)}
                          </div>
                          <div className="text-[10px] text-gray-600 font-mono">
                            {pos.lockedProfitPct.toFixed(1)}%
                          </div>
                        </>
                      )}
                    </td>

                    {/* Unrealized P&L */}
                    <td className="px-2 py-1.5 text-right">
                      {unrealized !== null ? (
                        <>
                          <div
                            className={`text-xs font-mono font-semibold ${unrealized >= 0 ? "text-green-400" : "text-red-400"}`}
                          >
                            {unrealized >= 0 ? "+" : ""}${unrealized.toFixed(2)}
                          </div>
                          <div className="text-[10px] text-gray-600 font-mono">
                            {((unrealized / pos.totalCapital) * 100).toFixed(1)}%
                          </div>
                        </>
                      ) : (
                        <span className="text-gray-700 text-xs">—</span>
                      )}
                    </td>

                    {/* Closes */}
                    <td className="px-2 py-1.5 text-center text-xs text-gray-400">
                      {settling.settling && settling.fullResolutionDate ? (
                        <div className="leading-tight">
                          <div className="text-amber-200">Settles</div>
                          <div className="font-mono text-[10px] text-gray-500">{formatDate(settling.fullResolutionDate)}</div>
                        </div>
                      ) : (
                        endDate ? formatDate(endDate) : "—"
                      )}
                    </td>

                    {/* Actions */}
                    <td className="px-2 py-1.5">
                      <div className="flex items-center justify-end gap-0.5">
                        <button
                          disabled
                          title="Live close from active positions is not connected yet"
                          className="rounded bg-gray-800 px-1.5 py-0.5 text-[10px] font-bold tracking-wide text-gray-600 cursor-not-allowed transition-colors"
                        >
                          CLOSE
                        </button>
                        <button
                          onClick={() => fetchLivePrices(pos)}
                          disabled={isRefreshing}
                          title="Refresh live prices"
                          className={`rounded px-1.5 py-0.5 text-xs transition-colors ${
                            isRefreshing
                              ? "text-gray-600 cursor-not-allowed"
                              : "text-gray-500 hover:text-gray-200 hover:bg-gray-700"
                          }`}
                        >
                          <span className={isRefreshing ? "animate-spin inline-block" : ""}>↻</span>
                        </button>
                        <button
                          onClick={() => onRemove(pos.id)}
                          title="Remove position"
                          className="rounded px-1.5 py-0.5 text-xs text-gray-600 transition-colors hover:bg-gray-800/60 hover:text-red-400"
                        >
                          ×
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      </div>
    </div>
  );
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

interface BotStats {
  openCount: number;
  closedCount: number;
  deployed: number;
  closedCapital: number;
  lockedOpen: number;
  realized: number;
  realizedPct: number | null;
  totalPnl: number;
  winRate: number | null;
}

function TradeHistoryPanel({
  positions,
  stats,
  liveData,
}: {
  positions: ArbitragePosition[];
  stats: BotStats;
  liveData: Record<string, LiveEntry>;
}) {
  const history = [...positions].sort(newestTradeFirstSort);

  return (
    <section className="bg-gray-900 border border-gray-800 rounded-lg overflow-hidden">
      <div className="px-4 py-2.5 border-b border-gray-800 bg-gray-900/50 flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-3 min-w-0 flex-wrap">
          <h2 className="font-semibold text-white shrink-0">Bot Trade History</h2>
          <span className="text-xs text-gray-500 shrink-0">live bot only</span>
        </div>
        <div className="text-xs text-gray-500">
          {stats.openCount} open / {stats.closedCount} closed
        </div>
      </div>

      <div className="px-4 py-2 grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-x-6 gap-y-2 border-b border-gray-800/60">
        <HistoryMetric label="Trades" value={String(positions.length)} />
        <HistoryMetric label="Deployed" value={formatMoney(stats.deployed)} />
        <HistoryMetric label="Open Locked" value={formatSignedMoney(stats.lockedOpen)} tone={toneForNumber(stats.lockedOpen)} />
        <HistoryMetric label="Realized" value={formatSignedMoney(stats.realized)} tone={toneForNumber(stats.realized)} />
        <HistoryMetric label="Total P&L" value={formatSignedMoney(stats.totalPnl)} tone={toneForNumber(stats.totalPnl)} />
        <HistoryMetric label="Win Rate" value={stats.winRate === null ? "-" : `${stats.winRate.toFixed(0)}%`} />
      </div>

      {history.length === 0 ? (
        <div className="px-4 py-5 text-sm text-gray-600">No live bot trades yet.</div>
      ) : (
        <div className="overflow-auto" style={{ maxHeight: "360px" }}>
          <table className="w-full text-sm text-left">
            <thead className="sticky top-0 bg-gray-900/95 backdrop-blur z-10">
              <tr className="text-[11px] text-gray-500 uppercase tracking-wide border-b border-gray-800">
                <th className="px-2 py-1.5 w-[12%]">Time</th>
                <th className="px-2 py-1.5 w-[42%]">Pair</th>
                <th className="px-2 py-1.5 w-[10%]">State</th>
                <th className="px-2 py-1.5 w-[10%] text-right">Contracts</th>
                <th className="px-2 py-1.5 w-[12%] text-right">Capital</th>
                <th className="px-2 py-1.5 w-[14%] text-right">Result</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-800/50">
              {history.map((pos, index) => {
                const isClosed = pos.status === "closed";
                const isOneSided = pos.recoveryState === "one_sided";
                const isRecoveryStopped = pos.recoveryState === "recovery_stopped";
                const isTerminalOneSided = pos.recoveryState === "terminal_one_sided";
                const isUnpaired = isOneSided || isRecoveryStopped || isTerminalOneSided;
                const isRecovered = pos.recoveryState === "paired_after_recovery";
                const live = liveData[pos.id];
                const settling: SettlingState = !isClosed && !isUnpaired
                  ? getSettlingState(live?.poly, live?.kalshi, pos.polyEndDate, pos.kalshiEndDate)
                  : isTerminalOneSided
                    ? terminalOneSidedSettlingState(pos)
                  : { settling: false };
                const pnl = isUnpaired ? 0 : isClosed ? Number(pos.realizedPnl ?? 0) : pos.lockedProfit;
                const pct = pos.totalCapital > 0 ? (pnl / pos.totalCapital) * 100 : 0;
                const stateLabel = isOneSided ? "RECOVERY" : isRecoveryStopped ? "UNPAIRED" : isTerminalOneSided ? "SETTLING" : isRecovered ? "RECOVERED" : isClosed ? "CLOSED" : settling.settling ? "SETTLING" : "OPEN";
                const tradeDate = formatTradeDate(pos.addedAt);
                const previousTrade = index > 0 ? history[index - 1] : undefined;
                const previousTradeDate = previousTrade ? formatTradeDate(previousTrade.addedAt) : null;

                return (
                  <Fragment key={pos.id}>
                  {tradeDate !== previousTradeDate && (
                    <tr className="bg-gray-950/70 border-y border-gray-800">
                      <td colSpan={6} className="px-2 py-1 text-[11px] font-semibold uppercase tracking-wide text-gray-400">
                        {tradeDate}
                      </td>
                    </tr>
                  )}
                  <tr className="hover:bg-gray-800/30 transition-colors">
                    <td className="px-2 py-1.5 text-xs text-gray-500 whitespace-nowrap">
                      <div>{formatTradeTime(pos.addedAt)}</div>
                      {pos.closedAt && (
                        <div className="text-[10px] text-gray-600" title={`Closed ${formatDateTimeLong(pos.closedAt)}`}>
                          closed {formatTradeTime(pos.closedAt)}
                        </div>
                      )}
                    </td>
                    <td className="px-2 py-1.5 min-w-[260px] leading-tight">
                      <div className="text-xs text-blue-300 truncate max-w-[460px]" title={pos.polyTitle}>
                        {pos.polyTitle}
                      </div>
                      <div className="text-xs text-green-300 truncate max-w-[460px]" title={pos.kalshiTitle}>
                        {pos.kalshiTitle}
                      </div>
                    </td>
                    <td className="px-2 py-1.5">
                      <span
                        className={`${COMPACT_TAG_CLASS} ${
                          isClosed
                            ? "border-gray-700 bg-gray-800/60 text-gray-300"
                            : isOneSided
                              ? "border-red-800 bg-red-950/40 text-red-200"
                            : isRecoveryStopped
                              ? "border-orange-800 bg-orange-950/40 text-orange-200"
                            : isTerminalOneSided
                              ? "border-amber-800 bg-amber-950/40 text-amber-200"
                            : isRecovered
                              ? "border-emerald-800 bg-emerald-950/40 text-emerald-200"
                            : settling.settling
                              ? "border-amber-800 bg-amber-950/40 text-amber-200"
                            : "border-blue-900 bg-blue-950/30 text-blue-200"
                        }`}
                        title={
                          isOneSided
                            ? `Filled ${venueLabel(pos.filledVenue ?? "kalshi")}; retrying missing ${venueLabel(pos.missingVenue ?? "polymarket")} leg.`
                            : isRecoveryStopped
                              ? recoveryStoppedTitle(pos)
                            : isTerminalOneSided
                              ? terminalOneSidedTitle(pos)
                            : isRecovered
                              ? "Started one-sided; bot filled the missing counterpart."
                            : settling.settling
                              ? settlingTitle(settling)
                              : undefined
                        }
                      >
                        {stateLabel}
                      </span>
                      {settling.settling && settling.fullResolutionDate && (
                        <div className="mt-0.5 text-[10px] font-mono text-gray-500">
                          until {formatDate(settling.fullResolutionDate)}
                        </div>
                      )}
                    </td>
                    <td className="px-2 py-1.5 text-right font-mono text-xs text-gray-300">
                      {pos.contracts.toFixed(1)}
                    </td>
                    <td className="px-2 py-1.5 text-right font-mono text-xs text-gray-300">
                      {formatMoney(pos.totalCapital)}
                    </td>
                    <td className="px-2 py-1.5 text-right">
                      {isUnpaired ? (
                        <>
                          <div className={`font-mono text-xs font-semibold ${isTerminalOneSided ? "text-amber-200" : isRecoveryStopped ? "text-orange-200" : "text-red-300"}`}>
                            {isTerminalOneSided ? "settling" : isRecoveryStopped ? "unpaired" : "pending"}
                          </div>
                          <div className="text-[10px] text-gray-600 font-mono">
                            {isTerminalOneSided ? "one-sided" : isRecoveryStopped ? "stopped" : "counterpart"}
                          </div>
                        </>
                      ) : (
                        <>
                          <div className={`font-mono text-xs font-semibold ${toneForNumber(pnl)}`}>
                            {formatSignedMoney(pnl)}
                          </div>
                          <div className="text-[10px] text-gray-600 font-mono">
                            {isClosed ? "realized" : "locked"} {pct.toFixed(1)}%
                          </div>
                        </>
                      )}
                    </td>
                  </tr>
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function HistoryMetric({
  label,
  value,
  tone = "text-gray-200",
}: {
  label: string;
  value: string;
  tone?: string;
}) {
  return (
    <div className="min-w-0">
      <div className="text-[10px] uppercase tracking-wide text-gray-600">{label}</div>
      <div className={`mt-0.5 font-mono text-sm font-semibold truncate ${tone}`}>{value}</div>
    </div>
  );
}

function calcBotStats(positions: ArbitragePosition[]): BotStats {
  const open = positions.filter((p) => p.status === "open");
  const closed = positions.filter((p) => p.status === "closed");
  const deployed = open.reduce((sum, p) => sum + safeNumber(p.totalCapital), 0);
  const closedCapital = closed.reduce((sum, p) => sum + safeNumber(p.totalCapital), 0);
  const lockedOpen = open.reduce((sum, p) => sum + safeNumber(p.lockedProfit), 0);
  const realized = closed.reduce((sum, p) => sum + safeNumber(p.realizedPnl), 0);
  const wins = closed.filter((p) => safeNumber(p.realizedPnl) > 0).length;

  return {
    openCount: open.length,
    closedCount: closed.length,
    deployed,
    closedCapital,
    lockedOpen,
    realized,
    realizedPct: closedCapital > 0 ? (realized / closedCapital) * 100 : null,
    totalPnl: realized + lockedOpen,
    winRate: closed.length > 0 ? (wins / closed.length) * 100 : null,
  };
}

function tradeTimestamp(pos: ArbitragePosition) {
  const ms = Date.parse(pos.closedAt ?? pos.addedAt);
  return Number.isFinite(ms) ? ms : 0;
}

function recoveryFirstSort(a: ArbitragePosition, b: ArbitragePosition) {
  const aRecovery = recoveryRank(a);
  const bRecovery = recoveryRank(b);
  if (aRecovery !== bRecovery) return bRecovery - aRecovery;
  return tradeTimestamp(b) - tradeTimestamp(a);
}

function newestTradeFirstSort(a: ArbitragePosition, b: ArbitragePosition) {
  const aTime = Date.parse(a.addedAt);
  const bTime = Date.parse(b.addedAt);
  return (Number.isFinite(bTime) ? bTime : 0) - (Number.isFinite(aTime) ? aTime : 0);
}

function recoveryRank(pos: ArbitragePosition) {
  if (pos.recoveryState === "one_sided") return 3;
  if (pos.recoveryState === "recovery_stopped") return 2;
  if (pos.recoveryState === "terminal_one_sided") return 2;
  if (pos.recoveryState === "paired_after_recovery") return 1;
  return 0;
}

function safeNumber(value: unknown) {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

function settlingTitle(settling: SettlingState): string {
  const settled = settling.settledVenue ? venueLabel(settling.settledVenue) : "One venue";
  const waiting = settling.waitingVenue ? venueLabel(settling.waitingVenue) : "the other venue";
  const date = settling.fullResolutionDate ? ` on ${formatDate(settling.fullResolutionDate)}` : "";
  return `${settled} appears resolved; waiting for ${waiting} full resolution${date}. Profit metrics stay unchanged until account balances/realized P&L update.`;
}

function terminalOneSidedSettlingState(pos: ArbitragePosition): SettlingState {
  return {
    settling: pos.recoveryState === "terminal_one_sided",
    settledVenue: pos.terminalMissingVenue ?? pos.missingVenue,
    waitingVenue: pos.terminalFilledVenue ?? pos.filledVenue,
    fullResolutionDate: pos.terminalFullResolutionDate ?? pos.kalshiEndDate ?? pos.polyEndDate,
  };
}

function terminalOneSidedTitle(pos: ArbitragePosition): string {
  const missing = venueLabel(pos.terminalMissingVenue ?? pos.missingVenue ?? "polymarket");
  const filled = venueLabel(pos.terminalFilledVenue ?? pos.filledVenue ?? "kalshi");
  const date = pos.terminalFullResolutionDate ? ` Expected full resolution: ${formatDate(pos.terminalFullResolutionDate)}.` : "";
  return `Recovery stopped because the missing ${missing} leg is no longer tradeable. Waiting for the filled ${filled} one-sided leg to settle/reconcile.${date}`;
}

function recoveryStoppedTitle(pos: ArbitragePosition): string {
  const missing = venueLabel(pos.terminalMissingVenue ?? pos.missingVenue ?? "polymarket");
  const filled = venueLabel(pos.terminalFilledVenue ?? pos.filledVenue ?? "kalshi");
  const reason = pos.recoveryStopReason ? ` Reason: ${pos.recoveryStopReason}.` : "";
  return `Recovery stopped because the missing ${missing} leg is no longer tradeable, but the market has not resolved. Exposure remains on the filled ${filled} leg.${reason}`;
}

function venueLabel(venue: "polymarket" | "kalshi") {
  return venue === "polymarket" ? "Polymarket" : "Kalshi";
}

function formatMoney(value: number) {
  return `$${safeNumber(value).toFixed(2)}`;
}

function formatSignedMoney(value: number) {
  const n = safeNumber(value);
  const sign = n >= 0 ? "+" : "-";
  return `${sign}$${Math.abs(n).toFixed(2)}`;
}

function formatSignedPct(value: number) {
  const n = safeNumber(value);
  const sign = n >= 0 ? "+" : "-";
  return `${sign}${Math.abs(n).toFixed(1)}%`;
}

function toneForNumber(value: number) {
  const n = safeNumber(value);
  if (n > 0.004) return "text-green-400";
  if (n < -0.004) return "text-red-400";
  return "text-gray-300";
}

function formatTradeDate(d: string) {
  try {
    return new Date(d).toLocaleString("en-US", {
      weekday: "short",
      month: "short",
      day: "numeric",
      year: "numeric",
    });
  } catch {
    return d;
  }
}

function formatTradeTime(d: string) {
  try {
    return new Date(d).toLocaleString("en-US", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return d;
  }
}

function formatDateTimeLong(d: string) {
  try {
    return new Date(d).toLocaleString("en-US", { dateStyle: "medium", timeStyle: "medium" });
  } catch {
    return d;
  }
}
/**
 * What you'd net if you sold both legs right now at current bid prices.
 * Closing incurs taker fees on both sides, same formulas as entry.
 */
function calcUnrealizedPnl(
  pos: ArbitragePosition,
  poly: Market,
  kalshi: Market,
  fees: { polyFee: number; kalshiFee: number },
): number {
  const polyBid   = pos.polyAction   === "YES" ? poly.yes_bid   : poly.no_bid;
  const kalshiBid = pos.kalshiAction === "YES" ? kalshi.yes_bid : kalshi.no_bid;
  if (!polyBid || !kalshiBid) return 0;

  // Poly taker fee on sell: 2% of the bid value
  const polyProceeds = pos.contracts * polyBid * (1 - fees.polyFee);
  // Kalshi taker fee on sell: rate × P × (1-P)
  const kalshiProceeds =
    pos.contracts * (kalshiBid - fees.kalshiFee * kalshiBid * (1 - kalshiBid));

  return polyProceeds + kalshiProceeds - pos.totalCapital;
}

function BalancePill({
  label,
  color,
  view,
  loading,
}: {
  label: string;
  color: "green" | "blue";
  view: BalanceView | null;
  loading: boolean;
}) {
  const accent = color === "green" ? "text-green-400" : "text-blue-400";

  if (loading && !view) {
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className={`font-semibold ${accent}`}>{label}</span>
        <span className="text-gray-600 animate-pulse">Loading...</span>
      </div>
    );
  }

  if (!view || view.error) {
    const err = view?.error ?? "-";
    const isAuthErr = err.includes("401") || err.includes("CLOB") || err.includes("auth");
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className={`font-semibold ${accent}`}>{label}</span>
        <span className="text-gray-600 text-[11px] cursor-help" title={isAuthErr ? err : undefined}>
          {isAuthErr ? "CLOB L2 credentials required" : err}
        </span>
      </div>
    );
  }

  return (
    <div className="flex items-center gap-3 text-xs">
      <span className={`font-semibold ${accent} shrink-0`}>{label}</span>
      <div className="flex items-center gap-2">
        <span className="text-gray-400">
          Total <span className="text-gray-200 font-mono">${view.total.toFixed(2)}</span>
        </span>
        <span className="text-gray-700">|</span>
        <span className="text-gray-400">
          Available <span className="text-gray-200 font-mono">${view.available.toFixed(2)}</span>
        </span>
        {view.invested > 0.01 && (
          <>
            <span className="text-gray-700">|</span>
            <span className="text-gray-400">
              Invested{" "}
              <span
                className="text-orange-300 font-mono"
                title="Exchange-reported reserved funds when available; otherwise tracked live open-position capital"
              >
                ${view.invested.toFixed(2)}
              </span>
            </span>
          </>
        )}
      </div>
    </div>
  );
}

function ArbitrolyBalancePill({
  polymarket,
  kalshi,
  stats,
  loading,
}: {
  polymarket: BalanceView | null;
  kalshi: BalanceView | null;
  stats: BotStats;
  loading: boolean;
}) {
  const views = [polymarket, kalshi].filter((view): view is BalanceView => !!view && !view.error && !view.hasNote);
  const total = views.reduce((sum, view) => sum + view.total, 0);
  const available = views.reduce((sum, view) => sum + view.available, 0);
  const invested = views.reduce((sum, view) => sum + view.invested, 0);
  const profitPct = stats.realizedPct ?? 0;

  if (loading && views.length === 0) {
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className="font-semibold text-purple-300">Arbitroly</span>
        <span className="text-gray-600 animate-pulse">Loading...</span>
      </div>
    );
  }

  if (views.length === 0) {
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className="font-semibold text-purple-300">Arbitroly</span>
        <span className="text-gray-600">-</span>
      </div>
    );
  }

  return (
    <div className="flex items-center gap-3 text-xs">
      <span className="font-semibold text-purple-300 shrink-0">Arbitroly</span>
      <div className="flex items-center gap-2">
        <span className="text-gray-400">
          Total <span className="text-gray-200 font-mono">${total.toFixed(2)}</span>
        </span>
        <span className="text-gray-700">|</span>
        <span className="text-gray-400">
          Available <span className="text-gray-200 font-mono">${available.toFixed(2)}</span>
        </span>
        <span className="text-gray-700">|</span>
        <span className="text-gray-400">
          Invested <span className="text-orange-300 font-mono">${invested.toFixed(2)}</span>
        </span>
        <span className="text-gray-700">|</span>
        <span className="text-gray-400">
          Made{" "}
          <span className={`font-mono font-semibold ${toneForNumber(stats.realized)}`}>
            {formatSignedMoney(stats.realized)}
          </span>
        </span>
        <span className={`font-mono font-semibold ${toneForNumber(profitPct)}`}>
          {formatSignedPct(profitPct)}
        </span>
      </div>
    </div>
  );
}

function getBalanceView(balance: Balance | undefined, invested = 0): BalanceView | null {
  if (!balance) return null;
  if (balance.error) {
    return {
      total: 0,
      available: 0,
      invested: 0,
      hasNote: false,
      error: balance.error,
    };
  }

  const rawTotal = balance.total ?? 0;
  const available = balance.available ?? rawTotal;
  const rawReserved = balance.reserved ?? Math.max(0, rawTotal - available);
  const reportsReserved = rawReserved > 0.01 || rawTotal - available > 0.01;
  const trackedInvested = Math.max(0, invested);
  return {
    total: reportsReserved ? rawTotal : rawTotal + trackedInvested,
    available,
    invested: reportsReserved ? rawReserved : trackedInvested,
    hasNote: !!balance.note,
    error: balance.note,
  };
}

function LegacyBalancePill({
  label,
  color,
  balance,
  invested = 0,
  loading,
}: {
  label: string;
  color: "green" | "blue";
  balance?: Balance;
  invested?: number;
  loading: boolean;
}) {
  const accent = color === "green" ? "text-green-400" : "text-blue-400";

  if (loading && !balance) {
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className={`font-semibold ${accent}`}>{label}</span>
        <span className="text-gray-600 animate-pulse">Loading…</span>
      </div>
    );
  }

  if (!balance || balance.error) {
    const err = balance?.error ?? "—";
    const isAuthErr = err.includes("401") || err.includes("CLOB") || err.includes("auth");
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className={`font-semibold ${accent}`}>{label}</span>
        <span
          className="text-gray-600 text-[11px] cursor-help"
          title={isAuthErr ? err : undefined}
        >
          {isAuthErr ? "CLOB L2 credentials required" : err}
        </span>
      </div>
    );
  }

  const rawTotal     = balance.total     ?? 0;
  const available    = balance.available ?? rawTotal;
  const rawReserved  = balance.reserved  ?? Math.max(0, rawTotal - available);
  const reportsReserved = rawReserved > 0.01 || rawTotal - available > 0.01;
  const trackedInvested = Math.max(0, invested);
  const total = reportsReserved ? rawTotal : rawTotal + trackedInvested;
  const reserved = reportsReserved ? rawReserved : trackedInvested;
  const hasNote   = !!balance.note;

  return (
    <div className="flex items-center gap-3 text-xs">
      <span className={`font-semibold ${accent} shrink-0`}>{label}</span>
      <div className="flex items-center gap-2">
        <span className="text-gray-400">
          Total{" "}
          <span
            className={`font-mono ${hasNote ? "text-gray-500" : "text-gray-200"}`}
            title={balance.note}
          >
            ${total.toFixed(2)}
            {hasNote && <span className="ml-1 text-gray-600 text-[10px]" title={balance.note}>ⓘ</span>}
          </span>
        </span>
        {!hasNote && (
          <>
            <span className="text-gray-700">·</span>
            <span className="text-gray-400">
              Available <span className="text-gray-200 font-mono">${available.toFixed(2)}</span>
            </span>
            {reserved > 0.01 && (
              <>
                <span className="text-gray-700">·</span>
                <span className="text-gray-400">
                  Invested{" "}
                  <span
                    className="text-orange-300 font-mono"
                    title={reportsReserved ? "Exchange-reported reserved/invested funds" : "Tracked live open-position capital"}
                  >
                    ${reserved.toFixed(2)}
                  </span>
                </span>
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}

void LegacyBalancePill;

function fmtCent(v: number) {
  return `${Math.round(v * 100)}¢`;
}

function formatDate(d: string) {
  try {
    return new Date(d).toLocaleDateString("en-US", {
      month: "short",
      day: "numeric",
      year: "numeric",
    });
  } catch {
    return d;
  }
}

import { useState } from "react";
import type { ProposedMarketPair, ProposedMarketsStatus } from "../types";

interface ProposedMarketsPanelProps {
  proposals: ProposedMarketPair[];
  status: ProposedMarketsStatus | null;
  loading: boolean;
  error: string | null;
  whitelistedPairIds: Set<string>;
  onScan: () => Promise<void>;
  onWhitelist: (proposal: ProposedMarketPair) => Promise<void> | void;
}

export function ProposedMarketsPanel({
  proposals,
  status,
  loading,
  error,
  whitelistedPairIds,
  onScan,
  onWhitelist,
}: ProposedMarketsPanelProps) {
  const [scanPending, setScanPending] = useState(false);

  async function handleScan() {
    setScanPending(true);
    try {
      await onScan();
    } finally {
      setScanPending(false);
    }
  }

  return (
    <section className="rounded-lg border border-cyan-800/70 bg-gray-900 overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-cyan-900/60 bg-cyan-950/20 px-4 py-3">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="font-semibold tracking-wide text-cyan-300">PROPOSED MARKETS</h2>
            <span className="rounded-full bg-cyan-950 px-2 py-0.5 text-xs text-cyan-300">
              {proposals.length} verified
            </span>
          </div>
          <p className="mt-1 text-xs text-gray-500">
            Only pairs that completed independent backend rule verification are shown.
          </p>
        </div>
        <button
          type="button"
          disabled={scanPending || status?.scanning}
          onClick={() => void handleScan()}
          className="rounded border border-cyan-700 px-3 py-1.5 text-xs font-medium text-cyan-200 hover:bg-cyan-950 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {scanPending || status?.scanning ? "Processing rules…" : "Run verification scan"}
        </button>
      </div>

      {error && <div className="border-b border-red-900 bg-red-950/30 px-4 py-2 text-sm text-red-300">{error}</div>}

      {loading ? (
        <div className="px-4 py-8 text-center text-sm text-gray-500">Loading verified proposals…</div>
      ) : proposals.length === 0 ? (
        <div className="px-4 py-7 text-center">
          <p className="text-sm text-gray-400">No pair has cleared the precision threshold yet.</p>
          <p className="mt-1 text-xs text-gray-600">
            Accepted ≥ {Math.round((status?.minimumConfidence ?? 0.97) * 100)}% · {status?.counts?.rejected ?? 0} rejected · {status?.counts?.analyzing ?? 0} processing
          </p>
        </div>
      ) : (
        <div className="divide-y divide-gray-800">
          {proposals.map((proposal) => {
            const whitelisted = whitelistedPairIds.has(proposal.pairKey);
            return (
              <article key={proposal.pairKey} className="grid gap-3 px-4 py-3 lg:grid-cols-[1fr_auto_1fr_auto] lg:items-center">
                <div className="min-w-0">
                  <div className="text-[10px] font-semibold uppercase tracking-wider text-blue-400">Polymarket</div>
                  <div className="truncate text-sm text-gray-100" title={proposal.polyTitle}>{proposal.polyTitle}</div>
                </div>
                <div className="text-center text-xs text-cyan-400">
                  {proposal.yesMapping === "kalshi_no" ? "YES ↔ NO" : "YES ↔ YES"}
                </div>
                <div className="min-w-0">
                  <div className="text-[10px] font-semibold uppercase tracking-wider text-green-400">Kalshi</div>
                  <div className="truncate text-sm text-gray-100" title={proposal.kalshiTitle}>{proposal.kalshiTitle}</div>
                  <div className="mt-1 text-xs text-gray-500" title={proposal.settlementAnalysis}>{proposal.summary}</div>
                </div>
                <div className="flex items-center justify-end gap-3">
                  <span className="font-mono text-sm text-cyan-300">{(proposal.confidence * 100).toFixed(1)}%</span>
                  <button
                    type="button"
                    disabled={whitelisted}
                    onClick={() => void onWhitelist(proposal)}
                    className="rounded bg-cyan-700 px-3 py-1.5 text-xs font-semibold text-white hover:bg-cyan-600 disabled:bg-gray-700 disabled:text-gray-400"
                  >
                    {whitelisted ? "Whitelisted" : "Whitelist"}
                  </button>
                </div>
              </article>
            );
          })}
        </div>
      )}

      <div className="border-t border-gray-800 px-4 py-2 text-[11px] text-gray-600">
        {status?.lastScanAt ? `Last backend scan ${new Date(status.lastScanAt).toLocaleString()}` : "Waiting for the first completed backend scan"}
      </div>
    </section>
  );
}

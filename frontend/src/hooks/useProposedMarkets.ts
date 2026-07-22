import { useCallback, useEffect, useState } from "react";
import type { ProposedMarketPair, ProposedMarketsStatus } from "../types";

export function useProposedMarkets() {
  const [proposals, setProposals] = useState<ProposedMarketPair[]>([]);
  const [status, setStatus] = useState<ProposedMarketsStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      const response = await fetch("/api/proposed-markets");
      const data = await response.json().catch(() => null);
      if (!response.ok) throw new Error(data?.detail || "Could not load proposed markets");
      setProposals(Array.isArray(data?.proposals) ? data.proposals : []);
      setStatus(data?.status ?? null);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load proposed markets");
    } finally {
      setLoading(false);
    }
  }, []);

  const scan = useCallback(async () => {
    setError(null);
    const response = await fetch("/api/proposed-markets/scan", { method: "POST" });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      const message = data?.detail || "Proposed-market scan failed";
      setError(message);
      throw new Error(message);
    }
    await refresh();
  }, [refresh]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 30_000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  return { proposals, status, loading, error, refresh, scan };
}

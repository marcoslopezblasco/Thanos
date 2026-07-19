import { useState, useCallback } from "react";
import type { Market, MarketFilters } from "../types";

interface UseMarketsReturn {
  polymarkets: Market[];
  kalshiMarkets: Market[];
  loading: boolean;
  error: string | null;
  warning: string | null;
  lastRefreshed: Date | null;
  fromCache: { poly: boolean; kalshi: boolean };
  refresh: (filters: MarketFilters, forceRefresh?: boolean) => Promise<void>;
}

interface MarketsResponse {
  markets: Market[];
  from_cache: boolean;
  warning?: string;
}

type VenueResult =
  | { ok: true; data: MarketsResponse }
  | { ok: false; error: string };

function buildQueryParams(filters: MarketFilters, forceRefresh: boolean): string {
  const params = new URLSearchParams();
  if (filters.endDateMin) params.set("end_date_min", filters.endDateMin);
  if (filters.endDateMax) params.set("end_date_max", filters.endDateMax);
  if (filters.volumeMin > 0) params.set("volume_min", String(filters.volumeMin));
  if (filters.liquidityMin > 0) params.set("liquidity_min", String(filters.liquidityMin));
  if (forceRefresh) params.set("force_refresh", "true");
  return params.toString();
}

async function readApiError(response: Response, label: string): Promise<string> {
  let detail = `${response.status}`;

  try {
    const body = await response.json();
    if (typeof body?.detail === "string") {
      detail = body.detail;
    } else if (typeof body?.detail?.message === "string") {
      detail = body.detail.message;
    }
  } catch {
    // Keep the HTTP status fallback when the response is not JSON.
  }

  if (detail === `${response.status}` && response.status === 504) {
    detail = "request timed out before both venue catalogs returned clean data (HTTP 504). Try Refresh again.";
  }

  return `${label} API error: ${detail}`;
}

async function fetchVenue(url: string, label: string): Promise<VenueResult> {
  try {
    const response = await fetch(url);
    if (!response.ok) {
      return { ok: false, error: await readApiError(response, label) };
    }
    return { ok: true, data: (await response.json()) as MarketsResponse };
  } catch (err) {
    const message = err instanceof Error ? err.message : "request failed";
    return { ok: false, error: `${label} API error: ${message}` };
  }
}

async function waitForCatalogRefresh(timeoutMs = 120_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  await new Promise((resolve) => window.setTimeout(resolve, 250));
  while (Date.now() < deadline) {
    const response = await fetch("/api/markets/catalog/status");
    if (!response.ok) return;
    const status = await response.json();
    const venues = status?.venues ?? {};
    if (venues.polymarket?.running !== true && venues.kalshi?.running !== true) return;
    await new Promise((resolve) => window.setTimeout(resolve, 1000));
  }
  throw new Error("Exhaustive market catalog refresh timed out after 120 seconds");
}

export function useMarkets(): UseMarketsReturn {
  const [polymarkets, setPolymarkets] = useState<Market[]>([]);
  const [kalshiMarkets, setKalshiMarkets] = useState<Market[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warning, setWarning] = useState<string | null>(null);
  const [lastRefreshed, setLastRefreshed] = useState<Date | null>(null);
  const [fromCache, setFromCache] = useState({ poly: false, kalshi: false });

  const refresh = useCallback(async (filters: MarketFilters, forceRefresh = false) => {
    setLoading(true);
    setError(null);
    setWarning(null);

    try {
      let qs = buildQueryParams(filters, forceRefresh);
      let [polyResult, kalshiResult] = await Promise.all([
        fetchVenue(`/api/markets/polymarket?${qs}`, "Polymarket"),
        fetchVenue(`/api/markets/kalshi?${qs}`, "Kalshi"),
      ]);
      if (forceRefresh) {
        await waitForCatalogRefresh();
        qs = buildQueryParams(filters, false);
        [polyResult, kalshiResult] = await Promise.all([
          fetchVenue(`/api/markets/polymarket?${qs}`, "Polymarket"),
          fetchVenue(`/api/markets/kalshi?${qs}`, "Kalshi"),
        ]);
      }

      const failedReads = [
        polyResult.ok ? null : polyResult.error,
        kalshiResult.ok ? null : kalshiResult.error,
      ].filter(Boolean);
      if (failedReads.length > 0) {
        if (!polyResult.ok && !kalshiResult.ok) {
          throw new Error(`Market refresh failed; no results shown. ${failedReads.join(" ")}`);
        }
      }

      const polyData = polyResult.ok ? polyResult.data : { markets: [], from_cache: false };
      const kalshiData = kalshiResult.ok ? kalshiResult.data : { markets: [], from_cache: false };

      setPolymarkets(polyData.markets);
      setKalshiMarkets(kalshiData.markets);
      setFromCache({ poly: polyData.from_cache, kalshi: kalshiData.from_cache });
      setWarning([polyData.warning, kalshiData.warning, ...failedReads].filter(Boolean).join(" ") || null);
      setLastRefreshed(new Date());
    } catch (err) {
      const message = err instanceof Error ? err.message : "Unknown error";
      setPolymarkets([]);
      setKalshiMarkets([]);
      setFromCache({ poly: false, kalshi: false });
      setLastRefreshed(null);
      setError(message);
    } finally {
      setLoading(false);
    }
  }, []);

  return { polymarkets, kalshiMarkets, loading, error, warning, lastRefreshed, fromCache, refresh };
}

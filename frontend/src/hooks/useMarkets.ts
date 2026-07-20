import { useState, useCallback, useEffect, useRef } from "react";
import type { Market, MarketFilters } from "../types";

interface UseMarketsReturn {
  polymarkets: Market[];
  kalshiMarkets: Market[];
  loading: boolean;
  error: string | null;
  warning: string | null;
  lastRefreshed: Date | null;
  fromCache: { poly: boolean; kalshi: boolean };
  catalogStatus: CatalogStatus | null;
  refresh: (filters: MarketFilters, forceRefresh?: boolean) => Promise<void>;
}

interface MarketsResponse {
  markets: Market[];
  from_cache: boolean;
  warning?: string;
  catalog?: CatalogVenueStatus;
}

interface CatalogVenueStatus {
  running?: boolean;
  complete?: boolean;
  pages?: number;
  count?: number;
  storedCount?: number;
  finishedAt?: string;
  error?: string | null;
}

interface CatalogStatus {
  venues: { polymarket?: CatalogVenueStatus; kalshi?: CatalogVenueStatus };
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

export function useMarkets(): UseMarketsReturn {
  const [polymarkets, setPolymarkets] = useState<Market[]>([]);
  const [kalshiMarkets, setKalshiMarkets] = useState<Market[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warning, setWarning] = useState<string | null>(null);
  const [lastRefreshed, setLastRefreshed] = useState<Date | null>(null);
  const [fromCache, setFromCache] = useState({ poly: false, kalshi: false });
  const [catalogStatus, setCatalogStatus] = useState<CatalogStatus | null>(null);
  const latestFilters = useRef<MarketFilters | null>(null);

  const refresh = useCallback(async (filters: MarketFilters, forceRefresh = false) => {
    latestFilters.current = filters;
    setLoading(true);
    setError(null);
    setWarning(null);

    try {
      const qs = buildQueryParams(filters, forceRefresh);
      const [polyResult, kalshiResult] = await Promise.all([
        fetchVenue(`/api/markets/polymarket?${qs}`, "Polymarket"),
        fetchVenue(`/api/markets/kalshi?${qs}`, "Kalshi"),
      ]);
      const failedReads = [
        polyResult.ok ? null : polyResult.error,
        kalshiResult.ok ? null : kalshiResult.error,
      ].filter(Boolean);
      if (failedReads.length > 0) {
        if (!polyResult.ok && !kalshiResult.ok) {
          throw new Error(`Market refresh failed; no results shown. ${failedReads.join(" ")}`);
        }
      }

      const polyData: MarketsResponse = polyResult.ok ? polyResult.data : { markets: [], from_cache: false };
      const kalshiData: MarketsResponse = kalshiResult.ok ? kalshiResult.data : { markets: [], from_cache: false };

      setPolymarkets(polyData.markets);
      setKalshiMarkets(kalshiData.markets);
      setFromCache({ poly: polyData.from_cache, kalshi: kalshiData.from_cache });
      setCatalogStatus({ venues: { polymarket: polyData.catalog, kalshi: kalshiData.catalog } });
      const updateMessage = forceRefresh
        ? "Catalog update started; showing the latest complete local snapshot."
        : null;
      setWarning([updateMessage, polyData.warning, kalshiData.warning, ...failedReads].filter(Boolean).join(" ") || null);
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

  useEffect(() => {
    const venues = catalogStatus?.venues;
    if (venues?.polymarket?.running !== true && venues?.kalshi?.running !== true) return;
    const timer = window.setInterval(async () => {
      try {
        const response = await fetch("/api/markets/catalog/status");
        if (!response.ok) return;
        const status = (await response.json()) as CatalogStatus;
        setCatalogStatus(status);
        const currentVenues = status.venues ?? {};
        if (currentVenues.polymarket?.running !== true && currentVenues.kalshi?.running !== true) {
          window.clearInterval(timer);
          if (latestFilters.current) void refresh(latestFilters.current, false);
        }
      } catch {
        // Keep the last complete snapshot visible during transient status failures.
      }
    }, 2000);
    return () => window.clearInterval(timer);
  }, [catalogStatus?.venues?.polymarket?.running, catalogStatus?.venues?.kalshi?.running, refresh]);

  return { polymarkets, kalshiMarkets, loading, error, warning, lastRefreshed, fromCache, catalogStatus, refresh };
}

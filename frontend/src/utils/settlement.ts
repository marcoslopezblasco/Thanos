import type { Market } from "../types";

export type SettlementVenue = "polymarket" | "kalshi";
export type TerminalOutcome = "YES" | "NO";

export interface SettlingState {
  settling: boolean;
  settledVenue?: SettlementVenue;
  waitingVenue?: SettlementVenue;
  fullResolutionDate?: string;
  basis?: "price" | "date";
}

const TERMINAL_BID = 0.985;
const DAY_MS = 86_400_000;

export function getSettlingState(
  poly?: Market,
  kalshi?: Market,
  fallbackPolyEndDate = "",
  fallbackKalshiEndDate = "",
  _now = new Date(),
): SettlingState {
  const polyEndDate = poly?.end_date || fallbackPolyEndDate;
  const kalshiEndDate = kalshi?.end_date || fallbackKalshiEndDate;
  const polyOutcome = hasMarketClosed(poly, fallbackPolyEndDate, _now) ? terminalOutcome(poly) : null;
  const kalshiOutcome = hasMarketClosed(kalshi, fallbackKalshiEndDate, _now) ? terminalOutcome(kalshi) : null;

  if (polyOutcome && !kalshiOutcome) {
    return {
      settling: true,
      settledVenue: "polymarket",
      waitingVenue: "kalshi",
      fullResolutionDate: kalshiEndDate || latestDate(polyEndDate, kalshiEndDate),
      basis: "price",
    };
  }

  if (kalshiOutcome && !polyOutcome) {
    return {
      settling: true,
      settledVenue: "kalshi",
      waitingVenue: "polymarket",
      fullResolutionDate: polyEndDate || latestDate(polyEndDate, kalshiEndDate),
      basis: "price",
    };
  }

  return { settling: false };
}

export function terminalOutcome(market?: Market): TerminalOutcome | null {
  if (!market) return null;
  const yesBid = finitePrice(market.yes_bid);
  const noBid = finitePrice(market.no_bid);
  if (yesBid >= TERMINAL_BID && noBid < TERMINAL_BID) return "YES";
  if (noBid >= TERMINAL_BID && yesBid < TERMINAL_BID) return "NO";
  return null;
}

export function hasMarketClosed(
  market?: Market,
  fallbackEndDate = "",
  now = new Date(),
): boolean {
  const closeBoundary = marketCloseBoundary(market?.end_date || fallbackEndDate);
  return closeBoundary !== null && closeBoundary <= now.getTime();
}

function finitePrice(value: unknown): number {
  const price = Number(value);
  return Number.isFinite(price) ? price : 0;
}

function marketCloseBoundary(value: string): number | null {
  const raw = value.trim();
  if (!raw) return null;

  const parsed = Date.parse(raw);
  if (!Number.isFinite(parsed)) return null;

  if (isDateOnly(raw) || isMidnightOnly(raw)) {
    return parsed + DAY_MS - 1;
  }
  return parsed;
}

function isDateOnly(value: string): boolean {
  return /^\d{4}-\d{2}-\d{2}$/.test(value);
}

function isMidnightOnly(value: string): boolean {
  return /[t\s]00:00(?::00(?:\.000)?)?(?:z|[+-]\d{2}:?\d{2})?$/i.test(value);
}

function latestDate(a: string, b: string): string {
  const aMs = Date.parse(a);
  const bMs = Date.parse(b);
  if (!Number.isFinite(aMs)) return b;
  if (!Number.isFinite(bMs)) return a;
  return aMs >= bMs ? a : b;
}

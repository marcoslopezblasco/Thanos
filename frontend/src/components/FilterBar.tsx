import { useEffect, useMemo, useRef, useState } from "react";
import type { MarketFilters } from "../types";

interface FilterBarProps {
  filters: MarketFilters;
  onFiltersChange: (filters: MarketFilters) => void;
  searchQuery: string;
  onSearchChange: (query: string) => void;
  suggestedMatchingEnabled: boolean;
  onSuggestedMatchingEnabledChange: (enabled: boolean) => void;
  allowMultiplePairs: boolean;
  onAllowMultiplePairsChange: (enabled: boolean) => void;
  hiddenWhitelistedMarketCount: number;
  onRefresh: (forceRefresh?: boolean) => void;
  loading: boolean;
  lastRefreshed: Date | null;
  fromCache: { poly: boolean; kalshi: boolean };
  catalogStatus: {
    venues: Record<string, { running?: boolean; pages?: number; count?: number; storedCount?: number; finishedAt?: string; error?: string | null } | undefined>;
  } | null;
}

export function FilterBar({
  filters,
  onFiltersChange,
  searchQuery,
  onSearchChange,
  suggestedMatchingEnabled,
  onSuggestedMatchingEnabledChange,
  allowMultiplePairs,
  onAllowMultiplePairsChange,
  hiddenWhitelistedMarketCount,
  onRefresh,
  loading,
  lastRefreshed,
  fromCache,
  catalogStatus,
}: FilterBarProps) {
  function updateFilter<K extends keyof MarketFilters>(key: K, value: MarketFilters[K]) {
    onFiltersChange({ ...filters, [key]: value });
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-3 flex-wrap">
        <div className="flex-1 min-w-[200px]">
          <input
            type="text"
            placeholder="Search markets by title..."
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
            className="w-full px-4 py-2 bg-gray-800 border border-gray-700 rounded-lg text-gray-100 placeholder-gray-500 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
          />
        </div>
        <label className="inline-flex items-center gap-2 text-sm text-gray-300 select-none">
          <input
            type="checkbox"
            checked={suggestedMatchingEnabled}
            onChange={(e) => onSuggestedMatchingEnabledChange(e.target.checked)}
            className="h-4 w-4 rounded border-gray-600 bg-gray-800 text-blue-500 focus:ring-blue-500"
          />
          Suggested matching
        </label>
        <label
          className="inline-flex items-center gap-2 text-sm text-gray-300 select-none"
          title="Allow markets that are already in a whitelisted pair to remain visible for additional analog pairs"
        >
          <input
            type="checkbox"
            checked={allowMultiplePairs}
            onChange={(e) => onAllowMultiplePairsChange(e.target.checked)}
            className="h-4 w-4 rounded border-gray-600 bg-gray-800 text-blue-500 focus:ring-blue-500"
          />
          Allow multiple pairs
          {!allowMultiplePairs && hiddenWhitelistedMarketCount > 0 && (
            <span className="rounded bg-gray-800 px-1.5 py-0.5 text-[10px] font-semibold text-gray-500">
              {hiddenWhitelistedMarketCount} hidden
            </span>
          )}
        </label>
        <button
          onClick={() => onRefresh(false)}
          disabled={loading}
          className="px-5 py-2 bg-blue-600 hover:bg-blue-500 disabled:bg-gray-700 disabled:text-gray-500 text-white font-medium rounded-lg transition-colors flex items-center gap-2"
          title="Search the locally stored exhaustive market catalogs"
        >
          {loading ? (
            <>
              <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24">
                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none" />
                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
              </svg>
              Loading...
            </>
          ) : (
            "Refresh"
          )}
        </button>
        <button
          onClick={() => onRefresh(true)}
          disabled={loading}
          className="px-4 py-2 bg-gray-700 hover:bg-gray-600 disabled:bg-gray-800 disabled:text-gray-600 text-gray-300 text-sm rounded-lg transition-colors"
          title="Run a new exhaustive catalog crawl before showing results"
        >
          Force Refresh
        </button>
      </div>

      <div className="flex items-center gap-4 flex-wrap text-sm">
        <div className="flex items-center gap-2">
          <label className="text-gray-400 whitespace-nowrap">Closes after:</label>
          <DateFilterInput
            value={filters.endDateMin}
            onChange={(value) => updateFilter("endDateMin", value)}
            placeholder="Any date"
          />
        </div>
        <div className="flex items-center gap-2">
          <label className="text-gray-400 whitespace-nowrap">Closes before:</label>
          <DateFilterInput
            value={filters.endDateMax}
            onChange={(value) => updateFilter("endDateMax", value)}
            placeholder="Any date"
          />
        </div>
        <div className="flex items-center gap-2">
          <label className="text-gray-400 whitespace-nowrap">Min volume ($):</label>
          <input
            type="number"
            min="0"
            step="1000"
            value={filters.volumeMin || ""}
            onChange={(e) => updateFilter("volumeMin", Number(e.target.value) || 0)}
            placeholder="0"
            className="w-28 px-3 py-1.5 bg-gray-800 border border-gray-700 rounded text-gray-100 focus:outline-none focus:ring-1 focus:ring-blue-500"
          />
        </div>
        <div className="flex items-center gap-2">
          <label className="text-gray-400 whitespace-nowrap">Min liquidity ($):</label>
          <input
            type="number"
            min="0"
            step="100"
            value={filters.liquidityMin || ""}
            onChange={(e) => updateFilter("liquidityMin", Number(e.target.value) || 0)}
            placeholder="0"
            className="w-28 px-3 py-1.5 bg-gray-800 border border-gray-700 rounded text-gray-100 focus:outline-none focus:ring-1 focus:ring-blue-500"
          />
        </div>
      </div>

      {lastRefreshed && (
        <div className="flex items-center gap-4 text-xs text-gray-500">
          <span>Last refreshed: {lastRefreshed.toLocaleTimeString()}</span>
          {(fromCache.poly || fromCache.kalshi) && (
            <span className="text-yellow-600">
              (served from local catalog{fromCache.poly && fromCache.kalshi ? " - both" : fromCache.poly ? " - Poly" : " - Kalshi"})
            </span>
          )}
        </div>
      )}
      {catalogStatus && (
        <div className="flex items-center gap-4 text-xs text-gray-500">
          {(["polymarket", "kalshi"] as const).map((venue) => {
            const status = catalogStatus.venues[venue];
            if (!status) return null;
            const label = venue === "polymarket" ? "Polymarket" : "Kalshi";
            return (
              <span key={venue} className={status.error ? "text-red-400" : status.running ? "text-blue-400" : "text-gray-500"}>
                {label}: {status.running
                  ? `updating · ${status.pages ?? 0} pages · ${status.count ?? 0} markets`
                  : status.error
                    ? `update failed · ${status.storedCount ?? 0} stored`
                    : `${status.storedCount ?? 0} stored`}
              </span>
            );
          })}
        </div>
      )}
    </div>
  );
}

function DateFilterInput({
  value,
  onChange,
  placeholder,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
}) {
  const [open, setOpen] = useState(false);
  const selectedDate = parseDateValue(value);
  const [viewDate, setViewDate] = useState<Date>(selectedDate ?? startOfMonth(new Date()));
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (selectedDate) setViewDate(startOfMonth(selectedDate));
  }, [value]);

  useEffect(() => {
    if (!open) return;

    function handlePointerDown(event: MouseEvent) {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    }

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") setOpen(false);
    }

    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [open]);

  const days = useMemo(() => calendarDays(viewDate), [viewDate]);
  const monthLabel = viewDate.toLocaleDateString(undefined, { month: "long", year: "numeric" });

  function selectDate(date: Date) {
    onChange(formatDateValue(date));
    setOpen(false);
  }

  function shiftMonth(delta: number) {
    setViewDate((date) => new Date(date.getFullYear(), date.getMonth() + delta, 1));
  }

  return (
    <div ref={rootRef} className="relative">
      <button
        type="button"
        onClick={() => setOpen((next) => !next)}
        className="flex h-[34px] w-[142px] items-center justify-between gap-2 rounded border border-gray-700 bg-gray-800 px-3 text-left font-mono text-sm text-gray-100 transition-colors hover:border-gray-600 hover:bg-gray-700 focus:outline-none focus:ring-1 focus:ring-blue-500"
      >
        <span className={value ? "text-gray-100" : "text-gray-500"}>
          {selectedDate ? formatDisplayDate(selectedDate) : placeholder}
        </span>
        <span className="grid h-4 w-4 place-items-center rounded border border-gray-600 text-[10px] text-gray-400">
          <span className="h-1.5 w-1.5 rounded-sm border border-current border-t-2" />
        </span>
      </button>

      {open && (
        <div className="absolute left-0 top-full z-50 mt-2 w-64 rounded-lg border border-gray-700 bg-gray-950 p-3 shadow-2xl shadow-black/40">
          <div className="mb-3 flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => shiftMonth(-1)}
              className="grid h-7 w-7 place-items-center rounded border border-gray-800 text-gray-400 transition-colors hover:border-gray-600 hover:bg-gray-800 hover:text-gray-100"
              title="Previous month"
            >
              &lt;
            </button>
            <div className="min-w-0 flex-1 text-center text-sm font-semibold text-gray-100">
              {monthLabel}
            </div>
            <button
              type="button"
              onClick={() => shiftMonth(1)}
              className="grid h-7 w-7 place-items-center rounded border border-gray-800 text-gray-400 transition-colors hover:border-gray-600 hover:bg-gray-800 hover:text-gray-100"
              title="Next month"
            >
              &gt;
            </button>
          </div>

          <div className="mb-1 grid grid-cols-7 gap-1 text-center text-[10px] font-semibold uppercase tracking-wide text-gray-500">
            {["M", "T", "W", "T", "F", "S", "S"].map((day, index) => (
              <div key={`${day}-${index}`} className="py-1">
                {day}
              </div>
            ))}
          </div>

          <div className="grid grid-cols-7 gap-1">
            {days.map((day) => {
              const inMonth = day.getMonth() === viewDate.getMonth();
              const selected = selectedDate ? isSameDate(day, selectedDate) : false;
              const today = isSameDate(day, new Date());
              return (
                <button
                  key={formatDateValue(day)}
                  type="button"
                  onClick={() => selectDate(day)}
                  className={`grid h-7 place-items-center rounded text-xs font-mono transition-colors ${
                    selected
                      ? "bg-blue-600 text-white shadow shadow-blue-950/60"
                      : today
                        ? "border border-blue-700 bg-blue-950/40 text-blue-200 hover:bg-blue-900/50"
                        : inMonth
                          ? "text-gray-200 hover:bg-gray-800"
                          : "text-gray-600 hover:bg-gray-900 hover:text-gray-400"
                  }`}
                >
                  {day.getDate()}
                </button>
              );
            })}
          </div>

          <div className="mt-3 flex items-center justify-between border-t border-gray-800 pt-3">
            <button
              type="button"
              onClick={() => {
                onChange("");
                setOpen(false);
              }}
              className="rounded px-2 py-1 text-xs text-gray-500 transition-colors hover:bg-gray-800 hover:text-gray-200"
            >
              Clear
            </button>
            <button
              type="button"
              onClick={() => selectDate(new Date())}
              className="rounded px-2 py-1 text-xs font-semibold text-blue-300 transition-colors hover:bg-blue-950/50 hover:text-blue-100"
            >
              Today
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function calendarDays(viewDate: Date): Date[] {
  const monthStart = startOfMonth(viewDate);
  const dayOffset = (monthStart.getDay() + 6) % 7;
  const gridStart = new Date(monthStart);
  gridStart.setDate(monthStart.getDate() - dayOffset);

  return Array.from({ length: 42 }, (_, index) => {
    const day = new Date(gridStart);
    day.setDate(gridStart.getDate() + index);
    return day;
  });
}

function startOfMonth(date: Date): Date {
  return new Date(date.getFullYear(), date.getMonth(), 1);
}

function parseDateValue(value: string): Date | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return null;
  const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  return Number.isNaN(date.getTime()) ? null : date;
}

function formatDateValue(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function formatDisplayDate(date: Date): string {
  const day = String(date.getDate()).padStart(2, "0");
  const month = String(date.getMonth() + 1).padStart(2, "0");
  return `${day}/${month}/${date.getFullYear()}`;
}

function isSameDate(a: Date, b: Date): boolean {
  return (
    a.getFullYear() === b.getFullYear()
    && a.getMonth() === b.getMonth()
    && a.getDate() === b.getDate()
  );
}

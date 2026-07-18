import { startTransition, useCallback, useEffect, useState } from "react";
import type { WhitelistedPair } from "../types";

const LEGACY_STORAGE_KEY = "thanos-whitelisted-pairs";
const MIGRATED_KEY = "arbitroly-whitelisted-pairs:migrated";
const LEGACY_MIGRATED_KEY = "thanos-whitelisted-pairs:migrated";

function readLegacyPairs(): WhitelistedPair[] {
  try {
    const raw = localStorage.getItem(LEGACY_STORAGE_KEY);
    return raw ? JSON.parse(raw) : [];
  } catch {
    return [];
  }
}

export function useWhitelistedPairs() {
  const [pairs, setPairs] = useState<WhitelistedPair[]>([]);

  const commitPairs = useCallback((nextPairs: WhitelistedPair[]) => {
    startTransition(() => setPairs(nextPairs));
  }, []);

  const refresh = useCallback(async () => {
    const res = await fetch("/api/whitelist");
    if (!res.ok) return;
    const data = await res.json();
    commitPairs(data.pairs ?? []);
  }, [commitPairs]);

  useEffect(() => {
    async function load() {
      if (localStorage.getItem(MIGRATED_KEY) !== "true" && localStorage.getItem(LEGACY_MIGRATED_KEY) !== "true") {
        const legacy = readLegacyPairs();
        if (legacy.length > 0) {
          await fetch("/api/whitelist/import", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ pairs: legacy }),
          }).catch(() => undefined);
        }
        localStorage.setItem(MIGRATED_KEY, "true");
      }
      await refresh();
    }
    void load();
  }, [refresh]);

  const addPair = useCallback(
    async (
      poly: { id: string; title: string },
      kalshi: { id: string; title: string },
      yesMapping: WhitelistedPair["yesMapping"] = "kalshi_yes",
    ) => {
      const pair: WhitelistedPair = {
        id: `${poly.id}::${kalshi.id}`,
        polyId: poly.id,
        polyTitle: poly.title,
        kalshiId: kalshi.id,
        kalshiTitle: kalshi.title,
        yesMapping: yesMapping === "kalshi_no" ? "kalshi_no" : "kalshi_yes",
        addedAt: new Date().toISOString(),
      };
      const res = await fetch("/api/whitelist", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(pair),
      });
      if (res.ok) {
        const data = await res.json();
        commitPairs(data.pairs ?? []);
      }
    },
    [commitPairs],
  );

  const removePair = useCallback(async (pairId: string) => {
    const res = await fetch(`/api/whitelist/${encodeURIComponent(pairId)}`, { method: "DELETE" });
    if (res.ok) {
      const data = await res.json();
      commitPairs(data.pairs ?? []);
    }
  }, [commitPairs]);

  const removePairs = useCallback(async (pairIds: string[]) => {
    if (pairIds.length === 0) return;
    const res = await fetch("/api/whitelist/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids: pairIds }),
    });
    if (res.ok) {
      const data = await res.json();
      commitPairs(data.pairs ?? []);
      return;
    }

    for (const pairId of pairIds) {
      await fetch(`/api/whitelist/${encodeURIComponent(pairId)}`, { method: "DELETE" }).catch(() => undefined);
    }
    await refresh();
  }, [commitPairs, refresh]);

  return { pairs, addPair, removePair, removePairs, refresh };
}

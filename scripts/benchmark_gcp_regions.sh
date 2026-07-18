#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-project-61172bd5-e690-48f3-86f}"
GCLOUD_BIN="${GCLOUD_BIN:-gcloud}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
RESULTS_FILE="${RESULTS_FILE:-region-benchmark-$(date -u +%Y%m%dT%H%M%SZ).csv}"
INSTANCE_NAME="arbitroly-region-probe"
CURRENT_ZONE=""

cleanup() {
  if [ -n "$CURRENT_ZONE" ]; then
    "$GCLOUD_BIN" compute instances delete "$INSTANCE_NAME" \
      --project="$PROJECT_ID" --zone="$CURRENT_ZONE" --quiet >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

printf '%s\n' 'region,zone,ip,blocked,country,subregion,poly_ttfb_median_ms,kalshi_ttfb_median_ms,status' > "$RESULTS_FILE"

ZONES=()
while IFS= read -r zone; do
  ZONES+=("$zone")
done < <(
  { "$GCLOUD_BIN" compute machine-types list \
      --project="$PROJECT_ID" \
      --filter='name=e2-micro' \
      --format='value(zone)' || true; } |
  awk '
    {
      zone=$0
      region=zone
      sub(/-[a-z]$/, "", region)
      if (!seen[region]++) print zone
    }
  ' | sort
)

echo "Benchmarking ${#ZONES[@]} GCP regions; results: $RESULTS_FILE"

for zone in "${ZONES[@]}"; do
  region="${zone%-?}"
  CURRENT_ZONE="$zone"
  echo "[$region] creating probe in $zone"

  "$GCLOUD_BIN" compute instances create "$INSTANCE_NAME" \
      --project="$PROJECT_ID" \
      --zone="$zone" \
      --machine-type=e2-micro \
      --image-family=debian-12 \
      --image-project=debian-cloud \
      --boot-disk-size=10GB \
      --boot-disk-type=pd-standard \
      --labels=purpose=latency-geoblock-probe \
      --quiet >/dev/null 2>&1 || true

  if ! "$GCLOUD_BIN" compute instances describe "$INSTANCE_NAME" \
      --project="$PROJECT_ID" --zone="$zone" --format='value(name)' \
      >/dev/null 2>&1; then
    printf '%s\n' "$region,$zone,,,,,,,create_failed" >> "$RESULTS_FILE"
    CURRENT_ZONE=""
    continue
  fi

  probe_output=""
  for attempt in $(seq 1 12); do
    probe_output=$("$GCLOUD_BIN" compute ssh "$INSTANCE_NAME" \
        --project="$PROJECT_ID" --zone="$zone" --quiet \
        --command='set -e; printf "GEO="; curl -fsS https://polymarket.com/api/geoblock; printf "\nPOLY="; for i in 1 2 3 4 5; do curl -o /dev/null -fsS -w "%{time_starttransfer} " https://clob.polymarket.com/time; done; printf "\nKALSHI="; for i in 1 2 3 4 5; do curl -o /dev/null -fsS -w "%{time_starttransfer} " https://api.elections.kalshi.com/trade-api/v2/exchange/status; done; printf "\n"' \
        2>/dev/null || true)
    if printf '%s\n' "$probe_output" | grep -q '^GEO={.*}$'; then
      break
    fi
    sleep 5
  done

  if [ -z "$probe_output" ]; then
    printf '%s\n' "$region,$zone,,,,,,,probe_failed" >> "$RESULTS_FILE"
  else
    row=$("$PYTHON_BIN" -c '
import json, statistics, sys
lines=dict(line.split("=", 1) for line in sys.argv[1].splitlines() if "=" in line)
d=json.loads(lines["GEO"])
poly=round(statistics.median(float(x) for x in lines["POLY"].split()) * 1000, 3)
kalshi=round(statistics.median(float(x) for x in lines["KALSHI"].split()) * 1000, 3)
values=[
    sys.argv[2], sys.argv[3], d.get("ip", ""), str(d.get("blocked", "")).lower(),
    d.get("country", ""), d.get("region", ""), poly, kalshi, "ok",
]
print(",".join(map(str, values)))
' "$probe_output" "$region" "$zone")
    printf '%s\n' "$row" >> "$RESULTS_FILE"
    echo "[$region] $probe_output"
  fi

  "$GCLOUD_BIN" compute instances delete "$INSTANCE_NAME" \
    --project="$PROJECT_ID" --zone="$zone" --quiet >/dev/null 2>&1 || true
  CURRENT_ZONE=""
done

echo "Complete: $RESULTS_FILE"

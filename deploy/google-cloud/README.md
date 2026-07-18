# Google Cloud e2-micro deployment

This deploys Arbitroly to one Compute Engine `e2-micro` VM with:

- FastAPI/backend and bot loop managed by `systemd`
- React dashboard built as static files
- nginx serving the dashboard and proxying `/api` plus `/ws`
- SQLite data kept under `/opt/arbitroly/data`
- bot mode forced `off` during provisioning unless explicitly overridden
- a fail-closed Polymarket geographic preflight before the service starts

The deployment defaults to `europe-north2-a` (Stockholm, Sweden) and the
instance name `arbitroly-bot-se`. Polymarket's current official restriction
list must still be reviewed before every cutover. A cloud region is not a
substitute for confirming that the operator and entity are eligible to trade.

## Cost profile

The US Always Free regions are unsuitable for Polymarket because the United
States is geographically restricted. `europe-north2` is billable: review the
Compute Engine estimate and configure a billing budget/alert before creation.
The helper still uses an `e2-micro` and a 30 GB standard persistent disk.
Avoid opening the dashboard to the public internet unless authentication and
HTTPS are configured; prefer an SSH tunnel.

## First cutover from this Windows machine

Install and authenticate the Google Cloud CLI:

```powershell
# If gcloud is missing, install the Windows Google Cloud CLI first:
# https://cloud.google.com/sdk/docs/install
gcloud auth login
gcloud auth application-default login
gcloud config list
```

Then run the deploy helper from the repo root:

```powershell
.\deploy\google-cloud\deploy.ps1 -ProjectId YOUR_PROJECT_ID -IncludeEnv -IncludeData
```

The equivalent explicit location arguments are:

```powershell
.\deploy\google-cloud\deploy.ps1 `
  -ProjectId YOUR_PROJECT_ID `
  -InstanceName arbitroly-bot-se `
  -Zone europe-north2-a `
  -IncludeEnv `
  -IncludeData
```

Provisioning calls `https://polymarket.com/api/geoblock` from the VM and aborts
unless the response contains exactly `blocked: false`. An unavailable or
ambiguous response also aborts. This check does not place an order or reveal
credentials.

`-IncludeEnv` uploads the local `.env`. `-IncludeData` uploads the local SQLite
state, which matters for a first cutover because it preserves known positions,
claims, ledger rows, and bot settings. The provisioner still forces bot mode
`off` by default so the cloud copy does not start trading while the local copy
is also running.

If `.env` sets `KALSHI_PRIVATE_KEY_PATH` to a repo-root-relative path such as
`secrets/kalshi_private_key.pem` or `/secrets/kalshi_private_key.pem`, the deploy
helper copies only that referenced key file into the package and the provisioner
restricts it to `root:arbitroly` `0640`. Windows absolute key paths are rejected
because they will not exist on the Linux VM.

If `gcloud compute ssh` or `gcloud compute scp` fails on Windows because the
local Cloud SDK install is incomplete, use the OpenSSH fallback:

```powershell
.\deploy\google-cloud\deploy.ps1 -ProjectId YOUR_PROJECT_ID -IncludeEnv -IncludeData -UseOpenSsh
```

Before exposing the dashboard outside an SSH tunnel, set Basic Auth in `.env`:

```powershell
ARBITROLY_BASIC_AUTH_USER=your-user
ARBITROLY_BASIC_AUTH_PASSWORD=use-a-long-random-password
```

The provisioner writes `/etc/nginx/arbitroly.htpasswd` and protects the
dashboard, `/api`, and `/ws`. Do not open public HTTP without a password, and
prefer HTTPS with a real domain before using it away from trusted networks.

If you do not have a domain yet, a temporary hostname such as
`35-192-68-13.sslip.io` can point at the VM IP. After opening firewall ports
80/443, run the HTTPS helper on the VM:

```bash
sudo bash /opt/arbitroly/deploy/google-cloud/setup_https.sh 35-192-68-13.sslip.io
```

For later code-only deploys, omit both switches:

```powershell
.\deploy\google-cloud\deploy.ps1 -ProjectId YOUR_PROJECT_ID -SkipCreate
```

## Check the VM

SSH in:

```powershell
gcloud compute ssh arbitroly-bot-se --zone=europe-north2-a
```

Useful commands on the VM:

```bash
sudo systemctl status arbitroly-backend
sudo journalctl -u arbitroly-backend -f
curl http://127.0.0.1:8001/api/bot/status
curl http://127.0.0.1/api/trades/status
```

Open the dashboard through a local tunnel:

```powershell
gcloud compute ssh arbitroly-bot-se --zone=europe-north2-a -- -L 8080:127.0.0.1:80
```

Then browse:

```text
http://127.0.0.1:8080
```

## Live-mode cutover

1. Keep the old VM running but set its bot mode to `off` before exporting data.
2. Back up its SQLite database after the backend has stopped, then transfer the
   database and `.env` through an encrypted administrative channel.
3. Deploy the new VM without `-KeepBotMode`; provisioning persists mode `off`.
4. Confirm the geographic preflight output says `blocked=false`.
5. Confirm balances, whitelist, claims, ledger rows and existing positions.
6. Run the same non-trading smoke checks used locally.
7. Mark the smoke test passed only after those checks.
8. Turn the new bot to `on` and verify the old bot remains `off`.
9. Retain the old disk/VM stopped for rollback, then delete it only after the
   agreed rollback window.

## Active-passive node roles

Set exactly one VM to `ARBITROLY_NODE_ROLE=primary`. A `standby` starts the
market-data stream and dashboard, but does not start the bot, redeemer, or
settlement workers. Its live trade, bot scan, activation, redemption, and
settlement endpoints fail closed.

Before a manual failover:

1. Set the current primary bot mode to `off` and stop its backend service.
2. Take a consistent SQLite backup and transfer it to the standby.
3. Confirm the old primary is stopped; never promote while it can execute.
4. Change the standby role to `primary`, restart the backend, and verify
   geoblock, balances, both market-data WebSockets, positions, and ledger.
5. Run the non-trading venue preflights and only then enable bot mode.

Changing only the environment role is not state replication. SQLite must be
copied consistently during each failover, and only one node may ever be
primary.

Example API calls through the SSH tunnel:

```powershell
Invoke-RestMethod http://127.0.0.1:8080/api/balances
Invoke-RestMethod http://127.0.0.1:8080/api/bot/status
```

Mark smoke passed:

```powershell
$body = @{ note = "Cloud non-trading smoke passed: auth initialized and balances read successfully." } | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8080/api/bot/execution-smoke/pass -Method Post -ContentType "application/json" -Body $body
```

Turn on:

```powershell
Invoke-RestMethod http://127.0.0.1:8080/api/bot/mode -Method Post -ContentType "application/json" -Body '{"mode":"on"}'
```

## Secrets

The simple path is uploading `.env` with `-IncludeEnv`. For Kalshi PEM keys,
prefer storing the key at:

```text
/etc/arbitroly/kalshi-private-key.pem
```

Then set this in `/opt/arbitroly/.env`:

```bash
KALSHI_PRIVATE_KEY_PATH=/etc/arbitroly/kalshi-private-key.pem
```

Keep permissions tight:

```bash
sudo chown root:arbitroly /opt/arbitroly/.env /etc/arbitroly/kalshi-private-key.pem
sudo chmod 0640 /opt/arbitroly/.env /etc/arbitroly/kalshi-private-key.pem
```

## Cost guardrails

Do not add HTTP firewall rules unless dashboard authentication is configured.
Do not add GPUs, larger disks, load balancers, Cloud NAT, or premium persistent
disk types for this tiny deployment.

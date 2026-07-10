# Google Cloud e2-micro deployment

This deploys Arbitroly to one Compute Engine `e2-micro` VM with:

- FastAPI/backend and bot loop managed by `systemd`
- React dashboard built as static files
- nginx serving the dashboard and proxying `/api` plus `/ws`
- SQLite data kept under `/opt/arbitroly/data`
- bot mode forced `off` during provisioning unless explicitly overridden

## Free Tier fit

Use an `e2-micro` VM in one of Google Cloud's Always Free US regions:

- `us-west1`
- `us-central1`
- `us-east1`

Use a standard persistent disk no larger than 30 GB if you want to stay inside
the Compute Engine free-tier disk allowance. Avoid opening the dashboard to the
public internet unless you add authentication first; use an SSH tunnel instead.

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
gcloud compute ssh arbitroly-bot --zone=us-central1-a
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
gcloud compute ssh arbitroly-bot --zone=us-central1-a -- -L 8080:127.0.0.1:80
```

Then browse:

```text
http://127.0.0.1:8080
```

## Live-mode cutover

1. Confirm the local bot is stopped or set to `off`.
2. Confirm the cloud backend sees balances and existing positions.
3. Run the same non-trading smoke checks used locally.
4. Mark the smoke test passed only after those checks.
5. Turn cloud bot mode to `on`.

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

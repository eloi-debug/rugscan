# GCP VM hosting — rugscan

This guide walks you through hosting **rugscan** (Python FastAPI risk service
+ React frontend) on a Google Cloud Platform VM.

rugscan is designed to **share a VM** with the other Solana Trenches Stack
services (`scanners`, `solscanner`). The shared bootstrap steps — creating
the VM, firewall rules, OS-level setup, SSH access, sudoers — live in the
[`scanners` repo's `GCP_VM_HOSTING.md`](https://github.com/eloi-debug/scanners/blob/main/GCP_VM_HOSTING.md).
**Read that first** for sections 1-7. This doc covers everything rugscan-specific.

If you're standing up rugscan **on its own VM** (no co-tenants), just follow
scanners' sections 1-7 for the host setup, then come back here.

---

## Table of contents

1. [What rugscan needs from the VM](#1-what-rugscan-needs-from-the-vm)
2. [Install Python + system deps](#2-install-python--system-deps)
3. [Clone + venv + dependencies](#3-clone--venv--dependencies)
4. [Configure `.env`](#4-configure-env)
5. [Build the frontend (optional)](#5-build-the-frontend-optional)
6. [Install the systemd unit](#6-install-the-systemd-unit)
7. [Caddy reverse proxy + HTTPS](#7-caddy-reverse-proxy--https)
8. [Firewall: open 80/443 to the world](#8-firewall-open-80443-to-the-world)
9. [Verify everything is running](#9-verify-everything-is-running)
10. [CEBER one-time bootstrap](#10-ceber-one-time-bootstrap)
11. [Day-2 operations](#11-day-2-operations)
12. [Backups](#12-backups)
13. [Migration: moving rugscan to a new VM](#13-migration-moving-rugscan-to-a-new-vm)
14. [Troubleshooting](#14-troubleshooting)

---

## 1. What rugscan needs from the VM

| Resource           | Requirement                                                         |
| ------------------ | ------------------------------------------------------------------- |
| OS                 | Debian 12 (or any modern Linux with systemd)                        |
| Python             | **3.11+** (Debian 12 ships this by default)                         |
| Node + Yarn        | Only if you build the frontend yourself on the VM (you can also build locally and `scp` the static files) |
| RAM                | ~150 MB RSS in steady state                                         |
| Disk               | < 200 MB (venv + code + CEBER SQLite)                               |
| Open ports         | `127.0.0.1:8000` (rugscan, loopback only). Caddy holds 80/443 publicly. |
| Outbound network   | Helius RPC, Jupiter quote API, DexScreener, RugCheck, Solana mainnet |

> **Important**: rugscan listens on **port 8000** (not 8001). Some older
> docs mention 8001 — that's wrong. Anywhere you see `RUGSCAN_URL`, it
> should end in `:8000`.

---

## 2. Install Python + system deps

Already covered by scanners' guide section 7. If you're setting up rugscan
in isolation, run:

```bash
sudo apt-get update
sudo apt-get -y install \
  python3 python3-venv python3-pip python3-dev \
  build-essential pkg-config libssl-dev \
  git curl jq

# Caddy (reverse proxy + auto-HTTPS)
sudo apt-get -y install debian-keyring debian-archive-keyring apt-transport-https
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt-get update
sudo apt-get -y install caddy

# Verify
python3 --version    # 3.11.x
caddy version
```

---

## 3. Clone + venv + dependencies

```bash
cd ~
git clone https://github.com/eloi-debug/rugscan.git
cd ~/rugscan

# Critical: venv lives at ~/rugscan/venv, requirements.txt lives in backend/
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r backend/requirements.txt

# Confirm
which python    # /home/<user>/rugscan/venv/bin/python
python -c "import fastapi, httpx, solders; print('ok')"
```

> If `solders` fails to install ("Microsoft Visual C++ required" on Windows
> won't apply here, but on Linux you may see Rust toolchain errors), install
> a Rust toolchain:
>
> ```bash
> curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
> source $HOME/.cargo/env
> ```
>
> Then retry `pip install -r backend/requirements.txt`.

---

## 4. Configure `.env`

```bash
cd ~/rugscan
cp .env.example .env    # if present — else create from the README
$EDITOR .env
```

Fill in at minimum:

```bash
# Helius
HELIUS_API_KEY=<your_key>
HELIUS_RPC_URL=https://mainnet.helius-rpc.com/?api-key=<your_key>

# Telegram (for /api/notify endpoint, optional)
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=

# Risk modifiers (default OFF — flip to true when you want them live)
BCVS_ENABLED=true
CEBER_ENABLED=true
MSIS_ENABLED=true

# CEBER bootstrap — point at the digest DB managed by scanner-digest
DIGEST_DB_PATH=/home/agencyboldsights/scanners/digest/data/digest.db

# F4 MSIS spec-aligned bands (defaults match spec; set explicitly for clarity)
MSIS_PCT_FAIL=40
MSIS_PCT_WARN=15

# Scoring / runtime
CACHE_TTL_SECONDS=60
ALERTS_ENABLED=false   # leave false; solscanner is the alerter, not rugscan
EXITS_ENABLED=false
```

The full env-var table lives in the main [`README.md`](./README.md).

---

## 5. Build the frontend (optional)

If you want the rugscan dashboard at a public URL, build the static frontend
once. You can build **on the VM** (needs Node) or **locally** and `scp` the
output up.

### Option A — build on the VM

```bash
# Node 20 (skip if already installed via scanners' guide)
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt-get -y install nodejs
sudo npm install -g yarn

cd ~/rugscan/frontend
yarn install
yarn build
# Output: ~/rugscan/frontend/build/
```

### Option B — build locally, copy up

```bash
# On your laptop
cd rugscan/frontend
yarn install
yarn build
tar czf build.tgz build/
gcloud compute scp build.tgz agencyboldsights@solana-scanner:~/rugscan/frontend/

# On the VM
cd ~/rugscan/frontend
tar xzf build.tgz
```

Caddy will serve from `~/rugscan/frontend/build/` (section 7).

---

## 6. Install the systemd unit

A reference unit lives at `deploy/rugscan.service` (or create one if missing).
Here's a minimal known-good version — adapt the user and paths:

```bash
sudo tee /etc/systemd/system/rugscan.service > /dev/null <<'UNIT'
[Unit]
Description=rugscan FastAPI service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=agencyboldsights
WorkingDirectory=/home/agencyboldsights/rugscan
EnvironmentFile=/home/agencyboldsights/rugscan/.env
ExecStart=/home/agencyboldsights/rugscan/venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 8000
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now rugscan.service
sudo systemctl status rugscan.service --no-pager
```

Sanity check:

```bash
curl -sS http://127.0.0.1:8000/api/health
# {"status":"ok","alerts_enabled":false,...}
```

---

## 7. Caddy reverse proxy + HTTPS

Caddy gives you free auto-renewing HTTPS via Let's Encrypt with zero config.
You need:

- A domain you control, with an A record pointing at the VM's external IP
- Ports 80 and 443 open in the GCP firewall (next section)

```bash
sudo tee /etc/caddy/Caddyfile > /dev/null <<'CADDY'
rugscan.your-domain.com {
    # Frontend (static build)
    root * /home/agencyboldsights/rugscan/frontend/build
    try_files {path} /index.html
    file_server

    # API
    handle /api/* {
        reverse_proxy 127.0.0.1:8000
    }

    encode gzip zstd
}
CADDY

sudo systemctl restart caddy
sudo systemctl enable caddy

# Watch the cert issuance
sudo journalctl -u caddy -f
```

If you don't need a frontend — just an internal API — skip Caddy entirely
and let solscanner reach rugscan on `127.0.0.1:8000`.

---

## 8. Firewall: open 80/443 to the world

The scanners' guide locked the VM down to SSH only. To expose Caddy publicly:

```bash
gcloud compute firewall-rules create allow-http-https \
  --direction=INGRESS \
  --network=default \
  --action=ALLOW \
  --rules=tcp:80,tcp:443 \
  --source-ranges=0.0.0.0/0 \
  --target-tags=scanner-vm
```

Verify with `curl -I https://rugscan.your-domain.com/api/health` from off-VM.

> Do **not** open port 8000 publicly. Caddy is the public-facing layer; FastAPI
> itself stays on loopback so it can't be hit directly. This is also why the
> systemd unit hard-codes `--host 127.0.0.1`.

---

## 9. Verify everything is running

```bash
# Service status
sudo systemctl status rugscan --no-pager
sudo systemctl status caddy --no-pager

# Local
curl -sS http://127.0.0.1:8000/api/health
curl -sS http://127.0.0.1:8000/api/version  # if implemented

# Public (Caddy + HTTPS)
curl -sS https://rugscan.your-domain.com/api/health

# Live logs
sudo journalctl -u rugscan -f
```

The first time Caddy starts it'll provision the cert. Allow ~30 s on a cold
boot.

---

## 10. CEBER one-time bootstrap

CEBER (F2 risk modifier) needs rugged-cohort history before it can score.
The digest DB built by `scanner-digest` is its source. After first enabling
`CEBER_ENABLED=true`:

```bash
# Confirm DIGEST_DB_PATH points at a real, populated file
ls -la /home/agencyboldsights/scanners/digest/data/digest.db
python3 -c "import sqlite3; c=sqlite3.connect('/home/agencyboldsights/scanners/digest/data/digest.db'); print(c.execute('SELECT COUNT(*) FROM alerts').fetchone())"

# Trigger ingest manually
curl -sS -X POST "http://127.0.0.1:8000/api/admin/ceber/ingest?limit=200" | python3 -m json.tool

# Sample output:
# {"considered": 32, "newly_recorded": 17, "skipped": 15}
```

CEBER will return `insufficient_history` until **25+ Solana alerts** age 24h
AND drop ≥80% from entry. That's organic time, not something you can force.
Schedule the ingest hourly via cron so it picks up new cohorts as they
qualify:

```bash
crontab -e
# Add (every hour at :05):
5 * * * * curl -sS -X POST "http://127.0.0.1:8000/api/admin/ceber/ingest?limit=200" > /dev/null 2>&1
```

---

## 11. Day-2 operations

### Deploy a code update

```bash
cd ~/rugscan
git pull
source venv/bin/activate
pip install -r backend/requirements.txt    # only when requirements changed
sudo systemctl restart rugscan
sudo journalctl -u rugscan -f --since '5 min ago'
```

### Deploy a frontend update

```bash
cd ~/rugscan
git pull
cd frontend
yarn install && yarn build
# Caddy serves from build/ — no restart needed
```

### Manual scan

```bash
# From the VM
curl -sS "http://127.0.0.1:8000/api/scan?mint=<MINT>&pair=<PAIR>" | python3 -m json.tool
```

### Inspect risk modifier status

```bash
curl -sS http://127.0.0.1:8000/api/admin/modifiers | python3 -m json.tool
```

### Roll back to the previous deploy

```bash
cd ~/rugscan
git log --oneline -5
git reset --hard <previous-sha>
sudo systemctl restart rugscan
```

---

## 12. Backups

CEBER's SQLite (`backend/data/ceber.db`) is its only state. Lose it and
CEBER goes back to cold start. To back up:

```bash
# Daily to GCS
crontab -e
# Add:
0 5 * * * /usr/bin/gcloud storage cp /home/agencyboldsights/rugscan/backend/data/ceber.db gs://YOUR-BACKUP-BUCKET/ceber-$(date +\%Y\%m\%d).db
```

Frontend build is reproducible from source — no backup needed.

---

## 13. Migration: moving rugscan to a new VM

Goal: bring rugscan up on a new VM without losing the CEBER bootstrap state.

```bash
# 1. On the OLD VM — quiesce + capture state
sudo systemctl stop rugscan
cp ~/rugscan/backend/data/ceber.db ~/ceber-final.db
cp ~/rugscan/.env ~/rugscan-env-final
sudo systemctl start rugscan

# 2. Provision the new VM (scanners doc sections 1-7)

# 3. On the NEW VM — clone + venv + deps (sections 2-3 here)

# 4. Copy state from OLD -> NEW
gcloud compute scp agencyboldsights@solana-scanner:~/ceber-final.db \
                   agencyboldsights@solana-scanner-new:~/rugscan/backend/data/ceber.db
gcloud compute scp agencyboldsights@solana-scanner:~/rugscan-env-final \
                   agencyboldsights@solana-scanner-new:~/rugscan/.env

# 5. Install systemd unit on NEW (section 6 here)

# 6. Stop on OLD, start on NEW
ssh agencyboldsights@solana-scanner       'sudo systemctl stop rugscan'
ssh agencyboldsights@solana-scanner-new   'sudo systemctl start rugscan && curl -sS http://127.0.0.1:8000/api/health'

# 7. Update DNS: point rugscan.your-domain.com A record at the NEW VM IP
#    Caddy on the new VM will provision its cert on first request.

# 8. Once verified, delete the old VM (after taking a boot disk snapshot).
```

DNS propagation can take a few minutes. To shorten the gap, lower your A
record TTL to 60 s **before** migrating, then raise it back to 3600 after.

---

## 14. Troubleshooting

### `ImportError: solders not installed`

You're running outside the venv. Always `source venv/bin/activate` first,
or use the absolute path `~/rugscan/venv/bin/python`.

### `pip install` fails on `solders` with Rust errors

Install Rust (see section 3). On `e2-micro` the compile may OOM — temporarily
add swap (scanners doc section 6) before retrying.

### `curl http://127.0.0.1:8000/api/health` hangs

```bash
sudo systemctl status rugscan --no-pager
sudo journalctl -u rugscan -n 100 --no-pager
# Look for: 'Uvicorn running on http://127.0.0.1:8000'
```

If the unit is `active (running)` but curl hangs, port 8000 is held by
another process:

```bash
sudo ss -tlnp | grep 8000
```

### `502 Bad Gateway` from Caddy

rugscan is down. Caddy proxies to `127.0.0.1:8000`; if FastAPI isn't there,
Caddy emits 502.

```bash
sudo systemctl status rugscan --no-pager
sudo systemctl restart rugscan
```

### CEBER always returns `insufficient_history`

Three possible causes, in order of likelihood:

1. **The digest DB is empty for Solana.** Verify with
   `sqlite3 $DIGEST_DB_PATH "SELECT chain, COUNT(*) FROM alerts GROUP BY chain"`.
   If `solana = 0`, the upstream `solscanner` isn't recording alerts to
   the digest. Check `DIGEST_RECORDER_PATH` in solscanner's `.env`.
2. **No Solana alerts have rugged yet.** CEBER needs 25+ Solana cohorts at
   `pct_change_from_entry ≤ -80%` and age ≥ 24h. This is organic time.
3. **`DIGEST_DB_PATH` is wrong.** Confirm the path in rugscan's `.env`
   resolves to a file owned by `agencyboldsights` and readable by the
   rugscan service user.

### Caddy fails to obtain a cert

```bash
sudo journalctl -u caddy -n 100 --no-pager | grep -iE "error|tls"
```

Common causes:

- Port 80 not open (Let's Encrypt's HTTP-01 challenge requires it)
- DNS hasn't propagated yet — `dig rugscan.your-domain.com`
- Rate-limited by Let's Encrypt — wait an hour, don't reload Caddy in a loop

### Service consumes a lot of memory

Check whether `httpx` connection pools are leaking:

```bash
sudo systemctl status rugscan --no-pager | grep Memory
ps aux --sort=-%mem | head -5
```

Steady state should be ~150 MB. Anything sustained over 300 MB is a bug.

---

_Last updated for: rugscan (Python 3.11, FastAPI, Caddy + Let's Encrypt),
Debian 12, GCP e2-small, port 8000 (NOT 8001), as of May 2026._

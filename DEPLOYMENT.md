# Deployment (beta)

One container runs everything: the Telegram listener, the OCR worker and the review web UI
(`python -m app.serve`). SQLite and the receipt images live on **one persistent volume mounted at `/data`**.

> **Run exactly one instance.** SQLite cannot be shared between hosts, and Telegram allows only
> one long-polling process per bot token. Do not scale out, and do not split `web` and `worker`
> into separate services: a volume attaches to a single service, so they would not see the same
> database. That is why the `Procfile` has a single `web:` entry that already includes the worker.

## 1. Before you deploy

1. **Revoke the Telegram bot token that was committed to this repo** (it is in `.env.example` history).
   BotFather → `/mybots` → your bot → *API Token* → *Revoke current token*. Use the new token below.
   Rewriting git history is optional once the token is revoked; the old one is then useless.
2. BotFather → `/setprivacy` → your bot → **Disable** (otherwise the bot cannot see group messages), and add the bot to the building group.
3. Find the group's chat id (a negative number such as `-100…`): send a message in the group, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `"chat":{"id":…}`. Do this *before* the
   deployed bot starts polling (they conflict).
4. Generate a UI password: `python -c "import secrets;print(secrets.token_urlsafe(24))"`

## 2. Environment variables

Set these in the platform's variable/secret settings. Never commit them. Full commented list: `.env.example`.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | **Yes** | – | Bot token. Unset = listener disabled (web + worker still run). |
| `TELEGRAM_CHAT_ID` | **Yes (cloud)** | – | Only this group is ingested. Empty = any group the bot joins. |
| `RECEIVING_ACCOUNT` | **Yes** | – | Account receipts are verified against. Empty = check skipped. |
| `WEB_PASSWORD` | **Yes (exposed)** | – | HTTP Basic auth password. App refuses to start exposed without it. |
| `WEB_USERNAME` | No | `admin` | Basic auth user. |
| `DATA_DIR` | No | `data` (Docker image: `/data`) | Root for DB, receipts, exports, backups. |
| `DB_PATH` / `RECEIPTS_DIR` / `EXPORTS_DIR` / `BACKUP_DIR` | No | under `DATA_DIR` | Individual path overrides. |
| `WEB_HOST` | No | `127.0.0.1` (Docker image: `0.0.0.0`) | Bind address. |
| `PORT` / `WEB_PORT` | No | `8000` | Platform `PORT` is honoured; `WEB_PORT` wins if both set. |
| `WEB_ALLOWED_HOSTS` | No | any (when exposed) | Comma list, e.g. `building.example.com`. |
| `EXTRACT_INTERVAL_SECONDS` | No | `30` | How often new receipts are OCR'd. |
| `BACKUP_INTERVAL_HOURS` / `BACKUP_KEEP` | No | `0` (off) / `14` | Automatic DB backups into `BACKUP_DIR`. **Recommended: `24`.** |
| `SQLITE_BUSY_TIMEOUT_MS` | No | `5000` | Lock wait. WAL mode is always on. |
| `RUN_WEB`, `LOG_LEVEL` | No | `1`, `INFO` | Disable UI / log verbosity. |

## 3. Start commands

| Where | Command |
|---|---|
| Docker image / Procfile | `python -m app.serve` (default `CMD`) |
| Local, everything | `python -m app.serve` |
| Local, individually | `python -m app.telegram_listener`, `python -m app.web`, `python -m app.extractor` (one-off, unchanged) |
| Extractor loop only | `python -m app.worker` |
| Manual backup | `python -m app.ops backup --keep 14` (writes to `BACKUP_DIR`) |

Health check: `GET /healthz` → `200 ok` (no login; confirms the DB opens). The first start creates `/data`,
the schema and the 197-unit roster automatically.

## 4. Deploy

### Railway
1. New Project → *Deploy from GitHub repo* → pick this repo (the `Dockerfile` is detected).
2. Service → *Volumes* → add a volume mounted at **`/data`**.
3. *Variables* → add the required variables above (`PORT` is injected by Railway; leave it).
4. *Settings* → Networking: generate a public domain. Health check path: `/healthz`. Keep replicas at 1.
5. Deploy, open the domain, log in with `admin` / your `WEB_PASSWORD`.

### Render
1. New → *Web Service* → connect the repo → Runtime **Docker**. Use a **paid** instance type (persistent disks are not available on the free tier).
2. *Disks* → add a disk, mount path **`/data`**.
3. *Environment* → add the required variables. Health Check Path: `/healthz`. Keep instances at 1.
4. Create the service and open the `onrender.com` URL.

### Any VPS (Docker Compose)
```bash
git clone <repo> && cd <repo>
cp .env.example .env && nano .env        # fill in the required values
docker compose up -d --build
docker compose logs -f
```
The compose file publishes the UI on `127.0.0.1:8000` only. Basic auth over plain HTTP leaks the password,
so put HTTPS in front, e.g. Caddy: `building.example.com { reverse_proxy 127.0.0.1:8000 }`
(then set `WEB_ALLOWED_HOSTS=building.example.com`), or reach it through an SSH tunnel.

### Try the image locally first
```bash
docker build -t building-finance .
docker run --rm -p 8000:8000 -v bf_data:/data \
  -e WEB_PASSWORD=devpass -e RECEIVING_ACCOUNT=1000000000000 building-finance
# http://localhost:8000  (admin / devpass). Add -e TELEGRAM_BOT_TOKEN=… -e TELEGRAM_CHAT_ID=… for the bot.
```

## 5. Beta smoke test
1. `GET /healthz` returns `ok`; `/` asks for a password.
2. Logs show `Telegram listener running` and `Extractor worker started`.
3. Post a receipt screenshot in the group → within ~`EXTRACT_INTERVAL_SECONDS` it appears in the review queue with parsed transaction id, amount, date and unit → confirm it → *Balances* shows the payment.
4. Redeploy once and confirm the receipt and its image are still there (proves the volume works).

## 6. Operations
- **Backups:** set `BACKUP_INTERVAL_HOURS=24`. Backups sit on the same volume, so also periodically download the DB and `exports/` (use the UI's CSV exports, or your platform shell + `python -m app.ops backup`).
- **Restore:** stop the service, replace `/data/building.db` with a backup file, delete `building.db-wal` and `building.db-shm`, start again.
- **Upgrades:** redeploy; the schema is `CREATE IF NOT EXISTS` and units are seeded idempotently. Briefly overlapping deploys can log Telegram `Conflict` errors; they stop once the old instance exits.
- **Troubleshooting:** `Web UI not started: refusing to bind…` → set `WEB_PASSWORD`. Repeated Telegram `Conflict` → another process uses the same token (a local run, or a second instance). `403 Forbidden host` → add your domain to `WEB_ALLOWED_HOSTS`. Container exits right after start with a Telegram network/invalid-token error → check `TELEGRAM_BOT_TOKEN`.
- **Security:** use a long random `WEB_PASSWORD`, serve only over HTTPS (Railway/Render do this for you), keep the repo free of `.env`, and treat the data volume as sensitive (it contains payment receipts).

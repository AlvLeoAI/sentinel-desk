# Deploying SentinelDesk on Google Cloud Run

SentinelDesk uses **one non-root `Dockerfile`** to deploy two cleanly isolated Google Cloud Run services:

1. **`sentinel-desk-api`** (`SENTINEL_ROLE=api`, `--max-instances=1`, `--workers 1`):
   - Hosts FastAPI (`/api/v1/*`, `/docs`, `/health/ready`) and the public Blocky402 **`POST /x402/signal`** endpoint.
   - Holds runtime Testnet & Gemini credentials exclusively via Cloud Run env vars / Secret Manager.
   - Uses `--max-instances=1` for single-node SQLite WAL consistency and enforces a built-in public demo rate limit (`SENTINEL_MAX_CYCLES_PER_MINUTE=6`).
2. **`sentinel-desk-ui`** (`SENTINEL_ROLE=ui`):
   - Hosts the Streamlit SentinelDesk Cockpit with **zero Hedera private keys or Gemini keys**.
   - Communicates exclusively over HTTPS with `SENTINEL_API_URL`.

---

> **Archived Reference:** The default `Dockerfile` installs core dependencies only (`uv sync --locked --no-dev`, zero blockchain SDKs) for offline/mock operation. Opting into the legacy Hedera Testnet mode (`SENTINEL_HEDERA_NETWORK=testnet`) requires installing the optional extra (`--extra hedera`).

## 1. Local Container Verification (Optional)

```bash
docker build -t sentinel-desk:local .
docker run --rm -p 8080:8080 -e SENTINEL_HEDERA_NETWORK=mock sentinel-desk:local
curl http://127.0.0.1:8080/health/ready
```

---

## 2. Prepare Runtime Env YAML for the API Service (Git-Ignored)

Create a local file `cloudrun-api-env.yaml` (never commit it — `.gitignore` ignores `.env*`; delete or keep outside git):

```yaml
SENTINEL_ROLE: "api"
SENTINEL_HEDERA_NETWORK: "testnet"
SENTINEL_LLM_MODE: "live"
SENTINEL_AGENT_ACCOUNT_ID: "0.0.YOUR_AGENT_ID"
SENTINEL_AGENT_PRIVATE_KEY: "0xYOUR_AGENT_ECDSA_KEY"
SENTINEL_GUARDIAN_ACCOUNT_ID: "0.0.YOUR_GUARDIAN_ID"
SENTINEL_GUARDIAN_PRIVATE_KEY: "0xYOUR_GUARDIAN_ECDSA_KEY"
SENTINEL_HCS_AUDIT_TOPIC_ID: "0.0.YOUR_HCS_TOPIC_ID"
SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID: "0.0.YOUR_SEPARATE_X402_VENDOR_ID"
SENTINEL_SIGNAL_ORACLE_URL: "http://127.0.0.1:8080/x402/signal"
SENTINEL_GEMINI_MODEL: "gemini-4-neon"  # paid Gemini API tier only; "gemini-3.6-flash" runs on the free tier
# SENTINEL_LLM_TIMEOUT_SECONDS: "30"  # per-model strategist deadline (default 30)
GEMINI_API_KEY: "YOUR_GEMINI_API_KEY"
SENTINEL_DEMO_GUARDIAN_PIN: "your-unique-guardian-pin"
SENTINEL_DEMO_LIVE_PIN: "your-unique-live-operator-pin"
SENTINEL_MAX_CYCLES_PER_MINUTE: "6"
SENTINEL_MAX_DAILY_LLM_CALLS: "150"
# Autonomous heartbeat (off by default; arm it from the cockpit or POST /api/v1/heartbeat/start)
# SENTINEL_HEARTBEAT_ENABLED: "false"          # "true" starts it at boot
# SENTINEL_HEARTBEAT_INTERVAL_SECONDS: "900"   # 60..86400
# SENTINEL_HEARTBEAT_MAX_TICKS_PER_DAY: "48"
```

> **Heartbeat on Cloud Run:** the watcher is a background task inside the API process. Cloud Run
> throttles CPU between requests and scales to zero by default, so a running heartbeat needs
> `--no-cpu-throttling --min-instances=1` on `sentinel-desk-api`. Without them the on-chain ticks
> still execute on Hedera, but no cycle runs until the next request wakes the instance.

---

## 3. Deploy API Service (`sentinel-desk-api`)

First verify your target project ID (`<PROJECT_ID>`) and region (`us-central1`):

```bash
gcloud run deploy sentinel-desk-api \
  --source=. \
  --project=<PROJECT_ID> \
  --region=us-central1 \
  --allow-unauthenticated \
  --max-instances=1 \
  --min-instances=0 \
  --memory=1Gi \
  --cpu=1 \
  --port=8080 \
  --env-vars-file=cloudrun-api-env.yaml \
  --quiet
```

Note the printed Service URL (`https://sentinel-desk-api-<hash>-uc.a.run.app`) and verify:
```bash
curl https://sentinel-desk-api-<hash>-uc.a.run.app/health/ready
```

---

## 4. Deploy UI Cockpit Service (`sentinel-desk-ui`, Zero Secrets)

```bash
gcloud run deploy sentinel-desk-ui \
  --source=. \
  --project=<PROJECT_ID> \
  --region=us-central1 \
  --allow-unauthenticated \
  --max-instances=2 \
  --min-instances=0 \
  --memory=1Gi \
  --cpu=1 \
  --port=8080 \
  --set-env-vars="SENTINEL_ROLE=ui,SENTINEL_API_URL=https://sentinel-desk-api-<hash>-uc.a.run.app" \
  --quiet
```

Open the printed `sentinel-desk-ui` HTTPS URL to access the SentinelDesk UI Cockpit.

*(Clean up `cloudrun-api-env.yaml` immediately after deploying so secrets never sit on disk.)*

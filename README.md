# SentinelDesk

**Autonomous incident triage & grounded resolution copilot.** Multilingual (EN/DE) ticket classification, a confidence and risk escalation gate, precedent retrieval (RAG), and grounded replies that cite past tickets. It runs as an event-driven microservice system on Google Cloud.

- 📐 Architecture, feature map, timeline, demo script: [docs/PLAN.md](docs/PLAN.md)
- 🤝 **ML / RAG teams, start here:** [docs/CONTRACT.md](docs/CONTRACT.md)
- 🔌 Gateway API types: [docs/api-types.ts](docs/api-types.ts) · live OpenAPI at `http://localhost:8080/docs`

## 🟢 Live demo

| | URL |
|---|---|
| **Operator console** | https://sentineldesk-kappa.vercel.app |
| **Backend API** (OpenAPI docs at `/docs`) | https://sentineldesk-api.vercel.app |

Hosted on Vercel as a **lite** build: the same gateway, ML classifier, escalation gate and Gemini generator run in one serverless function, with a pre-fitted TF-IDF index over the 22,850-ticket knowledge base instead of the e5 + FAISS dense retriever (too large for Vercel functions). Tickets live in memory, so they reset when the function restarts, and the first request after idle takes ~10 s. Click **Create**, pick a sample, and open the **AI draft** tab.

## Repo layout

```
web/                    Next.js operator console (live queue, triage view, outages, metrics, audit, system)
services/
  gateway/              public FastAPI: REST + SSE, PII guardrail, language detection, Pub/Sub publish, simulator
  orchestrator/         Pub/Sub push worker: pipeline, escalation gate, burst/outage detection
  ml/                   /classify            ← ML team: app/model.py
  rag/                  /retrieve, /draft    ← RAG team: app/retriever.py, app/generator.py
shared/sentinel_core/   pydantic schemas (THE contract), PII masking, lang detect, store, HTTP helpers
src/data_split.py       canonical leakage-safe split (team-owned); data/*.csv committed
scripts/                train_baseline.py, smoke_test.py
eval/                   evaluate.py → eval/results/latest.json (rendered in the console)
infra/                  deploy.sh (GCP one-shot), Cloud Build configs
research/{ml,rag}/      notebooks, training & index-building code, local artifacts (gitignored)
```

## Quick start (local, no GCP needed)

```bash
python eval/verify_split.py           # data/*.csv is committed; all checks should PASS
docker compose up --build             # ml, rag, orchestrator, gateway, web
open http://localhost:3000
```

Without Docker:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e "shared[gcp]" -r services/gateway/requirements.txt -r services/orchestrator/requirements.txt \
            -r services/ml/requirements.txt -r services/rag/requirements.txt
(cd services/ml && uvicorn app.main:app --port 8001) &
(cd services/rag && uvicorn app.main:app --port 8002) &
(cd services/orchestrator && uvicorn app.main:app --port 8003) &
(cd services/gateway && uvicorn app.main:app --port 8080) &
(cd web && npm install && npm run dev)
```

Services fall back to stubs when real models are missing, so the full flow always works:
- ML: TF-IDF baseline if `research/ml/artifacts/model.joblib` exists (`python scripts/train_baseline.py`), else a keyword heuristic
- RAG: TF-IDF over `data/kb_train.csv` if present (set `KB_LIMIT=5000` for fast startup), else a 10-ticket fixture; template drafter

## Deploy to Vercel (lite)

```bash
python scripts/build_vercel_api.py                  # bundles services + TF-IDF index into build/vercel-api/
cd build/vercel-api && vercel env add GEMINI_API_KEY production && vercel deploy --prod --yes
cd ../../web && vercel deploy --prod --yes --build-env NEXT_PUBLIC_API_URL=https://<your-api>.vercel.app
```

Wiring lives in [deploy/vercel/entry.py](deploy/vercel/entry.py); no service code is changed.

## Deploy to GCP (full system)

```bash
brew install --cask google-cloud-sdk && gcloud auth login && gcloud auth application-default login
export GCP_PROJECT=<project-id> GCP_REGION=us-central1
./infra/deploy.sh all       # APIs, Artifact Registry, Firestore, GCS, SAs, Pub/Sub(+DLQ), 5 Cloud Run services
./infra/deploy.sh urls
```

## Evaluate

```bash
python eval/evaluate.py --ml-url http://localhost:8001            # Macro-F1 ×3, HP-incident recall, latency
python eval/evaluate.py --ml-url $(gcloud run services describe ml --region us-central1 --format='value(status.url)') \
       --upload gs://$GCP_PROJECT-sentinel-artifacts/eval/latest.json
```

## On-call paging

When a ticket is **escalated** and mentions critical wording ("system crash", "page down", "server down", "data loss", "500 errors", "Systemabsturz", "Seite nicht erreichbar"…; list in `services/orchestrator/app/alerts.py`), the orchestrator publishes an `AlertEvent` to the Pub/Sub `alerts` topic. The **notifier** service then sends a push notification to the on-call phone via [ntfy](https://ntfy.sh).

- **Spam protection:** at most 1 page per 5 min and 20/day. Held-back alerts are reported as "+N more" in the next page.
- **What's recorded:** the outcome is stored on the ticket (console badge "On-call paged") and in the audit log.
- **Privacy:** only PII-masked text is sent. The ntfy topic name is the only secret: keep it out of git (`.env` locally, Secret Manager `ntfy-topic` on GCP).

**Channels:** email (recommended on Cloud Run) and/or ntfy push. A page counts as delivered if any channel works.
ntfy.sh rate-limits Cloud Run's shared outbound IPs (HTTP 429), so use email for the hosted demo.

**Email setup (Gmail, ~3 min, done by the account owner):**
1. Create an App Password for the sending Gmail account (Google Account → Security → 2-Step Verification → App passwords). This needs 2-Step Verification.
2. Store the three secrets yourself. The values never go into git or chat:
   ```bash
   printf %s "sender@gmail.com"            | gcloud secrets create smtp-user      --data-file=- --project $GCP_PROJECT
   printf %s "<16-char app password>"      | gcloud secrets create smtp-password  --data-file=- --project $GCP_PROJECT
   printf %s "oncall@example.com"          | gcloud secrets create alert-email-to --data-file=- --project $GCP_PROJECT
   ```
3. `./infra/deploy.sh deploy` picks the secrets up automatically.

**ntfy (optional):** install the ntfy app, subscribe to your topic, and deploy once with `NTFY_TOPIC=<topic>`. To test without paging anyone, set `ALERTS_DRY_RUN=1`.

## Escalation gate (`gate-v2`)

| Code | Rule | Severity |
|---|---|---|
| HIGH_PRIORITY_INCIDENT | priority=high ∧ type=Incident | critical |
| LOW_CLASSIFIER_CONFIDENCE | confidence < `GATE_MIN_CONFIDENCE` (0.50, chosen on the val split) | warning |
| NO_PRECEDENT | best similarity < `GATE_NO_PRECEDENT` (0.841, RAG calibration) → no draft generated | critical |
| LOW_RETRIEVAL_SIMILARITY | best similarity < `GATE_MIN_RETRIEVAL` (0.87, RAG calibration) | warning |
| UNGROUNDED_DRAFT | refused / not grounded / groundedness < 0.35 / no citations | critical/warning |
| UNSUPPORTED_REQUEST | customer asks for something no precedent supports (RAG draft check + Edwin's risky-topic rule) | warning |
| INSUFFICIENT_DETAIL | ticket text under 10 characters (Edwin's rule) | warning |
| PROMPT_INJECTION | injection patterns in ticket → never sent to LLM | critical |
| ACTIVE_OUTAGE | ticket joins a detected burst (≥3 similar in 15 min) | critical |
| PIPELINE_DEGRADED | ML/RAG unavailable → fail safe to human | critical |
| SENSITIVE_REQUEST | refunds/legal/GDPR mentioned (annotation only) | info |

Any critical or warning reason → **Escalate to On-Call Engineer**; otherwise → **Auto-Draft Ready**.

## Data & fair play
Split is fixed by `src/data_split.py`: one pinned source file (`aa_dataset-tickets-multi-lang-5-2-50-version.csv`), rows without labels dropped, bodies de-duplicated **before** splitting, stratified 80/20 (seed 42), 10% of KB marked `split=val` for threshold tuning. `eval/verify_split.py` proves no KB/test overlap. Only `kb_train.csv` is used for training and indexing. `test.csv` labels are read only by `eval/evaluate.py` for scoring, and the simulator replays `test_inputs.csv` (subject/body only). Dataset: [Tobi-Bueck/customer-support-tickets](https://huggingface.co/datasets/Tobi-Bueck/customer-support-tickets) (CC-BY-NC-4.0).

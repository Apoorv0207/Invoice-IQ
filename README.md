# InvoiceIQ — Agentic Accounts-Payable Automation

![Python](https://img.shields.io/badge/Python-3.11+-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-async-green)
![LangGraph](https://img.shields.io/badge/LangGraph-checkpointed%20agent-purple)
![Gemini](https://img.shields.io/badge/Gemini-3.5%20Flash--Lite-orange)
![MongoDB](https://img.shields.io/badge/MongoDB-Atlas%20Vector%20Search-success)
![License](https://img.shields.io/badge/License-MIT-yellow)

InvoiceIQ reads an invoice (PDF or image), extracts it with Gemini, checks the
math, catches duplicates, matches it to a purchase order, assigns GL codes with
vector search, and routes it: confident invoices are auto-approved, the rest
pause for a human. Every decision is explained, and human approvals teach the
system each vendor's conventions.

**Live demo:** https://invoice-iq-two.vercel.app — click a sample invoice; no file needed.
(The backend is on Render's free tier; the first request after idle can take ~1 minute.)

| Dashboard | Invoice detail |
|---|---|
| ![Dashboard](<screenshots/dashboard(2).png>) | ![Invoice](screenshots/invoice_detail.png) |
| ![Analytics](screenshots/analytics.png) | ![Explainability](screenshots/explainability.png) |

---

## What makes it agentic

Most of the pipeline is deliberately deterministic (math, duplicates, PO
tolerance checks). The LLM decides things only where rules can't:

| Behaviour | Where | What happens |
|---|---|---|
| **Self-correction loop** | `validate_math → extract` | If the extracted numbers don't add up, the exact errors are fed back and the invoice is re-read (max 2 retries). If a re-read returns the same numbers, the document itself is wrong — it stops and flags instead of "fixing" the math. |
| **Exception agent** | `resolve_exceptions` | When a PO mismatches / a cited PO doesn't exist, or a GL match is weak, Gemini investigates with tools (`search_purchase_orders`, `get_vendor_history`, `get_gl_candidates`) and submits a resolution. Unknown GL codes and non-existent POs are dropped; anything it touched is capped below auto-approve. |
| **Human-in-the-loop** | `human_review` (LangGraph `interrupt`) | Non-auto-approved invoices pause mid-graph. State is checkpointed in MongoDB, so a pending review survives restarts. `PATCH /review` resumes the graph. |
| **Learning loop** | `learn` | Approved data becomes a vendor few-shot example. Next invoice from that vendor: if the first read isn't confident, it's re-read with those examples. |

## Graph

```text
  extract ──(error)───────────────────────────────────────────┐
     │                                                        │
  validate_math ──(math failed, retries left)──► extract      │   self-correction
     │                                                        │
  check_duplicate ─► po_match ─► assign_gl_codes              │
                                   │                          │
                (PO problem / weak GL match)                  │
                                   ▼                          │
                           resolve_exceptions  (tool agent)   │
                                   │                          ▼
                              explain_and_route ◄─────────────┘
                                   │
                 auto_approved ──► END
                 otherwise ─────► human_review (interrupt) ─► learn ─► END
```

Routing: final confidence starts from Gemini's self-reported confidence, minus
30 for a math error and 10 per missing critical field. A PO mismatch or a cited
PO that doesn't exist caps it at 70; anything the exception agent touched caps
it at 94. **≥95 → auto-approved · 75–94 → flagged · <75 → review required.**
Duplicates are always flagged.

## Evaluation

`backend/eval/` holds a reproducible benchmark: 30 synthetic invoices from 6
vendors with different layouts, date formats (`05/01/2026`, `03-Feb-2026`,
`January 29, 2026`…), Indian vs international number grouping, and 3 invoices
with a printed math error that must **not** be auto-approved.

```bash
cd backend
python eval/make_invoices.py     # build the dataset (deterministic)
python eval/run_eval.py          # no-memory vs memory, ~60 Gemini calls
```

It reports field accuracy, exact-extraction rate (first-seen vs repeat vendor),
GL accuracy by similarity-score band (use this to calibrate
`GL_REVIEW_THRESHOLD`), auto-approve rate, **auto-approve precision**, unsafe
auto-approvals, self-correction and exception-agent runs, and latency. Results
are saved to `eval/results/`.

**Results (5 Dec 2026, `gemini-3.5-flash-lite`, real Gemini + Atlas + Redis,
calls paced under the free tier's 15 requests/min):**

| Metric | Before fixes | After fixes |
|---|---|---|
| Field extraction (exact, all 7 fields) | 100% | 100% |
| GL accuracy (58 lines) | 94.8% | 100% |
| Fully correct (fields + GL) | 90% | 100% |
| Auto-approve rate | 90% | 80% |
| Unsafe auto-approvals (wrong field or GL, or printed error) | 3 | 0 |
| Printed math errors caught | 3/3 | 3/3 |
| Exception-agent runs | 0 | 3 |

"Before" auto-approved 3 invoices whose "Office cleaning" line scored 81.2 for
the wrong code vs 81.1 for the right one. The fixes: a top-2 margin rule
(`GL_MARGIN`), and the exception agent may only attach a PO when the problem was
a PO. Memory and no-memory modes scored the same (first reads were already
confident, so vendor memory never triggered). Measured cost: ~1.4 Gemini calls,
~$0.0016 per invoice at paid-tier prices. Synthetic data: treat these as
pipeline checks, not real-world accuracy.

## Tech stack

| Layer | Technology |
|---|---|
| Frontend | React, Vite, TailwindCSS (Vercel) |
| Backend | FastAPI, async background tasks (Render) |
| Workflow | LangGraph (conditional edges, `interrupt`, MongoDB checkpointer) |
| LLM | Gemini 3.5 Flash-Lite via `google-genai` (async, JSON mode, function calling) |
| Embeddings | `gemini-embedding-001` (3072 dims), cached in Redis |
| Retrieval | MongoDB Atlas Vector Search (49 GL codes, cosine) |
| Database | MongoDB Atlas |
| Tracing | LangSmith (optional) |

## Project structure

```text
backend/
  agents/        invoice_agent.py (graph), prompts.py
  tools/         extractor, math_validator, duplicate_detector, po_matcher,
                 gl_assigner, exception_agent, confidence_scorer, explainability
  services/      gemini (client), mongodb, redis_cache, vendor_memory, learning_loop
  routes/        upload, invoices, review, export, analytics, po
  scripts/       seed_gl_codes.py (embeds GL codes + creates the vector index)
  eval/          make_invoices.py, run_eval.py
  tests/         test_agent.py (graph behaviour, no API keys needed)
frontend/
  public/samples/   one-click demo invoices
```

## API

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/upload` | Upload an invoice (processed in background) |
| POST | `/api/upload/batch` | Up to 20 invoices |
| POST | `/api/upload/po` | Upload a purchase order |
| GET | `/api/invoices` · `/api/invoices/{id}` | List / detail |
| GET | `/api/invoices/{id}/explain` | Decision trail |
| PATCH | `/api/invoices/{id}/review` | Approve/reject — resumes the paused graph |
| GET | `/api/export/{id}/csv` · `/json` · `/api/export/batch/csv` | Tally-style export |
| GET | `/health` | Liveness + DB status |

Uploads are rate-limited per IP and globally (`UPLOADS_PER_IP_PER_HOUR`,
`UPLOADS_GLOBAL_PER_HOUR`) to protect the Gemini quota on the public demo.

## Local setup

```bash
cd backend
python -m venv .venv && .venv\Scripts\activate      # Windows
pip install -r requirements.txt
cp ../.env.example .env                               # fill in keys
python scripts/seed_gl_codes.py                       # GL codes + vector index
uvicorn main:app --reload
python tests/test_agent.py                            # graph checks, no keys needed

cd ../frontend
npm install
echo VITE_API_URL=http://localhost:8000 > .env.local
npm run dev
```

## Environment variables

| Variable | Required | Notes |
|---|---|---|
| `GEMINI_API_KEY` | yes | Google AI Studio key |
| `MONGODB_URI` | yes | Atlas connection string (Network Access must allow your host; Render free tier needs `0.0.0.0/0`) |
| `MONGODB_DB_NAME` | no | default `invoiceiq` |
| `REDIS_URL` | no | embedding cache; everything works without it |
| `GEMINI_MODEL` | no | default `gemini-3.5-flash-lite` (`gemini-2.5-flash` was shut down 1 Dec 2026) |
| `GL_REVIEW_THRESHOLD` | no | default `80`; vector score below this sends the line to the exception agent |
| `GL_MARGIN` | no | default `0.5`; top two GL codes closer than this also go to the exception agent |
| `FRONTEND_URL` | no | CORS origin |
| `LANGSMITH_TRACING`, `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT` | no | set `LANGSMITH_TRACING=true` to trace every graph run, Gemini call and agent tool call |

## Limitations and failure modes

Honest notes on where this breaks — and what I'd do next.

- **Self-reported confidence.** Routing starts from Gemini's own confidence
  score, which is not calibrated. The eval's *auto-approve precision* is the
  real check; if it drops below ~98%, raise the threshold or add a second-read
  agreement check (extract twice, auto-approve only if both reads agree).
- **Vector score ≠ probability.** Atlas returns `(1 + cos) / 2`, so GL
  "confidence" lives in 50–100 and only means something relative to the eval's
  score bands.
- **PO line matching is by position.** A PO whose lines are in a different order
  than the invoice will flag. Matching by description similarity is the next fix.
- **Vendor memory is keyed by vendor name.** A name the model spells
  differently across invoices fragments the memory; keying by GSTIN would fix it.
- **Single-instance assumptions.** The rate limiter and the in-flight file store
  are per-process. Fine on one Render instance; move both to Redis/object
  storage before scaling out.
- **Synthetic eval.** The benchmark is generated, so it measures the pipeline's
  logic and the model's reading of clean documents — not messy real scans.
  Adding ~20 real, anonymised invoices is the most valuable next step.

## Deployment

- Frontend → Vercel (`VITE_API_URL` = backend URL)
- Backend → Render (`uvicorn main:app --host 0.0.0.0 --port $PORT`, Python 3.11)
- MongoDB → Atlas (run `scripts/seed_gl_codes.py` once against it)
- Keep-alive → `.github/workflows/keepalive.yml` pings `/health` every 10 min
  (or add an UptimeRobot monitor, which is more reliable)

## License

MIT

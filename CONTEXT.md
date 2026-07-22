# CONTEXT.md — Data Agent

> The shared reference for this project. Read this before starting any task.
> (Referenced by `claude.md` §5.)

---

## 1. What this project is

**Data Agent** is an **AI data analyst for business owners** — not just a text‑to‑SQL tool.

A user uploads an Excel/CSV file and asks questions in plain English. The app:
1. Writes and runs the SQL to fetch the real data,
2. Computes the actual numbers (KPIs, charts, forecasts) in Python,
3. Explains the answer in plain business language, and — when it genuinely helps — visualizes it, forecasts what's next, and recommends what to do.

It supports multi‑turn follow‑ups ("now break that down by region") and streams its "thinking" live.

### Two core principles (do not violate)
- **The LLM decides *what* to show; Python computes *every number*.** The model only chooses columns and framing (which chart, which KPI). All figures come from the real rows via `src/core/analytics.py`. The model never invents numbers.
- **Nothing touches disk.** Uploads are read straight from the request into an **in‑memory DuckDB** database, held only for the session, and evicted from RAM on a TTL. This "in‑memory only" guarantee is central to the product's privacy promise.

---

## 2. Tech stack

| Layer | Tech |
|---|---|
| Web framework | Flask (Python) |
| Agent / orchestration | LangGraph + LangChain |
| LLM | Google Gemini (`gemini-2.5-flash`) via `langchain-google-genai` |
| Data engine | DuckDB (in‑memory), pandas, SQLAlchemy (`duckdb-engine`) |
| Analytics | numpy, statsmodels (Holt‑Winters / trend forecasting) |
| Spreadsheet reading | python-calamine (fast), openpyxl (fallback), fsspec |
| Charts | Apache ECharts (vendored offline at `static/vendor/echarts.min.js` — no CDN) |
| Auth | Auth0 (passwordless email OTP) + Authlib |
| Email delivery | Brevo (custom SMTP), sending domain `getdataagent.com` |
| Prod server | gunicorn (Linux) / waitress (cross‑platform) |

Python **3.12** (pinned in `.python-version`).

---

## 3. Project structure

```
sql-agent/
├── run.py                  # Entry point: web server (default) or --cli mode
├── Procfile                # Production start command (gunicorn, single worker)
├── requirements.txt
├── .python-version         # 3.12
├── .env                    # Secrets (gitignored — NEVER commit)
├── .env.example            # Template documenting every env var
├── CONTEXT.md              # This file
├── claude.md               # Engineering-discipline rules for AI assistants
│
├── src/
│   ├── core/               # Data + infrastructure
│   │   ├── config.py       # Loads .env, validates GEMINI_API_KEY
│   │   ├── llm.py          # init_model() -> Gemini chat model
│   │   ├── ingest.py       # Upload bytes -> cleaned in-memory DuckDB (+ security lockdown)
│   │   ├── analytics.py    # Computes KPIs, charts, forecasts, data profile (the numbers)
│   │   └── store.py        # Session-keyed in-memory dataset store + TTL janitor thread
│   │
│   ├── agent/              # The LangGraph SQL agent + analyst layer
│   │   ├── state.py        # AgentState (message graph state)
│   │   ├── graph.py        # Builds/compiles the agent; streams its trace
│   │   ├── nodes.py        # Graph nodes: list tables -> schema -> write SQL -> check -> run
│   │   ├── analyst.py      # LLM picks HOW to present (KPIs/chart/forecast/recs) — not the numbers
│   │   ├── planner.py      # Splits compound questions into independent analyses
│   │   └── pipeline.py     # Orchestrates: retrieve SQL -> real result set -> structured answer
│   │
│   └── web/
│       ├── app.py          # Flask app factory, routes, security headers, ProxyFix
│       └── auth.py         # Auth0 login + per-request allowlist enforcement
│
├── templates/
│   ├── index.html          # Single-page UI (upload, ask, stream, charts, tables)
│   └── denied.html         # "We couldn't sign you in" page (non-approved email)
│
└── static/vendor/
    └── echarts.min.js      # Offline charting library
```

---

## 4. How a question flows

1. **Upload** (`/upload`) → `ingest.py` reads the file into an in‑memory DuckDB, cleans messy sheets, profiles data quality. The connection is then **hardened** (see Security §7).
2. **Ask** (`/ask`, streams NDJSON) → `pipeline.analyze_events`:
   - `planner.py` splits a compound request into sections (else one analysis).
   - `graph.stream_agent_events` runs the SQL agent (list tables → read schema → write SQL → validate → run), streaming each step as a live trace.
   - The captured SQL is re‑run read‑only to get the real result set (with a guard that broadens an accidental single‑entity `LIMIT` slice).
   - `analyst.plan_analysis` (structured LLM call) decides which KPIs/chart/forecast/recommendations to show.
   - `analytics.py` computes every figure from the real rows.
   - A `result` event with the full payload streams to the browser.
3. **Store/eviction** → `store.py` keeps each session's dataset in RAM; a janitor thread disposes idle ones past the TTL, closing the engine and the DuckDB base connection to free memory.

---

## 5. Authentication & access control

**Login:** Auth0 **passwordless email OTP** via hosted Universal Login.
- Auth0 tenant: `dev-xpq8hkc8zksaq8r3.us.auth0.com` (friendly name "secure auth").
- Required tenant config: Authentication Profile = **Identifier First**; Email passwordless connection **assigned to the app**; the Username‑Password DB connection **disabled** for the app.
- Flow: `/login` → Auth0 → user enters email → gets a 6‑digit code → `/callback` verifies the ID token → checks the allowlist → sets a session. `/logout` clears the session and Auth0's.

**Access model: INVITE‑ONLY, enforced by the app** (`src/web/auth.py`).
- Approved addresses live in `ALLOWED_EMAILS` (and/or `ALLOWED_EMAIL_DOMAINS`) in `.env`.
- The allowlist is checked on **every request**, not just at login — so removing someone revokes access on their next click; a session can never outlive approval.
- **Fails closed:** if no allowlist and no `OPEN_SIGNUP=1` is set, nobody gets in.
- `OPEN_SIGNUP=1` exists for a public multi‑tenant mode (any verified email), but is **not** used — this app is invite‑only.
- Why app‑level and not Auth0‑managed: Auth0 **cannot create passwordless users from the dashboard** (API‑only), so the app allowlist is the practical control. A future "Manage Users" admin page will replace hand‑editing the env var.

Each user only ever sees **their own** uploaded data (per‑session in‑memory isolation), so the data stays private even though the app is multi‑user.

---

## 6. Email delivery

Login codes are sent through **Brevo** (custom SMTP), from **`noreply@getdataagent.com`**.

- Domain `getdataagent.com` is **authenticated in Brevo** (DKIM/SPF/DMARC records at Namecheap DNS), so codes land reliably in Gmail, Outlook, and corporate inboxes (e.g. bonn.in).
- **Gotcha learned:** sending from a free‑mail (`@gmail.com`) address fails corporate DMARC — an owned, authenticated domain is required.
- **Gotcha learned:** the Auth0 **passwordless email template has its own "From"** (it defaulted to `root@auth0.com`); it must be set to the verified sender too, separately from the Email Provider default.

---

## 7. Security hardening done

- **DuckDB lockdown** (`ingest.py`): after data loads, filesystem + extension access is disabled and the config locked (`disabled_filesystems`, `autoload/autoinstall` off, `lock_configuration`). This stops the LLM‑written SQL from ever reading server files (e.g. `read_csv_auto('.env')`) or installing extensions. Verified: in‑memory queries still work; file reads and config‑unlock are blocked.
- **Flask debug off by default** (`run.py`) — opt in only via `FLASK_DEBUG=1` locally. Never on in production.
- **Session secret** — random per‑process if `FLASK_SECRET` is unset; set it explicitly in production. Cookies are `HttpOnly` + `SameSite=Lax`, and `Secure` when `COOKIE_SECURE=1`.
- **Security headers** — `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy`.
- **ProxyFix** — trusts platform proxy headers so HTTPS callback URLs and client IPs are correct.
- **Secrets never committed** — `.env` is gitignored (verified never in git history); `.env.example` documents required vars.
- **Production server** — Flask dev server is not used in prod; `Procfile` runs gunicorn (single worker, threads, long timeout for streaming).

---

## 8. Environment variables

All live in `.env` (gitignored). See `.env.example` for the full template. **Never commit real values.**

| Variable | Purpose |
|---|---|
| `GEMINI_API_KEY` | Google Gemini key (required) |
| `FLASK_SECRET` | Signs session cookies (set in prod) |
| `AUTH0_DOMAIN` / `AUTH0_CLIENT_ID` / `AUTH0_CLIENT_SECRET` | Auth0 app credentials |
| `AUTH0_CONNECTION` | `email` — jump straight to the passwordless screen |
| `AUTH0_CALLBACK_URL` | Optional explicit callback (else derived) |
| `ALLOWED_EMAILS` | Comma‑separated approved addresses (invite‑only) |
| `ALLOWED_EMAIL_DOMAINS` | Optional approved domains |
| `OPEN_SIGNUP` | `1` = any verified email (public mode — unused here) |
| `COOKIE_SECURE` | `1` in production (HTTPS) |
| `PORT` / `HOST` | Bind address (platforms inject `PORT`) |
| `MAX_UPLOAD_MB` | Upload cap (default 200) |
| `DATASET_TTL_SECONDS` / `DATASET_SWEEP_SECONDS` | In‑memory dataset lifetime |

---

## 9. Running locally

```bash
# 1. Create/activate a venv, install deps
pip install -r requirements.txt

# 2. Create .env from the example and fill in the keys
#    (GEMINI_API_KEY, AUTH0_*, ALLOWED_EMAILS, FLASK_SECRET)

# 3. Run the web app
python run.py            # serves http://localhost:5000

# CLI mode (no web, one question):
python run.py --cli --file data.csv --query "total sales by region"
```

Auth is active only when `AUTH0_DOMAIN` is set. With it unset the app runs **without login** (local dev), logging a warning.

---

## 10. Deployment status & next steps

**Status:** auth + email + security are complete and working locally. **Not yet deployed.**

**To go live:**
1. Deploy to a host — **Render** recommended. Must be a **single instance / single worker** (all state is in‑memory: datasets + conversation memory). No horizontal autoscaling. Size RAM for uploads (~1–2 GB).
2. Point **getdataagent.com** at the host over HTTPS.
3. On the host: set all env vars, add the **production** Auth0 callback + logout URLs, set `COOKIE_SECURE=1`.
4. **Rotate the Auth0 client secret** — it was shared during setup; treat as exposed.
5. Build a **"Manage Users" admin page** so the owner adds/removes approved emails without editing env vars (target: ~500 users across companies, invite‑only).

**Do NOT deploy on serverless** (Vercel/Netlify/Lambda): it would lose in‑memory state between requests, can't hold large uploads, and breaks the streaming responses.

---

## 11. Glossary (use these exact terms)

- **Data Agent** — the product name (UI title, sender name).
- **Analyst layer** (`analyst.py`) — the LLM call that decides *how to present* an answer.
- **Analytics engine** (`analytics.py`) — Python that computes *the actual numbers*.
- **Dataset store** (`store.py`) — the in‑memory, session‑keyed holder of uploaded data.
- **Base connection** — the DuckDB connection that owns a session's in‑memory database; closing it frees the data.
- **Section** — one independent analysis a compound question is split into by the planner.
- **Allowlist** — the invite‑only set of approved login emails, enforced every request.

# Data Agent — AI data analyst over your spreadsheets

An AI **data analyst** for business owners, built on a LangGraph + Gemini SQL agent.
Upload an Excel/CSV file and ask anything in plain English. The analyst inspects the
schema, writes and validates the SQL, runs it, and then — **only when it genuinely
helps** — visualizes the answer, forecasts what's next, and recommends what to do.

It behaves like a real analyst who is a master of SQL but also knows when a chart, a
forecast, or a recommendation adds value — and stays concise when it doesn't.

Your data is held **in memory only** (in-memory DuckDB) and is **never written to
disk**. Idle datasets are automatically evicted from memory. Access is **invite-only**
behind passwordless email login, so only approved users can use it.

> 📖 For a full architectural reference (design decisions, data flow, glossary), see
> **[CONTEXT.md](CONTEXT.md)**.

## What it does

- **Text-to-SQL** — plain-English questions → validated, read-only SQL over your tables.
- **Multi-section reports** — a compound request ("identify the drivers, forecast
  performance, detect anomalies, segment the stores and rank priorities") is split into
  independent analyses, each answered in full and streamed as its own section. A focused
  question still gets a single, fast answer.
- **Charts** — bar / line / area / pie / scatter, chosen to fit the question and
  rendered interactively (offline, no CDN). Aggregation is done in Python from the real
  rows, so figures are never invented by the AI.
- **Forecasting** — real statistical forecasting (Holt-Winters seasonal → Holt trend →
  linear, chosen by data length) with a confidence band, whenever there's a time axis.
- **Recommendations** — 1–3 actionable, data-grounded insights, surfaced only when the
  data reveals something worth acting on.
- **Data quality** — every upload is profiled: missing values, duplicates, outliers,
  detected date/number columns, and a 0–100 health score.
- **Transparency** — an "Analysis steps" panel shows the exact SQL and each step.
- **Downloads** — export any chart as PNG and any result table as CSV.

### The trust principle

The language model decides **what** to present (which columns to chart, whether a
forecast is warranted, which metrics matter). Every **number** — chart values, forecasts,
KPIs, growth rates — is computed in Python (`src/core/analytics.py`) from the real query
results. A business owner never sees a figure hallucinated by a language model.

## How it works

1. **Upload** an `.xlsx`, `.xls`, or `.csv` — each sheet becomes a queryable table
   (`src/core/ingest.py`). Messy sheets are cleaned automatically (title rows, blank
   rows/columns, unnamed columns, numeric-looking text, and real date columns are typed).
   The file is profiled for data quality on the way in.
2. **Ask** a question in plain English.
3. The **SQL agent** runs: list tables → read schema → write SQL → validate → execute
   (`src/agent/`), capturing the exact query and its real result set.
4. The **analyst layer** (`src/agent/analyst.py`) plans the presentation, and the
   **analytics engine** (`src/core/analytics.py`) computes the chart, forecast, and KPIs
   from the real rows.
5. The UI **streams the trace** and renders a dashboard: KPIs, narrative, chart,
   forecast, recommendations, and a sortable table.

## Authentication & access control

Login is **passwordless email** via [Auth0](https://auth0.com) (a 6-digit code is emailed
each sign-in — no passwords to leak), and access is **invite-only**:

- Only emails on the app's allowlist (`ALLOWED_EMAILS` / `ALLOWED_EMAIL_DOMAINS`) can get
  in — everyone else is refused even after receiving a valid code.
- The allowlist is enforced on **every request**, not just at login, so removing someone
  revokes their access on their next click.
- **Fails closed:** with no allowlist and `OPEN_SIGNUP` unset, nobody can log in.
- Each user only ever sees **their own** in-memory data, so it's safe for multiple users.

Login emails are delivered through a custom provider (e.g. [Brevo](https://www.brevo.com))
sending from an authenticated domain, so codes land reliably in any inbox.
Auth is active only when `AUTH0_DOMAIN` is set; with it unset the app runs without login
for local development (and logs a warning).

## Security

- **DuckDB is locked down after ingest** — filesystem and extension access are disabled
  and the config is frozen, so the LLM-written SQL can never read server files or install
  extensions. In-memory queries still work; file reads are blocked.
- **Read-only agent** — no `INSERT`/`UPDATE`/`DELETE`/`DROP`.
- **Debug off by default** — the Flask debugger is never on unless `FLASK_DEBUG=1`.
- **Hardened session cookies** — `HttpOnly`, `SameSite=Lax`, and `Secure` (via
  `COOKIE_SECURE=1`); the session secret comes from `FLASK_SECRET`.
- **Security headers** — `X-Content-Type-Options`, `X-Frame-Options: DENY`,
  `Referrer-Policy`; `ProxyFix` for correct HTTPS URLs behind a platform proxy.
- **Secrets stay in `.env`** (gitignored) — never hardcoded, never committed.

## Structure

```
sql-agent/
├── run.py                  # entry point (web or CLI)
├── Procfile                # production start command (gunicorn, single worker)
├── requirements.txt
├── .python-version         # 3.12
├── .env.example            # template for every environment variable
├── CONTEXT.md              # full architectural reference
├── src/
│   ├── core/
│   │   ├── config.py       # GEMINI_API_KEY loading
│   │   ├── llm.py          # LLM initialization (Gemini)
│   │   ├── ingest.py       # Excel/CSV -> in-memory DuckDB (+ typing, profiling, lockdown)
│   │   ├── analytics.py    # profiling/quality, chart shaping, forecasting, KPIs
│   │   └── store.py        # in-memory dataset store + TTL eviction
│   ├── agent/
│   │   ├── state.py        # agent state
│   │   ├── nodes.py        # graph nodes (per-database factory)
│   │   ├── graph.py        # graph build + streaming events
│   │   ├── planner.py      # splits a compound request into independent analyses
│   │   ├── analyst.py      # structured "what to present" planner (selective)
│   │   └── pipeline.py     # retrieval -> real result set -> presentation (per section)
│   └── web/
│       ├── app.py          # Flask app (upload + streaming /ask) + security headers
│       └── auth.py         # Auth0 login + per-request allowlist enforcement
├── static/vendor/echarts.min.js   # vendored, offline charting library
└── templates/
    ├── index.html          # dashboard UI
    └── denied.html         # shown when a non-approved email tries to log in
```

## Setup

1. Create and activate a virtual environment:
   ```bash
   python -m venv venv
   # Windows: venv\Scripts\activate
   # macOS/Linux: source venv/bin/activate
   ```
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and fill in your values:
   ```env
   GEMINI_API_KEY=your_gemini_api_key

   # Session + auth (set for any real deployment)
   FLASK_SECRET=a-long-random-hex-string
   AUTH0_DOMAIN=your-tenant.us.auth0.com
   AUTH0_CLIENT_ID=your_client_id
   AUTH0_CLIENT_SECRET=your_client_secret
   AUTH0_CONNECTION=email

   # Invite-only allowlist (comma-separated)
   ALLOWED_EMAILS=you@example.com

   # Optional
   COOKIE_SECURE=1              # in production (HTTPS)
   MAX_UPLOAD_MB=200
   DATASET_TTL_SECONDS=1800
   ```
   See **[.env.example](.env.example)** for the full list. Auth is skipped locally if
   `AUTH0_DOMAIN` is left unset.

## Running

### Web (development)
```bash
python run.py
```
Open `http://localhost:5000`, sign in, upload a spreadsheet, and ask.

### CLI
```bash
python run.py --cli --file path/to/data.xlsx --query "What are the total sales by region?"
```

## Deployment

The app keeps all state **in memory** (datasets + conversation memory), so it must run as a
**single instance / single worker** — no horizontal autoscaling. The included `Procfile`
does this with gunicorn:

```
web: gunicorn --workers 1 --threads 8 --timeout 300 --pythonpath . --bind 0.0.0.0:$PORT "src.web.app:create_app()"
```

Recommended hosts: **Render**, **Railway**, or **Fly.io** — a persistent, always-on
process with ~1–2 GB RAM. **Do not use serverless** (Vercel/Netlify/Lambda): it would lose
the in-memory state between requests and cannot stream long responses. On the host, set all
env vars, add the production Auth0 callback/logout URLs, and set `COOKIE_SECURE=1`.

## Notes
- **In-memory only.** Uploads are read straight from the request stream; nothing touches disk.
- **Scale.** Uploads are capped at 200 MB (`MAX_UPLOAD_MB`) — roughly 3-4M CSV rows. Large
  CSVs are parsed by DuckDB directly into columnar storage rather than through pandas, so a
  1M-row file loads in ~2s and then occupies well under 100 MB while held. Queries over
  millions of rows return in tens of milliseconds. Excel is the slower format at any size;
  export to CSV for the largest files.
- **Offline charts.** ECharts is vendored locally, so the app works without internet.
- **Concurrency.** Each dataset uses per-thread DuckDB cursors, so concurrent read queries
  run in parallel. The agent is read-only (no DML).
- **Eviction.** A background janitor disposes datasets idle beyond `DATASET_TTL_SECONDS`
  (default 30 min); uploading a new file replaces the previous one immediately.

# CONTEXT.md — Data Agent

> The shared reference for this project. Read this before starting any task.
> (Referenced by `claude.md` §5.)

---

## 1. What this project is

**Data Agent** is an **AI data analyst for business owners** — not just a text‑to‑SQL tool.

A user uploads one or more Excel/CSV files and asks questions in plain English. The app:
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

1. **Upload** (`/upload`) → `ingest.py` reads the file(s) into an in‑memory DuckDB, cleans messy sheets, profiles data quality. The connection is then **hardened** (see Security §7). One upload may carry several files; they all load into the **same** database — every sheet of every file its own table — so a single question can join across them (see §13).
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

- **DuckDB lockdown** (`ingest.py`): after data loads, filesystem + extension access is disabled and the config locked (`disabled_filesystems`, `autoload/autoinstall` off, `lock_configuration`). This stops the LLM‑written SQL from ever reading server files (e.g. `read_csv_auto('.env')`) or installing extensions. Verified through a *cursor* (what the agent actually queries on): file reads, `COPY … TO`, `INSTALL`, `ATTACH` and config‑unlock all blocked; in‑memory queries unaffected.
- **Auth fails CLOSED** (`auth.py`): the app refuses to start unless `AUTH0_DOMAIN`, `AUTH0_CLIENT_ID`, `AUTH0_CLIENT_SECRET` and an access model (allowlist or `OPEN_SIGNUP`) are all set. Previously a missing `AUTH0_DOMAIN` silently made every route public. `ALLOW_NO_AUTH=1` is the explicit local‑dev escape hatch.
- **Narrative sanitized** (`app.py` `render_narrative`): the analyst's Markdown is LLM‑written and the LLM has read the uploaded spreadsheet, so a crafted cell can steer raw HTML into it. Python‑Markdown passes HTML through and the browser assigns it to `innerHTML`, so the rendered narrative is run through **nh3** against a tag allowlist. Verified end‑to‑end: an injected `<img src=x onerror=…>` reaches the narrative and is stripped before render.
- **Content‑Security‑Policy** — per‑request nonce on the page's own inline `<script>` tags, and `script-src` deliberately omits `'unsafe-inline'`, so injected event handlers cannot run even if sanitizing were bypassed. `style-src` keeps `'unsafe-inline'` because the page uses `style=""` attributes. HSTS is sent whenever `COOKIE_SECURE=1`.
- **SQL read‑only guard** (`agent/sqlguard.py`): a single shared check used both by the agent's `sql_db_query` tool and by the pipeline's result re‑run. Requires a read‑only leading keyword **and** exactly one statement — `SELECT 1; DROP TABLE t` passes a prefix test but DuckDB executes both halves. DuckDB has no read‑only mode for an in‑memory database, so this is where the guarantee lives.
- **Local redirects only** (`auth.py` callback) — `next` must start with `/` and must not be `//…` or `/\…`, which browsers follow off‑site.
- **Pinned dependencies** (`requirements.txt`) — every package is `==` pinned to the tested version. The previous `>=` ranges let a deploy resolve to a different major version (langchain, pandas) than was ever run.
- **Rate limiting** (`web/ratelimit.py`) — per‑user sliding‑window budgets on `/ask` and `/upload`, charged to the signed‑in email. Hand‑rolled for the same reason `store.py` is: one worker, all state in RAM. Over budget answers `429` (as one NDJSON `error` line the browser already renders) or flashes and redirects for form posts.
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
| `ALLOW_NO_AUTH` | `1` = run with NO login (local dev only; the app otherwise refuses to start without Auth0 config) |
| `COOKIE_SECURE` | `1` in production (HTTPS) — also enables HSTS |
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

**Known gaps (not blockers, but real):**
- **The LLM layer is untested.** `agent/`, `analyst.py`, `planner.py` and `pipeline.py` all need a live Gemini call, so the suite below deliberately does not cover them. `claude.md` §6's "even a simple eval" is still owed.
- **A restart drops every session.** All state is in RAM by design, so a deploy or crash loses every user's uploaded dataset and conversation. Expected, but users see it as data loss — worth a UI message.
- **Accepted coercion ambiguity.** A column where every value looks like `N,NNN` (e.g. store codes `101,205`, or European 3‑decimal rates) is read as a thousands‑separated number. See §12.

**Do NOT deploy on serverless** (Vercel/Netlify/Lambda): it would lose in‑memory state between requests, can't hold large uploads, and breaks the streaming responses.

---

## 11. Tests & CI

```bash
pip install -r requirements-dev.txt
pytest
```

242 tests in `tests/`, no network and no API key required — `conftest.py` neutralizes `load_dotenv`, supplies a fake `GEMINI_API_KEY` (the real one is never needed), and blocks `socket.connect` so a stray test fails instead of hanging on Auth0's discovery endpoint. `.github/workflows/ci.yml` runs them on every push and PR against `.python-version`.

**These are regression guards, not decoration**, and that is verified rather than assumed: each fix was individually reverted and the matching test confirmed to turn red — 20 mutations, 20 caught. That exercise is worth repeating after any change here, because it is what found the three tests that could not fail (an isolation check asserting `dataset_store.get(None)`, a rate-limit check that passed with the bug it named, and a CSP scan that only ever saw the empty page).

Two rules that follow from that, for anyone adding tests here:
- Assert the **specific** wrong state, not its complement. `assert kind != "numeric"` let a column silently become a *date*; `assert kind == "categorical"` catches it.
- Assert the fixture actually built what you think. Half these holes were vacuous setup, not wrong logic.

Not covered, deliberately: everything needing a live Gemini call (`agent/`, `analyst.py`, `planner.py`, `pipeline.py`).

---

## 12. Numbers written as text

Business spreadsheets store money as text: `1,234`, `12,34,567.00`. `_clean_dataframe` converts these **only when every comma‑bearing value in the column matches a strict, anchored grammar** (`_GROUPED_NUMBER`) — 3‑digit groups, or the Indian lakh grouping. The existing all‑non‑null‑must‑parse rule still applies on top.

The strictness is the whole point. A plain `.replace(",", "")` was measured to convert `1.234,56` → `1.23456`, `1,2,3` → `123`, `36,38,40` → `363840` and `0,987` → `987`, all of which pass an "every value parses" check because such columns are uniformly formatted. Deliberately **not** handled: currency symbols, `(1,234)` accounting negatives, unit suffixes.

**Accepted residual:** a column where every value is exactly `N,NNN` is genuinely ambiguous — store codes `101,205` and European 3‑decimal rates both read as thousands. To eliminate it, additionally require some value to carry two separators or a `.` decimal; that also rejects the common case (`1,234 / 2,500 / 8,910`), which is why it was not done. Revisit if a European customer is onboarded.

Related fix in `analytics._looks_datetime`: digits joined by commas are no longer treated as dates. `pd.to_datetime("1,234")` returns year 234, so a revenue column of `1,234 / 2,500 / …` was previously typed `datetime`, profiled as a date column, and offered to the user as a forecastable time axis.

---

## 13. Several files in one upload

`/upload` accepts a multi-file selection (`<input … multiple>`, every file posted under the same `file` field, read with `request.files.getlist`). All of them load into **one** in-memory DuckDB database — every sheet of every file its own table — so a single question can join across files.

- **Table names are allocated once per upload, not per file** (`ingest._TableNamer`). Two workbooks that both contain a `Sheet1`, or two CSVs both named `data.csv`, sanitize to the same identifier, and the loader's `CREATE OR REPLACE` would silently overwrite the first file's rows with the second's. The second file's table becomes `sheet1_2`. This is the one non-obvious part of the feature and the reason the namer is not created inside the loop.
- **One unreadable file fails the whole upload**, with the filename in the message. A partial load is worse than a rejection: the user would get real-looking numbers computed from data that is quietly missing. Readers raise about bytes (`No columns to parse from file`), so `ingest_files` re-raises with the filename attached.
- **Files are read one at a time.** `ingest_files` consumes a lazy `(data, filename)` iterable and `/upload` yields `file.read()` per file, so only the file being parsed is held as raw bytes on top of the tables already built — not the whole batch.
- **The upload cap is a total.** `MAX_UPLOAD_MB` (default 200) is Flask's `MAX_CONTENT_LENGTH`, which applies to the entire request body, so it bounds the combined size of the selection. That is the limit that matters anyway, since every file in the batch lives in one session's RAM together.
- **The pandas/DuckDB threshold stays per file** (`_STREAM_THRESHOLD_BYTES`, 25 MB). A 200 MB upload split into ten 20 MB CSVs therefore takes the pandas path ten times rather than DuckDB's streaming path once — slower to load, but lower peak memory (see §14).

## 14. Measured capacity

Business-shaped CSV (date, 2 text, 2 numeric columns), measured on an 8 GB Windows dev machine. `peak` is the transient high-water mark during ingest; `held` is DuckDB's own accounting for the loaded tables, which is what a session actually costs for its TTL. Read `peak` as ±15% — the same 100 MB file measures 689 MB in one run and 806 MB in the next, depending on what the allocator already had. `held` is stable.

Do not measure `held` as an RSS delta: freed pages are not returned to the OS, so RSS-after-minus-before reported 8 MB for a dataset DuckDB puts at 325 MB.

| Upload | Rows | Load | Peak RAM | Held |
|---|---|---|---|---|
| 20 MB CSV | 564k | 3.9 s | 164 MB | 33 MB |
| 50 MB CSV | 1.41M | 1.9 s | 379 MB | 82 MB |
| 100 MB CSV | 2.82M | 3.9 s | 689 MB | 163 MB |
| 200 MB CSV (the cap) | 5.64M | 8.3 s | 1,544 MB | 325 MB |

Rules of thumb: **peak ≈ 7× the upload, held ≈ 1.6×**, and group-by queries stay under ~50 ms at 5.6M rows. So an upload at the default 200 MB cap transiently needs **~1.5 GB** — consistent with §10's "size RAM for uploads (~1–2 GB)", but note it is per *concurrent* uploader, since ingest runs inside the request. A 2 GB instance serves one 200 MB upload comfortably and two at once not at all; lower `MAX_UPLOAD_MB` rather than trusting the cap to protect the worker.

Peak is driven by the **largest single table**, not the upload total: profiling pulls each table back as a pandas frame one at a time (`_LazyFrames`). So splitting the same data across several files makes an upload *cheaper* in RAM, not dearer — the same 102 MB / 2.82M rows:

| Upload | Tables | Load | Peak RAM | Held |
|---|---|---|---|---|
| 1 × 100 MB | 1 | 3.5 s | 806 MB | 163 MB |
| 2 × 50 MB | 2 | 3.8 s | 577 MB | 164 MB |
| 4 × 25 MB | 4 | 4.5 s | 347 MB | 166 MB |
| 10 × 10 MB | 10 | 18.8 s | 229 MB | 179 MB |
| 25 × 4 MB | 25 | 20.5 s | 196 MB | 172 MB |

The load-time cliff between 25 MB and 10 MB files is `_STREAM_THRESHOLD_BYTES`: below it every file takes the pandas path. Hence the 50 MB file in the first table loading *faster* than the 20 MB one. Multi-file uploads trade ~5× load time for ~4× lower peak; both are acceptable, and neither needs the user to know.

### Excel is the real ceiling, not CSV

`.xlsx` has **no streaming path** — it always goes through pandas with `dtype=object` — and it is a *compressed* format, so a megabyte of it holds far more rows than a megabyte of CSV. Both effects push the same way:

| Upload | Rows | Load | Peak RAM | Held |
|---|---|---|---|---|
| 3.0 MB xlsx | 100k | 1.5 s | 66 MB | 6 MB |
| 11.9 MB xlsx | 400k | 6.3 s | 272 MB | 23 MB |
| 29.8 MB xlsx | 1.00M | 14.8 s | 718 MB | 57 MB |
| 17.9 MB xlsx, 3 sheets | 600k (3×200k) | 10.4 s | 194 MB | 36 MB |

**Peak ≈ 24× the .xlsx size** for a single sheet, against ~7× for CSV, and the ratio holds across all three single-sheet sizes. So `MAX_UPLOAD_MB=200` is sized for CSV and is *not* a safe bound for Excel: a 200 MB single-sheet workbook would want roughly **4.8 GB** and OOM the worker. The practical ceiling for one sheet inside ~1.5 GB is about **60 MB / 2M rows**.

The last row is the same "largest single table" effect as the multi-file table above, now *within* one workbook: 600k rows across three sheets peaks at 194 MB where 1M rows in one sheet peaks at 718 MB — 0.32 vs 0.72 KB/row. Many sheets, or many files, are the cheap shape; one enormous sheet is the expensive one.

The cap cannot currently distinguish the two — `MAX_CONTENT_LENGTH` is one number for the whole request. If Excel uploads at that scale are expected, add a per-extension check in `/upload` rather than lowering `MAX_UPLOAD_MB` for everyone. Not done yet; no user has hit it.

## 15. Glossary (use these exact terms)

- **Data Agent** — the product name (UI title, sender name).
- **Analyst layer** (`analyst.py`) — the LLM call that decides *how to present* an answer.
- **Analytics engine** (`analytics.py`) — Python that computes *the actual numbers*.
- **Dataset store** (`store.py`) — the in‑memory, session‑keyed holder of uploaded data.
- **Base connection** — the DuckDB connection that owns a session's in‑memory database; closing it frees the data.
- **Section** — one independent analysis a compound question is split into by the planner.
- **Allowlist** — the invite‑only set of approved login emails, enforced every request.

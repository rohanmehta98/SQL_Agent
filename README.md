# Data Analyst — AI analytics over your spreadsheets

An AI **data analyst** for business owners, built on a LangGraph + Gemini SQL agent.
Upload an Excel/CSV file and ask anything in plain English. The analyst inspects the
schema, writes and validates the SQL, runs it, and then — **only when it genuinely
helps** — visualizes the answer, forecasts what's next, and recommends what to do.

It behaves like a real analyst who is a master of SQL but also knows when a chart, a
forecast, or a recommendation adds value — and stays concise when it doesn't.

Your data is held **in memory only** (in-memory DuckDB) and is **never written to
disk**. Idle datasets are automatically evicted from memory.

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

## Structure

```
sql-agent/
├── src/
│   ├── core/
│   │   ├── config.py      # GEMINI_API_KEY loading
│   │   ├── llm.py         # LLM initialization (Gemini)
│   │   ├── ingest.py      # Excel/CSV -> in-memory DuckDB (+ date typing, profiling)
│   │   ├── analytics.py   # profiling/quality, chart shaping, forecasting, KPIs
│   │   └── store.py       # in-memory dataset store + TTL eviction
│   ├── agent/
│   │   ├── state.py       # agent state
│   │   ├── nodes.py       # graph nodes (per-database factory)
│   │   ├── graph.py       # graph build + streaming events
│   │   ├── planner.py     # splits a compound request into independent analyses
│   │   ├── analyst.py     # structured "what to present" planner (selective)
│   │   └── pipeline.py    # retrieval -> real result set -> presentation (per section)
│   └── web/
│       └── app.py         # Flask app (upload + streaming /ask)
├── static/vendor/echarts.min.js   # vendored, offline charting library
├── templates/index.html   # dashboard UI
├── requirements.txt
└── run.py                 # entry point (web or CLI)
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
3. Add your Gemini API key to a `.env` file:
   ```env
   GEMINI_API_KEY=your_gemini_api_key
   # Optional (recommended for real use): FLASK_SECRET=some-random-string
   # Optional: DATASET_TTL_SECONDS=1800   DATASET_SWEEP_SECONDS=300
   ```

## Running

### Web
```bash
python run.py
```
Open `http://localhost:5000`, upload a spreadsheet, and ask.

### CLI
```bash
python run.py --cli --file path/to/data.xlsx --query "What are the total sales by region?"
```

## Notes
- **In-memory only.** Uploads are read straight from the request stream; nothing touches disk.
- **Offline charts.** ECharts is vendored locally, so the app works without internet.
- **Concurrency.** Each dataset uses per-thread DuckDB cursors, so concurrent read queries
  run in parallel. The agent is read-only (no DML).
- **Eviction.** A background janitor disposes datasets idle beyond `DATASET_TTL_SECONDS`
  (default 30 min); uploading a new file replaces the previous one immediately.

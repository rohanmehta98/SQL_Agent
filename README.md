# Data Agent — Text-to-SQL over your spreadsheets

A LangGraph + Gemini SQL agent that answers plain-English questions about **your own
Excel/CSV files**. Upload a file, ask a question, and the agent inspects the schema,
writes the SQL, validates it, runs it, and streams its "thinking" live before showing a
structured answer.

Your data is held **in memory only** (in-memory DuckDB) and is **never written to disk**.
Idle datasets are automatically evicted from memory.

## How it works

1. **Upload** an `.xlsx`, `.xls`, or `.csv` — each sheet becomes a queryable table
   (`src/core/ingest.py`). Messy sheets are cleaned automatically (title rows, blank
   rows/columns, unnamed columns, and numeric-looking text are handled).
2. **Ask** a question in plain English.
3. The **LangGraph agent** runs: list tables → read schema → write SQL → validate → execute
   → answer (`src/agent/`).
4. The web UI **streams the trace** (each step + the generated SQL) and then renders a
   well-structured Markdown answer.

## Structure

```
sql-agent/
├── src/
│   ├── core/
│   │   ├── config.py     # GEMINI_API_KEY loading
│   │   ├── llm.py        # LLM initialization (Gemini)
│   │   ├── ingest.py     # Excel/CSV -> in-memory DuckDB (per-thread cursors)
│   │   └── store.py      # in-memory dataset store + TTL eviction (cleanup job)
│   ├── agent/
│   │   ├── state.py      # agent state
│   │   ├── nodes.py      # graph nodes (per-database factory)
│   │   └── graph.py      # graph build + streaming events
│   └── web/
│       └── app.py        # Flask app (upload + streaming /ask)
├── templates/index.html  # UI (upload, live thinking trace, structured answer)
├── requirements.txt
└── run.py                # entry point (web or CLI)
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
- **Concurrency.** Each dataset uses per-thread DuckDB cursors, so concurrent read queries run
  in parallel. The agent is read-only (no DML).
- **Eviction.** A background janitor disposes datasets idle beyond `DATASET_TTL_SECONDS`
  (default 30 min); uploading a new file replaces the previous one immediately.

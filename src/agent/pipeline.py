"""Analyst pipeline: retrieval → real result set → structured presentation.

For each analysis:

1. Run the existing LangGraph SQL agent to retrieve data, re-emitting its trace
   as ``step`` events and capturing the exact SQL it executed.
2. Re-run that SQL directly against the in-memory DuckDB to get the real result
   set as a DataFrame (read-only; guarded to SELECT-style statements), first
   neutralizing an accidental single-entity slice (see ``_broaden_if_biased``).
3. Ask the analyst layer for a presentation plan and compute every figure
   (chart, forecast, KPIs) from the real rows.
4. Emit a ``result`` event with the full structured payload for the UI.

A focused question runs exactly one such analysis. A compound request ("forecast
sales, segment the stores, detect anomalies and rank priorities") cannot be
expressed as one SQL query, so ``analyze_events`` asks the planner to split it
into independent sections and runs the above once per section, streaming each as
its own ``result``. Planning is gated by a cheap heuristic and fails safe, so
ordinary questions keep the original single-analysis path exactly.

The inner agent's own Markdown answer is kept only as a fallback narrative for
the case where no tabular result could be recovered.
"""
from __future__ import annotations

import re

from src.agent.graph import stream_agent_events
from src.agent.analyst import plan_analysis, render_plan
from src.agent.planner import looks_multipart, plan_sections
from src.core import analytics
from src.core.llm import init_model

# Only ever re-run read-only statements against the dataset.
_READONLY_OK = re.compile(r"^\s*(select|with|pragma|explain|describe|show)\b", re.IGNORECASE)

# Rows sent to the browser table (analytics still uses the full result set).
_TABLE_DISPLAY_LIMIT = 200

# Signals that a query is intentionally scoped/ranked/aggregated (leave it alone).
_HAS_WHERE = re.compile(r"\bWHERE\b", re.IGNORECASE)
_HAS_GROUP = re.compile(r"\bGROUP\s+BY\b", re.IGNORECASE)
_HAS_ORDER = re.compile(r"\bORDER\s+BY\b", re.IGNORECASE)
_HAS_AGG = re.compile(
    r"\b(?:SUM|AVG|COUNT|MIN|MAX|MEDIAN|STDDEV\w*|VAR\w*|VARIANCE|MODE|"
    r"APPROX_COUNT_DISTINCT|QUANTILE\w*)\s*\(",
    re.IGNORECASE,
)
# A trailing "LIMIT n [%] [OFFSET m]" that caps a raw listing.
_TRAILING_LIMIT = re.compile(r"\bLIMIT\s+\d+\s*%?\s*(?:OFFSET\s+\d+\s*)?$", re.IGNORECASE)


def _run_sql_df(base, sql: str):
    """Execute a captured SELECT on a fresh cursor and return a DataFrame."""
    if not sql or not _READONLY_OK.match(sql):
        return None
    try:
        cur = base.cursor()
        try:
            return cur.execute(sql).fetchdf()
        finally:
            cur.close()
    except Exception:
        return None


def _broaden_if_biased(sql: str):
    """Neutralize the "sorted file + bare LIMIT = hidden single-entity filter" trap.

    Uploaded spreadsheets are stored in their original row order, which is usually
    clustered by an id column (e.g. all of Store 1's weeks, then Store 2's). A raw
    listing capped only by ``LIMIT n`` — no WHERE, no ORDER BY — therefore returns
    rows in physical order, i.e. just the first store/region, even though the SQL
    shows no filter. Feeding that slice to the analytics layer scopes every KPI,
    chart and forecast to one entity.

    So: if the final query is a raw listing whose ONLY narrowing is a trailing
    LIMIT, drop the LIMIT so analysis covers the whole table. Anything with an
    intentional WHERE / ORDER BY (a real top-N) / GROUP BY / aggregate is left
    exactly as written. Returns ``(sql_to_run, was_broadened)``.
    """
    if not sql:
        return sql, False
    stripped = sql.strip().rstrip(";").rstrip()
    if (_HAS_WHERE.search(stripped) or _HAS_GROUP.search(stripped)
            or _HAS_ORDER.search(stripped) or _HAS_AGG.search(stripped)):
        return sql, False
    match = _TRAILING_LIMIT.search(stripped)
    if not match:
        return sql, False
    return stripped[: match.start()].rstrip(), True


def _dataset_summary(entry) -> str:
    """Compact schema description used to ground the planner's sub-questions."""
    profile_tables = (getattr(entry, "profile", None) or {}).get("tables", {})
    parts = []
    for tname, rows in (getattr(entry, "tables", None) or {}).items():
        cols = profile_tables.get(tname, {}).get("columns", [])
        listed = ", ".join(f"{c['name']} ({c['kind']})" for c in cols[:40])
        parts.append(f"Table {tname} ({rows} rows): {listed or 'columns unavailable'}")
    return "\n".join(parts) or "(schema unavailable)"


def _analyze_one(entry, question: str, thread_id: str, history):
    """Yield the ``step`` trace then one ``result`` event for ONE focused analysis.

    This is the original single-analysis pipeline, unchanged in behaviour; it is
    factored out so a multi-part request can run it once per section.
    """
    steps: list[dict] = []
    last_sql = None
    fallback_narrative = ""

    # 1) Retrieval — reuse the SQL agent, capture its trace + final SQL.
    try:
        for event in stream_agent_events(entry.agent, question, thread_id=thread_id):
            etype = event.get("type")
            if etype == "step":
                if event.get("sql"):
                    last_sql = event["sql"]
                steps.append({
                    "label": event.get("label"),
                    "sql": event.get("sql"),
                    "detail": event.get("detail"),
                })
                yield event
            elif etype == "final":
                fallback_narrative = event.get("markdown", "") or fallback_narrative
            # token/done from the inner agent are intentionally dropped here.
    except Exception as exc:
        yield {"type": "error", "message": f"Query failed: {exc}"}
        return

    # 2) Recover the real result set for analytics, de-biasing an accidental
    #    single-entity slice (a bare LIMIT on an entity-sorted table).
    yield {"type": "step", "node": "analyze", "label": "Analyzing the results"}
    analysis_sql, broadened = _broaden_if_biased(last_sql)
    df = _run_sql_df(entry.base, analysis_sql)
    if broadened and df is not None and not df.empty:
        yield {
            "type": "step", "node": "scope", "label": "Broadening to the full dataset",
            "detail": "The query's row limit would have restricted analysis to just the "
                      "first group (e.g. one store); analyzing all rows instead.",
        }
        steps.append({
            "label": "Broadening to the full dataset", "sql": analysis_sql,
            "detail": "Removed a bare LIMIT so the answer covers every group, not the "
                      "first rows of a sorted file.",
        })

    # 3) Compose the answer.
    try:
        if df is None or df.empty:
            payload = {
                "headline": "",
                "narrative": fallback_narrative or "The query returned no rows.",
                "kpis": [],
                "chart": None,
                "forecast": None,
                "recommendations": [],
                "table": None,
                "sql": last_sql,
                "steps": steps,
            }
        else:
            yield {"type": "step", "node": "compose", "label": "Composing insights & visuals"}
            model = init_model()
            plan = plan_analysis(model, question, analysis_sql, df, history=history)
            rendered = render_plan(plan, df)
            if not rendered.get("narrative"):
                rendered["narrative"] = fallback_narrative
            payload = {
                **rendered,
                "table": analytics.dataframe_to_records(df, limit=_TABLE_DISPLAY_LIMIT),
                "sql": analysis_sql,
                "steps": steps,
            }
        yield {"type": "result", "payload": payload}
    except Exception as exc:
        yield {"type": "error", "message": f"Could not compose the answer: {exc}"}


def analyze_events(entry, question: str, thread_id: str = "web", history=None):
    """Yield NDJSON-ready events: ``step`` trace, one ``result`` per analysis, ``done``.

    A focused question runs exactly one analysis on ``thread_id`` — identical to
    the original behaviour, including multi-turn follow-up memory. A compound
    request ("forecast, segment stores, detect anomalies and rank priorities")
    is split by the planner into independent sections, each answered in full and
    streamed as its own ``result`` event carrying ``payload["section"]``.

    Each section runs on its OWN agent thread so it genuinely re-queries its own
    data instead of reusing a sibling section's result set. Any planner failure
    degrades to the single-analysis path, so this can never break normal answers.
    """
    sections = [{"title": "", "question": question}]
    if looks_multipart(question):
        try:
            sections = plan_sections(init_model(), question, _dataset_summary(entry)) or sections
        except Exception:
            sections = [{"title": "", "question": question}]

    total = len(sections)
    if total > 1:
        yield {
            "type": "step", "node": "plan",
            "label": f"Planning {total} analyses to cover your request",
            "detail": " · ".join(s["title"] or s["question"][:40] for s in sections),
        }

    # Fresh sub-threads per turn so sections never inherit each other's context.
    turn_key = len(history or [])
    for index, section in enumerate(sections):
        sub_thread = thread_id if total == 1 else f"{thread_id}:s{index}:{turn_key}"
        if total > 1:
            yield {
                "type": "step", "node": "section",
                "label": f"Analysis {index + 1} of {total}: {section['title'] or 'Analysis'}",
            }
        try:
            for event in _analyze_one(entry, section["question"], sub_thread, history):
                if event.get("type") == "result" and total > 1:
                    event["payload"]["section"] = {
                        "index": index + 1, "total": total,
                        "title": section["title"] or f"Analysis {index + 1}",
                        "question": section["question"],
                    }
                yield event
        except Exception as exc:
            # One failed section must not abort the rest of the report.
            yield {"type": "error", "message": f"'{section['title'] or 'Analysis'}' failed: {exc}"}

    yield {"type": "done"}

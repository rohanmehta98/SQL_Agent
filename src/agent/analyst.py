"""The analyst synthesis layer — decides *what* to present, not the numbers.

After the SQL agent has retrieved the real result set, this layer makes one
structured LLM call that acts like a seasoned data analyst deciding how to
present the answer:

* a plain-language ``headline`` + ``narrative`` for a business owner,
* which headline **KPIs** matter for this question,
* whether a **chart** genuinely helps (and which columns to plot),
* whether a **forecast** is warranted (only with a real time axis),
* whether **recommendations** add value — *only when the data reveals something
  worth acting on*, never as filler.

The model only chooses columns and framing; ``src/core/analytics.py`` computes
every actual figure from the real rows. If the structured call fails for any
reason we fall back to a plain narrative so the user always gets an answer.
"""
from __future__ import annotations

from typing import List, Literal, Optional

import pandas as pd
from pydantic import BaseModel, Field

from src.core import analytics

_AGG = Literal["sum", "mean", "median", "min", "max", "count", "count_distinct"]


class KpiSpec(BaseModel):
    label: str = Field(description="Short business label, e.g. 'Total Revenue'.")
    column: str = Field(description="Exact column name from the result set.")
    agg: _AGG = "sum"


class ChartSpec(BaseModel):
    type: Literal["bar", "line", "area", "pie", "scatter"]
    x: str = Field(description="Category or time column (exact name).")
    y: List[str] = Field(description="One or more numeric value columns (exact names).")
    series: Optional[str] = Field(
        default=None, description="Optional column to split into multiple series."
    )
    agg: _AGG = "sum"
    sort: Literal["asc", "desc", "none"] = "desc"
    title: str = ""
    rationale: str = Field(default="", description="One line: why this chart helps.")


class ForecastSpec(BaseModel):
    date_column: str = Field(description="Exact date/time column to project along.")
    value_column: str = Field(description="Exact numeric column to forecast.")
    periods: int = Field(default=6, ge=1, le=36)
    agg: Literal["sum", "mean"] = "sum"
    reason: str = Field(default="", description="One line: why a forecast is useful here.")


class Recommendation(BaseModel):
    title: str = Field(description="Short, action-oriented headline.")
    detail: str = Field(description="1-2 sentences grounded in the data.")


class AnalystPlan(BaseModel):
    """The analyst's presentation plan for one answered question."""

    headline: str = Field(description="One-sentence direct answer to the question.")
    narrative: str = Field(
        description="Concise Markdown explanation for a business owner. Lead with the "
        "answer; use bold/bullets. Do NOT restate raw SQL."
    )
    kpis: List[KpiSpec] = Field(
        default_factory=list,
        description="0-4 headline metrics worth surfacing for THIS question.",
    )
    chart: Optional[ChartSpec] = Field(
        default=None,
        description="A chart ONLY if it makes the answer clearer (comparison, trend, "
        "composition, distribution). Null for simple lookups or single values.",
    )
    forecast: Optional[ForecastSpec] = Field(
        default=None,
        description="A forecast ONLY when there is a real date column with enough "
        "history AND projecting forward is useful. Null otherwise.",
    )
    recommendations: List[Recommendation] = Field(
        default_factory=list,
        description="0-3 actionable insights ONLY when the data reveals something worth "
        "acting on (concentration, decline, anomaly, imbalance). Empty for plain lookups.",
    )


SYSTEM_PROMPT = """You are a senior data analyst and SQL expert advising a business owner.
You have already run a SQL query and have its real result set. Decide how to present
the answer clearly and honestly.

Principles:
- Be SELECTIVE. Add a chart, forecast, or recommendation ONLY when it genuinely helps
  THIS question. A simple lookup ("how many rows?", "what is X?") needs just a headline
  and short narrative — no chart, no forecast, no recommendations.
- Never invent numbers. You only choose columns and framing; the system computes all
  figures from the real rows.
- Use EXACT column names from the result set. Only reference columns that exist.
- Charts: bar for comparing categories, line/area for trends over time, pie for
  composition (few slices), scatter for relationships. Pick the value column(s) that
  answer the question. Skip charts when the result is a single number or 1-2 rows.
- Forecast: only if a date/time column is present with enough history and the question
  is about trends or the future. Otherwise leave it null.
- Recommendations: only real, data-grounded, actionable insights. If nothing stands out,
  return an empty list. Do not pad.
- Narrative: plain business English, lead with the answer, Markdown formatting.
- IMPORTANT — do NOT assert a specific future direction (e.g. "revenue will keep growing")
  in the narrative when you request a forecast. The forecast is computed separately by a
  real statistical model and shown in its own section; describe the historical answer and
  say the projection is shown in the forecast below. This prevents your words from
  contradicting the computed numbers.
"""


def _describe_dataframe(df: pd.DataFrame, max_rows: int = 20) -> str:
    """Compact, token-cheap description of the result set for the planner."""
    lines = [f"Result set: {len(df)} row(s), {len(df.columns)} column(s)."]
    lines.append("Columns:")
    for col in df.columns:
        s = df[col]
        kind = analytics.column_kind(s, str(col))
        detail = f"  - {col} ({kind}"
        if kind == "numeric":
            vals = pd.to_numeric(s, errors="coerce").dropna()
            if not vals.empty:
                detail += f", min={analytics.format_number(vals.min())}, " \
                          f"max={analytics.format_number(vals.max())}"
        elif kind == "datetime":
            dts = analytics._to_datetime(s).dropna()
            if not dts.empty:
                detail += f", {dts.min().date()} → {dts.max().date()}"
        elif kind == "categorical":
            tops = s.dropna().astype(str).value_counts().head(5).index.tolist()
            detail += f", e.g. {', '.join(tops)}"
        detail += ")"
        lines.append(detail)

    lines.append("\nSample rows (first %d):" % min(max_rows, len(df)))
    try:
        lines.append(df.head(max_rows).to_csv(index=False).strip())
    except Exception:
        lines.append(str(df.head(max_rows)))
    return "\n".join(lines)


def plan_analysis(model, question: str, sql: str, df: pd.DataFrame, history=None) -> dict:
    """Ask the analyst LLM for a presentation plan. Always returns a dict.

    ``history`` is a list of the user's recent questions in this conversation,
    used so a follow-up ("now break that down by region") reads coherently.
    Falls back to a plain narrative (no chart/forecast/recs) if structured output
    fails, so the caller can always render *something*.
    """
    context = _describe_dataframe(df)
    convo = ""
    if history:
        recent = [str(q) for q in history if str(q).strip()][-3:]
        if recent:
            convo = "Earlier in this conversation the user asked:\n" + \
                "\n".join(f"- {q}" for q in recent) + \
                "\nTreat the current question as a possible follow-up.\n\n"
    user_prompt = (
        f"{convo}"
        f"Current question from the business owner:\n{question}\n\n"
        f"SQL that was run:\n{sql or '(not captured)'}\n\n"
        f"{context}\n\n"
        "Produce the presentation plan."
    )
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    try:
        planner = model.with_structured_output(AnalystPlan)
        plan: AnalystPlan = planner.invoke(messages)
        return plan.model_dump()
    except Exception:
        # Fallback: a plain narrative so the user still gets a real answer.
        try:
            text = model.invoke(messages)
            content = getattr(text, "content", None)
            narrative = content if isinstance(content, str) else str(content)
        except Exception:
            narrative = "Here are the results of your query."
        return {
            "headline": "",
            "narrative": narrative,
            "kpis": [],
            "chart": None,
            "forecast": None,
            "recommendations": [],
        }


def render_plan(plan: dict, df: pd.DataFrame) -> dict:
    """Turn a plan + the real result set into the final structured payload.

    This is where the *numbers* are computed (charts, forecast, KPIs) from real
    rows — the LLM never produces figures.
    """
    kpis = analytics.compute_kpis(df, plan.get("kpis") or [])

    chart = None
    if plan.get("chart"):
        chart = analytics.build_chart(df, plan["chart"])

    forecast = None
    fspec = plan.get("forecast")
    if fspec:
        forecast = analytics.forecast_series(
            df,
            date_col=fspec.get("date_column"),
            value_col=fspec.get("value_column"),
            periods=fspec.get("periods", 6),
            agg=fspec.get("agg", "sum"),
        )
        if forecast and fspec.get("reason"):
            forecast["reason"] = fspec["reason"]

    return {
        "headline": plan.get("headline", ""),
        "narrative": plan.get("narrative", ""),
        "kpis": kpis,
        "chart": chart,
        "forecast": forecast,
        "recommendations": plan.get("recommendations") or [],
    }

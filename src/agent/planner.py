"""Split a broad request into the minimum set of independent analyses.

A single SQL query can answer "what were sales by region?" — but not "forecast
sales, segment the stores, detect anomalies and rank investment priorities".
Asking one query to do all of that makes the agent pick a single facet and drop
the rest. This module decides whether a request genuinely needs several separate
analyses and, if so, splits it into focused sub-questions the existing analyst
pipeline can each answer properly.

Two guards keep this cheap and safe:

* A **local heuristic gate** (`looks_multipart`) means simple questions never pay
  for a planner LLM call — they take the original single-analysis fast path.
* Every failure path returns a single section containing the original question,
  so a planner problem can never break normal answering.
"""
from __future__ import annotations

from typing import List

from pydantic import BaseModel, Field

# Hard ceiling: a report longer than this stops being useful (and each section costs
# a full agent round-trip, so this also bounds how long a broad request can take).
MAX_SECTIONS = 4

# Words that signal a distinct analytical intent. Several distinct intents in one
# sentence is the signal that a request may need more than one analysis.
_INTENT_WORDS = (
    "forecast", "predict", "project", "trend", "anomal", "outlier", "unusual",
    "segment", "cluster", "rank", "priorit", "correlat", "sensitiv", "driver",
    "compare", "comparison", "breakdown", "distribution", "summar", "recommend",
    "overview", "framework", "dashboard", "kpi", "insight", "seasonal", "growth",
    "performance", "detect", "identif",
)


def looks_multipart(question: str) -> bool:
    """Cheap local check: is this request plausibly asking for several analyses?

    Deliberately conservative — when in doubt we take the single-analysis fast
    path, which is what the app has always done.
    """
    q = (question or "").lower()
    hits = sum(1 for word in _INTENT_WORDS if word in q)
    return hits >= 3 or (hits >= 2 and len(q) > 140)


class Section(BaseModel):
    title: str = Field(description="Short section heading, 2-5 words (e.g. 'Sales forecast').")
    question: str = Field(
        description="ONE focused, self-contained analytical question that a single SQL "
        "query over the whole dataset can answer."
    )


class DecompositionPlan(BaseModel):
    multi_part: bool = Field(
        description="True only if the request needs several DIFFERENT SQL result sets."
    )
    sections: List[Section] = Field(default_factory=list)


PLANNER_PROMPT = """You split a business owner's request into the minimum number of
INDEPENDENT analyses, so each can be answered properly instead of the request being
half-answered.

Rules:
- Split ONLY when the request genuinely needs DIFFERENT SQL result sets. If one query
  (plus the chart/forecast derived from it) answers the whole request, set
  multi_part = false and return no sections.
- Each section must be ONE focused, self-contained question answerable by a SINGLE SQL
  query over the ENTIRE dataset. Reference real column names from the schema.
- Cover the WHOLE dataset in every section (all stores/regions/products). Never scope a
  section to one entity unless the user explicitly asked about that entity.
- CRITICAL — every sub-question must be answerable from the EXISTING rows. SQL cannot
  predict the future. For a forecasting ask, request the HISTORICAL TIME SERIES instead,
  e.g. "What is total Weekly_Sales per week across all stores over time?". The system
  computes the projection and confidence band from that series automatically. NEVER write
  a sub-question asking for "projected", "future", "upcoming" or "next N periods" values —
  such a query returns nothing and the section comes back empty.
- Ask for the granularity the analysis needs: a trend/forecast needs one row per time
  period; a segmentation or ranking needs one row per entity.
- 2 to {max_sections} sections maximum. Order them logically:
  overview -> drivers -> segmentation -> anomalies -> forecast -> priorities.
- Do NOT invent analyses the user did not ask for. Cover what they asked, nothing more.
- Prefer fewer, richer sections over many thin ones. Group closely-related asks into one
  section (e.g. "key drivers" + "economic sensitivity" is ONE correlation section).
- But do NOT DROP an analysis the user explicitly named. If they asked to detect anomalies,
  one section MUST detect anomalies (e.g. periods deviating more than 2 standard deviations
  from the average). If they asked for a forecast, one section MUST return a time series.
- Every section must be a REAL ANALYSIS that aggregates, compares, ranks, correlates,
  trends over time, or detects outliers. NEVER produce a raw row-dump section such as
  "What is <column> for each row / each store and date?" — listing raw rows is not an
  analysis, adds no insight, and is forbidden.
- An anomaly section must be phrased as DETECTION WITH A THRESHOLD, not as retrieval.

GOOD sub-questions (each returns an aggregated, insight-bearing result set):
- "What is the total Weekly_Sales per week across all stores over time?"   (trend / forecast)
- "What is the average and standard deviation of Weekly_Sales for each Store?"  (segmentation)
- "What is the correlation between Weekly_Sales and Temperature, Fuel_Price, CPI and
   Unemployment across all stores?"                                        (drivers)
- "Which weeks had total Weekly_Sales more than 2 standard deviations from the overall
   average?"                                                               (anomalies)

FORBIDDEN sub-questions:
- "What is the Weekly_Sales for each Store and Date?"       (raw dump — no insight)
- "What are the Weekly_Sales per Date and Store?"           (raw dump)
- "What is the projected Weekly_Sales for upcoming periods?" (SQL cannot predict the future)
"""


def plan_sections(model, question: str, dataset_summary: str) -> list[dict]:
    """Return the analyses to run: ``[{"title": str, "question": str}, ...]``.

    A single-element list means "answer this exactly as before" — the caller's
    fast path. Never raises: any problem degrades to that single-element list.
    """
    single = [{"title": "", "question": question}]
    if not looks_multipart(question):
        return single

    try:
        planner = model.with_structured_output(DecompositionPlan)
        plan: DecompositionPlan = planner.invoke([
            {"role": "system", "content": PLANNER_PROMPT.format(max_sections=MAX_SECTIONS)},
            {"role": "user", "content": (
                f"Dataset schema:\n{dataset_summary}\n\n"
                f"The business owner asked:\n{question}\n\n"
                "Decide whether this needs multiple independent analyses, and split it."
            )},
        ])
    except Exception:
        return single

    if not plan or not plan.multi_part:
        return single

    sections = [
        {"title": (s.title or "").strip(), "question": (s.question or "").strip()}
        for s in (plan.sections or [])
        if (s.question or "").strip()
    ][:MAX_SECTIONS]

    # One section adds cost without adding coverage -- use the original question.
    return sections if len(sections) > 1 else single

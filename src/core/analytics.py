"""The analytics engine — the *trustworthy math* behind the analyst.

The LLM decides **what** to show (which columns to chart, whether a forecast is
warranted, which metrics matter). Everything in this module computes the actual
**numbers** from real data, so figures a business owner sees are never invented
by a language model:

* ``profile_dataframe`` / dataset health — column types, missing values,
  duplicates, outliers (the "data quality checks" feature).
* ``build_chart`` — turns a chart *spec* + real rows into a normalized,
  chart-ready payload (aggregation happens here, in Python).
* ``forecast_series`` — real statistical forecasting with a confidence band
  (Holt-Winters / linear trend), degrading gracefully on short series.
* ``compute_kpis`` — headline metrics aggregated from real rows.

Nothing here raises for "expected" bad input: forecasting an unusable series
returns ``None`` so the caller simply omits the forecast rather than failing the
whole answer.
"""
from __future__ import annotations

import math
import warnings
from datetime import date, datetime

import numpy as np
import pandas as pd


def _to_datetime(values, dayfirst: bool = False):
    """Parse to datetime without pandas' noisy per-element format warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=UserWarning)
        return pd.to_datetime(values, errors="coerce", dayfirst=dayfirst)


def _parse_dates_best(values):
    """Parse dates trying month-first AND day-first, keeping whichever wins.

    Real exports often use day-first dates (Walmart's ``05-02-2010`` = 5 Feb).
    Month-first parsing fails on every day > 12, so more than half the column
    becomes NaT and the column would be dismissed as text — leaving dates sorted
    alphabetically, which silently scrambles every trend and forecast built on
    them. Trying both and taking the better parse fixes that. ISO dates are
    unambiguous, so they are unaffected.

    Returns ``(parsed_series, fraction_parsed)``.
    """
    best, best_score = None, -1.0
    for dayfirst in (False, True):
        parsed = _to_datetime(values, dayfirst=dayfirst)
        try:
            score = float(parsed.notna().mean()) if len(parsed) else 0.0
        except Exception:
            score = 0.0
        if score > best_score:
            best, best_score = parsed, score
    return best, max(best_score, 0.0)

# ---------------------------------------------------------------------------
# Column typing
# ---------------------------------------------------------------------------

# Columns whose name hints at a date even before we try to parse values.
_DATEISH_NAME = ("date", "day", "month", "year", "time", "period", "week", "quarter")

# Digits joined by commas are never dates, but pandas reads them as year-only
# ones: "1,234" parses to 234-01-01 and "1001,1002" to 1001-01-01. Without this
# guard a revenue column written with thousands separators is typed as a date,
# profiled as a time axis, and offered to the user as something to forecast.
_DIGIT_GROUPS = r"\d+(?:,\d+)+"


def _looks_datetime(series: pd.Series, name: str = "") -> bool:
    """True if a mostly-text column parses as dates for the bulk of its values."""
    if pd.api.types.is_datetime64_any_dtype(series):
        return True
    non_null = series.dropna()
    if non_null.empty:
        return False
    # Pure numbers ("123", 45.6) are not dates unless the name strongly implies a year.
    if pd.api.types.is_numeric_dtype(non_null):
        if "year" in name.lower():
            return non_null.between(1900, 2100).mean() > 0.9
        return False
    sample = non_null.astype(str).head(200)
    # Any such value is enough to disqualify the column: real date formats that
    # contain a comma also contain a month name or a space ("January 15, 2023"),
    # so nothing genuine is lost, while a single "1001,1002" among plain ids is
    # otherwise sufficient to drag the whole column into the date parser.
    if sample.str.fullmatch(_DIGIT_GROUPS).any():
        return False
    return _parse_dates_best(sample)[1] >= 0.8


def coerce_datetime_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Convert text columns that are really dates into real datetimes.

    Run at ingest so DuckDB gets proper DATE/TIMESTAMP types (better SQL) and so
    forecasting can find a time axis. Numeric columns are left untouched unless
    the name clearly says "year".
    """
    for col in df.columns:
        series = df[col]
        if pd.api.types.is_datetime64_any_dtype(series):
            continue
        if pd.api.types.is_numeric_dtype(series):
            continue
        if _looks_datetime(series, str(col)):
            converted = _parse_dates_best(series)[0]
            # Only accept if it didn't destroy data we previously had.
            if converted.notna().sum() >= series.notna().sum() * 0.8:
                df[col] = converted
    return df


def column_kind(series: pd.Series, name: str = "") -> str:
    """One of: ``datetime``, ``numeric``, ``categorical``, ``text``."""
    if pd.api.types.is_datetime64_any_dtype(series):
        return "datetime"
    if pd.api.types.is_numeric_dtype(series):
        return "numeric"
    if _looks_datetime(series, name):
        return "datetime"
    non_null = series.dropna()
    n = len(non_null)
    if n == 0:
        return "text"
    distinct = non_null.nunique()
    # Low-cardinality strings are categories worth grouping/charting by.
    if distinct <= max(30, 0.5 * n):
        return "categorical"
    return "text"


# ---------------------------------------------------------------------------
# Number formatting (shared display helper)
# ---------------------------------------------------------------------------

def format_number(value) -> str:
    """Human-friendly number: thousands separators, compact millions/billions."""
    if value is None:
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isnan(v) or math.isinf(v):
        return "—"
    a = abs(v)
    if a >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if a >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if a >= 1_000:
        if v == int(v):
            return f"{int(v):,}"
        return f"{v:,.1f}"
    if v == int(v):
        return f"{int(v)}"
    return f"{v:,.2f}"


def _jsonable(value):
    """Make a single scalar safe for json.dumps (dates, numpy, NaN)."""
    if value is None:
        return None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        f = float(value)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return pd.Timestamp(value).strftime("%Y-%m-%d")
    if isinstance(value, np.bool_):
        return bool(value)
    return value


def dataframe_to_records(df: pd.DataFrame, limit: int | None = None) -> dict:
    """A JSON-safe {columns, rows} view of a result set for the UI table."""
    view = df.head(limit) if limit else df
    columns = [str(c) for c in view.columns]
    rows = [[_jsonable(v) for v in rec] for rec in view.itertuples(index=False, name=None)]
    return {"columns": columns, "rows": rows, "total_rows": int(len(df))}


# ---------------------------------------------------------------------------
# Data profiling / quality checks
# ---------------------------------------------------------------------------

def profile_dataframe(df: pd.DataFrame) -> dict:
    """Column-level profile + data-quality issues for one table."""
    n = int(len(df))
    columns = []
    issues = []
    date_cols, numeric_cols, categorical_cols = [], [], []

    for col in df.columns:
        s = df[col]
        kind = column_kind(s, str(col))
        missing = int(s.isna().sum())
        missing_pct = round(100 * missing / n, 1) if n else 0.0
        distinct = int(s.dropna().nunique())
        info = {
            "name": str(col),
            "kind": kind,
            "missing": missing,
            "missing_pct": missing_pct,
            "distinct": distinct,
        }
        if kind == "numeric":
            numeric_cols.append(str(col))
            vals = pd.to_numeric(s, errors="coerce").dropna()
            if not vals.empty:
                info.update(
                    min=_jsonable(vals.min()),
                    max=_jsonable(vals.max()),
                    mean=_jsonable(vals.mean()),
                )
                outliers = _iqr_outlier_count(vals)
                if outliers and outliers > 0:
                    issues.append({
                        "severity": "info",
                        "column": str(col),
                        "message": f"{outliers} possible outlier(s) (unusually high/low values)",
                    })
        elif kind == "datetime":
            date_cols.append(str(col))
            dts = _to_datetime(s).dropna()
            if not dts.empty:
                info.update(
                    min=dts.min().strftime("%Y-%m-%d"),
                    max=dts.max().strftime("%Y-%m-%d"),
                )
        elif kind == "categorical":
            categorical_cols.append(str(col))

        if n and missing_pct >= 20:
            issues.append({
                "severity": "warn" if missing_pct >= 50 else "info",
                "column": str(col),
                "message": f"{missing_pct}% missing values",
            })
        columns.append(info)

    duplicate_rows = int(df.duplicated().sum())
    if duplicate_rows:
        issues.append({
            "severity": "warn" if duplicate_rows > 0.05 * max(n, 1) else "info",
            "column": None,
            "message": f"{duplicate_rows} duplicate row(s)",
        })

    return {
        "rows": n,
        "columns": columns,
        "duplicate_rows": duplicate_rows,
        "date_columns": date_cols,
        "numeric_columns": numeric_cols,
        "categorical_columns": categorical_cols,
        "issues": issues,
    }


def _iqr_outlier_count(vals: pd.Series) -> int:
    if len(vals) < 8:
        return 0
    q1, q3 = vals.quantile(0.25), vals.quantile(0.75)
    iqr = q3 - q1
    if iqr <= 0:
        return 0
    lo, hi = q1 - 3 * iqr, q3 + 3 * iqr  # 3x IQR = far outliers only
    return int(((vals < lo) | (vals > hi)).sum())


def profile_dataset(frames: dict[str, pd.DataFrame]) -> dict:
    """Whole-dataset profile with a 0-100 health score, computed at ingest."""
    tables = {name: profile_dataframe(df) for name, df in frames.items()}
    all_issues = []
    for name, prof in tables.items():
        for iss in prof["issues"]:
            all_issues.append({**iss, "table": name})

    # Simple, explainable score: start at 100, deduct for warnings/infos.
    score = 100
    for iss in all_issues:
        score -= 8 if iss["severity"] == "warn" else 3
    score = max(0, min(100, score))

    return {
        "tables": tables,
        "issues": all_issues,
        "health_score": score,
        "health_label": _health_label(score),
    }


def _health_label(score: int) -> str:
    if score >= 90:
        return "Excellent"
    if score >= 75:
        return "Good"
    if score >= 55:
        return "Fair"
    return "Needs attention"


# ---------------------------------------------------------------------------
# KPIs
# ---------------------------------------------------------------------------

_AGGS = {
    "sum": lambda s: s.sum(),
    "mean": lambda s: s.mean(),
    "avg": lambda s: s.mean(),
    "average": lambda s: s.mean(),
    "median": lambda s: s.median(),
    "min": lambda s: s.min(),
    "max": lambda s: s.max(),
    "count": lambda s: s.count(),
    "count_distinct": lambda s: s.nunique(),
    "distinct": lambda s: s.nunique(),
}


def compute_kpis(df: pd.DataFrame, specs: list[dict]) -> list[dict]:
    """Compute headline metrics from real rows.

    Each spec: ``{"label": str, "column": str, "agg": one of _AGGS}``.
    Unknown columns/aggs are skipped rather than raising.
    """
    out = []
    for spec in specs or []:
        col = spec.get("column")
        agg = str(spec.get("agg", "sum")).lower()
        label = spec.get("label") or (f"{agg.title()} of {col}" if col else "Metric")
        if agg not in _AGGS:
            continue
        try:
            if agg in ("count",) and (col is None or col not in df.columns):
                value = len(df)
            elif col not in df.columns:
                continue
            else:
                series = df[col]
                if agg not in ("count", "count_distinct", "distinct"):
                    series = pd.to_numeric(series, errors="coerce")
                value = _AGGS[agg](series.dropna())
            out.append({
                "label": label,
                "value": _jsonable(value),
                "display": format_number(value),
            })
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Charts (aggregation done here; styling/colours live in the UI)
# ---------------------------------------------------------------------------

_MAX_CATEGORIES = 25
# Safety cap for time-series points: keep the most recent N so a long daily
# series stays readable without dropping interior periods from a shorter one.
_TIME_POINT_CAP = 500


def _tail_cap(frame, cap: int):
    """Keep the most recent ``cap`` rows of an already-ordered frame."""
    return frame.tail(cap) if len(frame) > cap else frame


def build_chart(df: pd.DataFrame, spec: dict) -> dict | None:
    """Turn a chart *spec* + real rows into a normalized, chart-ready payload.

    Spec fields (all optional except ``x``/``y``)::

        {"type": "bar|line|area|pie|scatter",
         "x": "<column>",              # category / time axis
         "y": "<column>" | ["a","b"],  # value column(s)
         "series": "<column>",         # optional group-by for multi-series
         "agg": "sum|mean|...",         # how to aggregate y within each x
         "sort": "asc|desc|none",
         "limit": int, "title": str, "rationale": str}

    Returns ``None`` if the columns don't exist, so the caller omits the chart.
    """
    if not spec:
        return None
    ctype = str(spec.get("type", "bar")).lower()
    x = spec.get("x")
    ys = spec.get("y")
    ys = [ys] if isinstance(ys, str) else list(ys or [])
    group = spec.get("series")
    agg = str(spec.get("agg", "sum")).lower()
    if agg not in _AGGS:
        agg = "sum"

    cols = set(map(str, df.columns))
    if x is not None and str(x) not in cols:
        return None
    ys = [y for y in ys if str(y) in cols]
    if group and str(group) not in cols:
        group = None

    try:
        if ctype == "scatter":
            return _scatter(df, x, ys, spec)
        if ctype == "pie":
            return _pie(df, x, ys, agg, spec)
        return _categorical_chart(df, ctype, x, ys, group, agg, spec)
    except Exception:
        return None


def _apply_sort_limit(frame: pd.DataFrame, sort: str, by: str, limit: int):
    if sort in ("asc", "desc") and by in frame.columns:
        frame = frame.sort_values(by, ascending=(sort == "asc"))
    if len(frame) > limit:
        frame = frame.head(limit)
    return frame


def _categorical_chart(df, ctype, x, ys, group, agg, spec):
    if x is None or not ys:
        return None
    sort = str(spec.get("sort", "desc")).lower()
    limit = int(spec.get("limit") or _MAX_CATEGORIES)

    # A time axis (real datetime or an ISO-ish period column) or any line/area
    # chart must stay chronological and complete -- NEVER truncate to the
    # top-N-by-value, which would silently drop periods and distort the trend.
    is_time = (
        pd.api.types.is_datetime64_any_dtype(df[x])
        or column_kind(df[x], str(x)) == "datetime"
    )
    keep_order = is_time or ctype in ("line", "area")

    if group:
        # One series per group value, single y column.
        y = ys[0]
        pivot = df.pivot_table(
            index=x, columns=group, values=y, aggfunc=_AGGS[agg], fill_value=0
        )
        if keep_order:
            pivot = pivot.sort_index()
            pivot = _tail_cap(pivot, _TIME_POINT_CAP)
        else:
            pivot = pivot.loc[pivot.sum(axis=1).sort_values(ascending=(sort == "asc")).index]
            if len(pivot) > limit:
                pivot = pivot.head(limit)
        categories = [_jsonable(v) for v in pivot.index.tolist()]
        series = [
            {"name": str(c), "data": [_jsonable(v) for v in pivot[c].tolist()]}
            for c in pivot.columns
        ]
    else:
        grouped = df.groupby(x, dropna=True)
        agg_df = grouped[ys].agg(_AGGS[agg]).reset_index()
        if keep_order:
            agg_df = agg_df.sort_values(x)
            agg_df = _tail_cap(agg_df, _TIME_POINT_CAP)
        else:
            agg_df = _apply_sort_limit(agg_df, sort, ys[0], limit)
        categories = [_jsonable(v) for v in agg_df[x].tolist()]
        series = [
            {"name": str(y), "data": [_jsonable(v) for v in agg_df[y].tolist()]}
            for y in ys
        ]

    return {
        "type": "area" if ctype == "area" else ctype,
        "title": spec.get("title") or f"{', '.join(map(str, ys))} by {x}",
        "x_label": str(x),
        "y_label": ", ".join(map(str, ys)),
        "categories": categories,
        "series": series,
        "rationale": spec.get("rationale", ""),
    }


def _pie(df, x, ys, agg, spec):
    if x is None or not ys:
        return None
    y = ys[0]
    grouped = df.groupby(x, dropna=True)[y].agg(_AGGS[agg]).reset_index()
    grouped = grouped.sort_values(y, ascending=False)
    limit = int(spec.get("limit") or 12)
    if len(grouped) > limit:
        top = grouped.head(limit - 1)
        other = grouped[y].iloc[limit - 1:].sum()
        top = pd.concat(
            [top, pd.DataFrame({x: ["Other"], y: [other]})], ignore_index=True
        )
        grouped = top
    return {
        "type": "pie",
        "title": spec.get("title") or f"{y} by {x}",
        "pie": [
            {"name": str(_jsonable(r[x])), "value": _jsonable(r[y])}
            for _, r in grouped.iterrows()
        ],
        "rationale": spec.get("rationale", ""),
    }


def _scatter(df, x, ys, spec):
    if x is None or not ys:
        return None
    y = ys[0]
    sub = df[[x, y]].apply(pd.to_numeric, errors="coerce").dropna()
    if sub.empty:
        return None
    if len(sub) > 2000:
        sub = sub.sample(2000, random_state=0)
    return {
        "type": "scatter",
        "title": spec.get("title") or f"{y} vs {x}",
        "x_label": str(x),
        "y_label": str(y),
        "points": [[_jsonable(a), _jsonable(b)] for a, b in sub.itertuples(index=False)],
        "rationale": spec.get("rationale", ""),
    }


# ---------------------------------------------------------------------------
# Forecasting
# ---------------------------------------------------------------------------

# pandas offset code -> (seasonal period, human label) per inferred frequency.
# Uses pandas 2.2+ aliases (ME/QE/YE); older M/Q/Y were removed.
_FREQ_TABLE = {
    "D": (7, "daily"),
    "W": (52, "weekly"),
    "ME": (12, "monthly"),
    "QE": (4, "quarterly"),
    "YE": (1, "yearly"),
}


def _infer_freq(dates: pd.Series):
    """Best-guess pandas freq code + (seasonal_period, human label)."""
    dates = pd.Series(_to_datetime(dates)).dropna().sort_values().drop_duplicates()
    if len(dates) < 3:
        return None
    median_gap = dates.diff().dropna().dt.days.median()
    if median_gap <= 2:
        code = "D"
    elif median_gap <= 10:
        code = "W"
    elif median_gap <= 45:
        code = "ME"
    elif median_gap <= 135:
        code = "QE"
    else:
        code = "YE"
    period, label = _FREQ_TABLE[code]
    return code, period, label


def forecast_series(
    df: pd.DataFrame,
    date_col: str,
    value_col: str,
    periods: int = 6,
    agg: str = "sum",
) -> dict | None:
    """Forecast ``value_col`` forward ``periods`` steps along ``date_col``.

    Aggregates to the detected frequency, fits the best model the data length
    supports (Holt-Winters → Holt trend → linear regression), and returns real
    history + forecast points with a confidence band. Returns ``None`` when a
    forecast isn't meaningful (no date column, too few points, etc.).
    """
    if date_col not in df.columns or value_col not in df.columns:
        return None
    work = df[[date_col, value_col]].copy()
    work[date_col] = _parse_dates_best(work[date_col])[0]
    work[value_col] = pd.to_numeric(work[value_col], errors="coerce")
    work = work.dropna()
    if len(work) < 4:
        return None

    freq = _infer_freq(work[date_col])
    if freq is None:
        return None
    code, seasonal_period, freq_label = freq

    agg_fn = _AGGS.get(agg, _AGGS["sum"])
    ts = (
        work.set_index(date_col)[value_col]
        .resample(code)
        .apply(agg_fn)
        .dropna()
    )
    ts = ts[ts.index.notna()]
    if len(ts) < 4:
        return None
    periods = max(1, min(int(periods or 6), 36))

    values = ts.values.astype(float)
    non_negative = bool((values >= 0).all())

    point, lower, upper, method = _fit_and_forecast(
        values, periods, seasonal_period, non_negative
    )
    if point is None:
        return None

    future_index = pd.date_range(
        start=ts.index[-1], periods=periods + 1, freq=code
    )[1:]

    history = [
        {"date": d.strftime("%Y-%m-%d"), "value": _jsonable(v)}
        for d, v in zip(ts.index, values)
    ]
    forecast = [
        {
            "date": d.strftime("%Y-%m-%d"),
            "value": _jsonable(p),
            "lower": _jsonable(lo),
            "upper": _jsonable(hi),
        }
        for d, p, lo, hi in zip(future_index, point, lower, upper)
    ]

    # A plain-language summary of where it's heading.
    last_actual = float(values[-1])
    last_forecast = float(point[-1])
    change_pct = ((last_forecast - last_actual) / abs(last_actual) * 100) if last_actual else None
    direction = "flat"
    if change_pct is not None:
        if change_pct > 2:
            direction = "up"
        elif change_pct < -2:
            direction = "down"

    return {
        "value_column": value_col,
        "date_column": date_col,
        "frequency": freq_label,
        "method": method,
        "periods": periods,
        "history": history,
        "forecast": forecast,
        "direction": direction,
        "change_pct": _jsonable(change_pct),
        "summary": _forecast_summary(freq_label, periods, direction, change_pct, last_forecast),
    }


def _fit_and_forecast(values, periods, seasonal_period, non_negative):
    """Return (point[], lower[], upper[], method_label). Never raises."""
    n = len(values)
    z = 1.645  # ~90% band; honest but not too wide for small business series.

    # 1) Holt-Winters with seasonality when there's enough history for it.
    if seasonal_period > 1 and n >= 2 * seasonal_period:
        try:
            from statsmodels.tsa.holtwinters import ExponentialSmoothing

            model = ExponentialSmoothing(
                values,
                trend="add",
                seasonal="add",
                seasonal_periods=seasonal_period,
                initialization_method="estimated",
            ).fit()
            point = np.asarray(model.forecast(periods), dtype=float)
            resid = np.std(values - model.fittedvalues)
            return _bands(point, resid, z, periods, non_negative, "Holt-Winters (seasonal)")
        except Exception:
            pass

    # 2) Holt's linear trend (no seasonality) for shorter series.
    if n >= 4:
        try:
            from statsmodels.tsa.holtwinters import ExponentialSmoothing

            model = ExponentialSmoothing(
                values, trend="add", seasonal=None, initialization_method="estimated"
            ).fit()
            point = np.asarray(model.forecast(periods), dtype=float)
            resid = np.std(values - model.fittedvalues)
            return _bands(point, resid, z, periods, non_negative, "Holt trend smoothing")
        except Exception:
            pass

    # 3) Ordinary-least-squares linear trend (numpy only — always available).
    try:
        x = np.arange(n)
        slope, intercept = np.polyfit(x, values, 1)
        fit = slope * x + intercept
        resid = np.std(values - fit)
        fx = np.arange(n, n + periods)
        point = slope * fx + intercept
        return _bands(point, resid, z, periods, non_negative, "Linear trend")
    except Exception:
        return None, None, None, None


def _bands(point, resid, z, periods, non_negative, method):
    resid = float(resid) if resid and not math.isnan(resid) else 0.0
    steps = np.sqrt(np.arange(1, periods + 1))  # widen the cone with the horizon
    margin = z * resid * steps
    lower = point - margin
    upper = point + margin
    if non_negative:
        lower = np.maximum(lower, 0)
        point = np.maximum(point, 0)
    return point.tolist(), lower.tolist(), upper.tolist(), method


def _forecast_summary(freq_label, periods, direction, change_pct, last_forecast):
    unit = {"daily": "days", "weekly": "weeks", "monthly": "months",
            "quarterly": "quarters", "yearly": "years"}.get(freq_label, "periods")
    arrow = {"up": "rise", "down": "decline", "flat": "stay roughly flat"}[direction]
    if direction == "flat" or change_pct is None:
        return f"Over the next {periods} {unit}, values are projected to {arrow}."
    return (
        f"Over the next {periods} {unit}, values are projected to {arrow} "
        f"~{abs(change_pct):.0f}% to about {format_number(last_forecast)}."
    )

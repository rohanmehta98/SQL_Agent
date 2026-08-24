"""The analytics engine computes every number the user is shown.

The LLM only picks columns, and it picks them from its own reading of the data,
so it can name a column that is missing, empty, or the wrong type. None of those
may raise -- an exception here aborts the whole answer.
"""
import pandas as pd
import pytest

from src.core import analytics


@pytest.fixture
def frame():
    return pd.DataFrame({
        "month": pd.date_range("2024-01-01", periods=24, freq="MS"),
        "revenue": [100 + i * 10 + (i % 3) * 5 for i in range(24)],
        "region": ["North", "South", "East"] * 8,
    })


# --------------------------------------------------------------------------
# Column typing
# --------------------------------------------------------------------------

@pytest.mark.parametrize("values,name,expected", [
    (pd.date_range("2024-01-01", periods=3), "when", "datetime"),
    ([1, 2, 3], "qty", "numeric"),
    ([1.5, 2.5], "price", "numeric"),
    (["North", "South", "North"], "region", "categorical"),
    (["2023-01-15", "2023-02-20", "2023-03-25"], "date", "datetime"),
])
def test_column_kind(values, name, expected):
    assert analytics.column_kind(pd.Series(values), name) == expected


def test_an_already_numeric_column_stays_numeric_whatever_it_is_called():
    """column_kind short-circuits on dtype, so a real int column is never a date."""
    years = pd.Series([2020, 2021, 2022])
    assert analytics.column_kind(years, "year") == "numeric"
    assert analytics.column_kind(years, "count") == "numeric"


def test_looks_datetime_treats_a_named_year_column_as_a_time_axis():
    """The name check only applies where the values are still text/objects."""
    years = pd.Series([2020, 2021, 2022])
    # Truthiness, not identity: the year branch returns a numpy bool.
    assert analytics._looks_datetime(years, "year")
    assert not analytics._looks_datetime(years, "count")


# --------------------------------------------------------------------------
# KPIs
# --------------------------------------------------------------------------

def test_compute_kpis(frame):
    kpis = analytics.compute_kpis(frame, [{"label": "Total", "column": "revenue", "agg": "sum"}])
    assert kpis[0]["value"] == frame["revenue"].sum()
    assert kpis[0]["label"] == "Total"


def test_compute_kpis_skips_a_column_that_does_not_exist(frame):
    assert analytics.compute_kpis(frame, [{"label": "X", "column": "nope", "agg": "sum"}]) == []


# --------------------------------------------------------------------------
# Charts
# --------------------------------------------------------------------------

def test_build_chart_produces_series(frame):
    chart = analytics.build_chart(
        frame, {"type": "bar", "x": "region", "y": ["revenue"], "agg": "sum", "sort": "desc"})
    assert chart["type"] == "bar"
    assert len(chart["categories"]) == 3


def test_chart_values_match_the_data(frame):
    """The whole product promise: the numbers come from the rows."""
    chart = analytics.build_chart(
        frame, {"type": "bar", "x": "region", "y": ["revenue"], "agg": "sum", "sort": "none"})
    expected = frame.groupby("region")["revenue"].sum()
    plotted = dict(zip(chart["categories"], chart["series"][0]["data"]))
    for region, total in expected.items():
        assert plotted[region] == pytest.approx(total)


@pytest.mark.parametrize("spec", [
    {"type": "bar", "x": "missing", "y": ["revenue"]},
    {"type": "bar", "x": "region", "y": ["missing"]},
    {"type": "bar", "x": "region", "y": []},
])
def test_build_chart_returns_none_for_impossible_specs(frame, spec):
    assert analytics.build_chart(frame, spec) is None


@pytest.mark.parametrize("data", [
    pd.DataFrame({"a": [], "b": []}),
    pd.DataFrame({"a": ["x"], "b": [1]}),
    pd.DataFrame({"a": ["x", "y"], "b": [None, None]}),
])
def test_build_chart_never_raises_on_degenerate_input(data):
    analytics.build_chart(data, {"type": "bar", "x": "a", "y": ["b"]})


# --------------------------------------------------------------------------
# Forecasting
# --------------------------------------------------------------------------

def test_forecast_returns_the_requested_horizon(frame):
    forecast = analytics.forecast_series(
        frame, date_col="month", value_col="revenue", periods=6, agg="sum")
    assert len(forecast["forecast"]) == 6
    assert forecast["method"]


def test_forecast_bands_bracket_the_prediction(frame):
    forecast = analytics.forecast_series(
        frame, date_col="month", value_col="revenue", periods=6, agg="sum")
    for point in forecast["forecast"]:
        assert point["lower"] <= point["value"] <= point["upper"]


@pytest.mark.parametrize("date_col,value_col", [
    ("region", "revenue"),   # no time axis
    ("missing", "revenue"),
    ("month", "missing"),
])
def test_forecast_returns_none_when_it_cannot_be_done(frame, date_col, value_col):
    assert analytics.forecast_series(
        frame, date_col=date_col, value_col=value_col, periods=3) is None


def test_forecast_refuses_too_short_a_history(frame):
    assert analytics.forecast_series(
        frame.head(2), date_col="month", value_col="revenue", periods=3) is None


# --------------------------------------------------------------------------
# Serialization to the browser
# --------------------------------------------------------------------------

def test_dataframe_to_records_is_json_safe(frame):
    import json
    records = analytics.dataframe_to_records(frame, limit=5)
    assert records["total_rows"] == 24
    assert len(records["rows"]) == 5
    json.dumps(records)          # must not raise on Timestamps / numpy scalars


def test_dataframe_to_records_handles_nan():
    import json
    records = analytics.dataframe_to_records(pd.DataFrame({"a": [1.0, None]}), limit=10)
    json.dumps(records)
    assert records["rows"][1][0] is None


# --------------------------------------------------------------------------
# Profiling
# --------------------------------------------------------------------------

def test_profile_reports_column_roles(frame):
    profile = analytics.profile_dataset({"sales": frame})
    table = profile["tables"]["sales"]
    assert "month" in table["date_columns"]
    assert "revenue" in table["numeric_columns"]
    assert "region" in table["categorical_columns"]
    assert 0 <= profile["health_score"] <= 100

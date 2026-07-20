"""Ingest uploaded Excel/CSV files into an *in-memory* DuckDB database.

Nothing is written to disk at any point: the raw upload is read straight from
the request stream into memory, cleaned with pandas, and loaded into an
in-memory DuckDB database owned by a single "base" connection. Queries run
through a SQLAlchemy engine whose pool hands each thread its *own cursor* on
that same in-memory database (``base.cursor()``), which is DuckDB's supported
multithreading primitive -- so concurrent read queries run truly in parallel
with no lock. The resulting engine is handed to the LangGraph SQL agent.

Eviction must close *both* the engine and the base connection: disposing the
engine only tears down the cursors, while ``base.close()`` is what actually
drops the in-memory database (and the data) from RAM.
"""
import io
import pathlib
import re

import duckdb
import duckdb_engine
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from src.core import analytics

# Accepted spreadsheet extensions.
ALLOWED_EXTENSIONS = {".xlsx", ".xls", ".csv"}

# Only look at the top of a sheet when guessing which row is the header.
_HEADER_SEARCH_ROWS = 20


def _sanitize_identifier(name: str, fallback: str = "table") -> str:
    """Turn an arbitrary sheet/file name into a safe SQL table identifier."""
    cleaned = re.sub(r"\W+", "_", str(name).strip()).strip("_").lower()
    if not cleaned:
        cleaned = fallback
    if cleaned[0].isdigit():
        cleaned = f"t_{cleaned}"
    return cleaned


def _make_unique_columns(header) -> list[str]:
    """Build readable, unique, non-empty column names from a header row."""
    cols: list[str] = []
    seen: dict[str, int] = {}
    for i, val in enumerate(header):
        name = str(val).strip() if pd.notna(val) else ""
        if not name or name.lower().startswith("unnamed"):
            name = f"column_{i + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 0
        cols.append(name)
    return cols


def _clean_dataframe(raw: pd.DataFrame) -> pd.DataFrame | None:
    """Normalize a messy sheet read with ``header=None``.

    Handles title rows above the header, blank rows/columns, unnamed/duplicate
    columns, and numeric columns stored as text. Returns None if nothing usable
    remains.
    """
    raw = raw.dropna(axis=0, how="all").dropna(axis=1, how="all")
    if raw.empty:
        return None
    raw = raw.reset_index(drop=True)

    # The header is the first "widest" row near the top: title rows usually have
    # a single cell, while the real header fills every column.
    search = raw.head(_HEADER_SEARCH_ROWS)
    non_null = search.notna().sum(axis=1)
    header_idx = int(non_null[non_null == non_null.max()].index[0])

    header = raw.iloc[header_idx]
    data = raw.iloc[header_idx + 1:].copy()
    if data.empty:
        return None

    data.columns = _make_unique_columns(header)
    data = data.dropna(axis=0, how="all").reset_index(drop=True)
    if data.empty:
        return None

    # Convert text-like numeric columns without corrupting genuine text.
    for col in data.columns:
        coerced = pd.to_numeric(data[col], errors="coerce")
        newly_nan = data[col].notna() & coerced.isna()
        if not newly_nan.any():
            data[col] = coerced

    # Detect real date columns (text like "2023-01-15") and give them proper
    # datetime types, so DuckDB gets DATE/TIMESTAMP columns and forecasting can
    # find a time axis.
    data = analytics.coerce_datetime_columns(data)

    return data


def _read_frames(data: bytes, ext: str, filename: str) -> dict[str, pd.DataFrame]:
    """Read the raw bytes into one cleaned DataFrame per sheet/file."""
    frames: dict[str, pd.DataFrame] = {}
    used: set[str] = set()

    def _register(base_name: str, cleaned: pd.DataFrame) -> None:
        table = _sanitize_identifier(base_name, fallback="data")
        candidate, n = table, 2
        while candidate in used:
            candidate = f"{table}_{n}"
            n += 1
        used.add(candidate)
        frames[candidate] = cleaned

    if ext == ".csv":
        raw = pd.read_csv(io.BytesIO(data), header=None, dtype=object)
        cleaned = _clean_dataframe(raw)
        if cleaned is not None:
            _register(pathlib.Path(filename).stem, cleaned)
    else:  # .xlsx / .xls -> every sheet becomes a table
        sheets = pd.read_excel(
            io.BytesIO(data), sheet_name=None, header=None, dtype=object
        )
        for sheet_name, raw in sheets.items():
            cleaned = _clean_dataframe(raw)
            if cleaned is not None:
                _register(sheet_name, cleaned)

    return frames


def ingest_bytes(data: bytes, filename: str):
    """Load a spreadsheet's bytes into a fresh in-memory DuckDB database.

    Args:
        data: Raw bytes of the uploaded file.
        filename: Original client filename (drives extension + table naming).

    Returns:
        (engine, base, tables, profile) where ``engine`` is a SQLAlchemy engine
        to hand to ``SQLDatabase(engine)`` (its pool gives each thread a private
        cursor for concurrent queries), ``base`` is the DuckDB connection that
        owns the in-memory database and must be closed to free the data,
        ``tables`` maps each created table name to its row count, and ``profile``
        is the data-quality report (health score + per-column stats + issues).

    Raises:
        ValueError: On unsupported file types or when no rows were found.
    """
    ext = pathlib.Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(
            f"Unsupported file type '{ext}'. Please upload .xlsx, .xls, or .csv."
        )

    frames = _read_frames(data, ext, filename)
    if not frames:
        raise ValueError(
            "No usable data found in the file (all sheets were empty)."
        )

    # Data-quality report is computed from the cleaned frames before load.
    profile = analytics.profile_dataset(frames)

    # One base connection owns the in-memory database and holds the data.
    base = duckdb.connect(":memory:")
    tables: dict[str, int] = {}
    try:
        for table, df in frames.items():
            base.register("_ingest_df", df)
            base.execute(f'CREATE OR REPLACE TABLE "{table}" AS SELECT * FROM _ingest_df')
            base.unregister("_ingest_df")
            tables[table] = len(df)

        # Each pooled connection is a fresh cursor on the SAME in-memory database,
        # so concurrent read queries run in parallel without a shared-connection lock.
        engine = create_engine(
            "duckdb:///:memory:",
            creator=lambda: duckdb_engine.ConnectionWrapper(base.cursor()),
            poolclass=QueuePool,
            pool_size=5,
            max_overflow=10,
        )
    except Exception:
        base.close()
        raise

    return engine, base, tables, profile

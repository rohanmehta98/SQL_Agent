"""Ingest uploaded Excel/CSV files into an *in-memory* DuckDB database.

Nothing is written to disk at any point: the raw upload is read straight from
the request stream into memory, cleaned, and loaded into an in-memory DuckDB
database owned by a single "base" connection. An upload may carry several files
at once; they all land in that one database (every sheet of every file its own
table) so a question can join across them. Queries run through a SQLAlchemy
engine whose pool hands each thread its *own cursor* on that same in-memory
database (``base.cursor()``), which is DuckDB's supported multithreading
primitive -- so concurrent read queries run truly in parallel with no lock. The
resulting engine is handed to the LangGraph SQL agent.

Two ingest paths, chosen by upload size (``_STREAM_THRESHOLD_BYTES``):

* **Small files -> pandas** (``_read_frames``). Reads every cell as an object,
  which is memory-hungry but survives genuinely messy spreadsheets: title rows
  above the header, blank rows/columns, duplicate headers, numbers stored as
  text. Hand-made files need this, and at these sizes the cost is invisible.
* **Large files (CSV only) -> DuckDB** (``_read_csv_streaming``). DuckDB parses
  the bytes itself, straight into typed columnar storage -- roughly 20x faster
  and without ever materializing a Python object per cell. Big CSVs are machine
  exports with clean single-row headers, so the aggressive cleaning above is
  not what they need; throughput is. Any failure here falls back to the pandas
  path, so this can only ever add capability, never remove it.

Eviction must close *both* the engine and the base connection: disposing the
engine only tears down the cursors, while ``base.close()`` is what actually
drops the in-memory database (and the data) from RAM.
"""
import csv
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

# Security lockdown applied to every dataset connection *after* the upload is
# loaded. The LangGraph agent runs SQL the LLM writes, and DuckDB's SQL surface
# can otherwise read/write server files (``read_csv_auto('.env')``,
# ``COPY ... TO``) and install extensions (``httpfs`` -> data exfiltration). We
# only need the filesystem during ingest; once the data is in memory we disable
# it and lock the configuration so injected SQL cannot turn it back on. Queries
# against the in-memory tables are unaffected. ``lock_configuration`` must be set
# last -- it freezes every setting, including itself.
_LOCKDOWN_STATEMENTS = (
    "SET autoinstall_known_extensions=false",
    "SET autoload_known_extensions=false",
    "SET disabled_filesystems='LocalFileSystem'",
    "SET lock_configuration=true",
)


def _harden(base) -> None:
    """Disable filesystem/extension access on a loaded connection, then lock it."""
    for stmt in _LOCKDOWN_STATEMENTS:
        base.execute(stmt)

# Only look at the top of a sheet when guessing which row is the header.
_HEADER_SEARCH_ROWS = 20

# A number written with thousands separators, anchored and group-exact: 1,234 /
# 12,345.67 / 1,234,567, plus the Indian lakh grouping (12,34,567) that Tally and
# most Indian exports produce. The exactness is the whole safety story -- it is
# what keeps code lists ("1001,1002"), size lists ("36,38,40"), multi-selects
# ("1,2,3"), European "1.234,56" and decimal-comma values ("0,987", "12,50") out
# of the conversion, all of which a plain comma-strip would silently mangle.
_GROUPED_NUMBER = (
    r"-?(?:[1-9]\d{0,2}(?:,\d{3})+"     # 1,234   12,345   1,234,567
    r"|[1-9]\d?(?:,\d{2})+,\d{3})"      # 12,34,567   1,23,456
    r"(?:\.\d+)?"
)

# CSV uploads above this size skip pandas and are parsed by DuckDB directly.
# Set to the old upload cap so every file that already worked keeps taking the
# exact path it took before; only previously-rejected sizes reach the new one.
_STREAM_THRESHOLD_BYTES = 25 * 1024 * 1024

# Physical rows peeked (never parsed in full) to locate a large CSV's header.
_PEEK_ROWS = 50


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


def _grouped_numeric(series: pd.Series) -> bool:
    """True if every comma-bearing value in the column is a grouped number.

    All-or-nothing on purpose. The columns that a plain comma-strip corrupts are
    uniformly formatted, so "most values parse" would wave them straight
    through; requiring every one of them to match the strict grammar is what
    separates "1,234" from "1001,1002".
    """
    text = series.dropna().astype(str).str.strip()
    commas = text[text.str.contains(",", regex=False)]
    return not commas.empty and bool(commas.str.fullmatch(_GROUPED_NUMBER).all())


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
        # Numbers written with separators ("1,234") land here as text. Retry
        # without them, but only when every comma-bearing value in the column is
        # a well-formed grouped number -- see _GROUPED_NUMBER.
        if newly_nan.any() and _grouped_numeric(data[col]):
            # .str.strip() must match the one in _grouped_numeric. Currency
            # exports often carry a non-breaking space, and stripping it in the
            # test but not here would accept the column and then fail to convert
            # it -- leaving text that the date parser reads as a year.
            coerced = pd.to_numeric(
                data[col].astype(str).str.strip().str.replace(",", "", regex=False),
                errors="coerce",
            )
            newly_nan = data[col].notna() & coerced.isna()
        if not newly_nan.any():
            data[col] = coerced

    # Detect real date columns (text like "2023-01-15") and give them proper
    # datetime types, so DuckDB gets DATE/TIMESTAMP columns and forecasting can
    # find a time axis.
    data = analytics.coerce_datetime_columns(data)

    return data


def _read_csv_raw(data: bytes) -> pd.DataFrame:
    """Read a CSV with no header assumptions, tolerating ragged rows.

    ``read_csv(header=None)`` fixes the column count from the first line, so a
    one-cell title row above a five-column header makes it raise
    ``ParserError``. That is precisely the messy layout ``_clean_dataframe``
    exists to untangle, so on that error we measure the widest row ourselves and
    re-read with an explicit column count, letting short rows pad with NaN. The
    scan only runs on files that actually need it.
    """
    try:
        return pd.read_csv(io.BytesIO(data), header=None, dtype=object)
    except pd.errors.ParserError:
        text = data.decode("utf-8", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        width = max(
            (len(row) for row in csv.reader(io.StringIO(text), dialect)), default=0
        )
        if not width:
            raise
        return pd.read_csv(
            io.BytesIO(data), header=None, dtype=object,
            names=range(width), engine="python", on_bad_lines="skip",
        )


def _read_excel_sheets(data: bytes) -> dict[str, pd.DataFrame]:
    """Read every sheet raw, preferring the Rust ``calamine`` reader.

    ``calamine`` parses spreadsheets several times faster than openpyxl and
    holds far less memory while doing it, which is what makes large workbooks
    viable. It is an optional dependency and does not cover every exotic file
    openpyxl/xlrd handle, so any failure falls back to pandas' default engine.
    """
    try:
        return pd.read_excel(
            io.BytesIO(data), sheet_name=None, header=None,
            dtype=object, engine="calamine",
        )
    except Exception:
        # Not installed, or a file this engine cannot read -- use the default.
        return pd.read_excel(
            io.BytesIO(data), sheet_name=None, header=None, dtype=object
        )


class _TableNamer:
    """Allocates unique table names across every sheet of every uploaded file.

    One namer is shared by the whole upload, not created per file. Two workbooks
    that both contain a "Sheet1", or two CSVs both called data.csv, otherwise
    sanitize to the same identifier -- and the loader's ``CREATE OR REPLACE``
    would silently overwrite the first file's rows with the second's.
    """

    def __init__(self):
        self._used: set[str] = set()

    def take(self, base_name: str) -> str:
        """Reserve and return a table name derived from a sheet/file name."""
        table = _sanitize_identifier(base_name, fallback="data")
        candidate, n = table, 2
        while candidate in self._used:
            candidate = f"{table}_{n}"
            n += 1
        self._used.add(candidate)
        return candidate

    def release(self, name: str) -> None:
        """Hand back a reserved name whose load failed, so a retry can reuse it."""
        self._used.discard(name)


def _read_frames(
    data: bytes, ext: str, filename: str, namer: _TableNamer
) -> dict[str, pd.DataFrame]:
    """Read the raw bytes into one cleaned DataFrame per sheet/file."""
    frames: dict[str, pd.DataFrame] = {}

    def _register(base_name: str, cleaned: pd.DataFrame) -> None:
        frames[namer.take(base_name)] = cleaned

    if ext == ".csv":
        raw = _read_csv_raw(data)
        cleaned = _clean_dataframe(raw)
        if cleaned is not None:
            _register(pathlib.Path(filename).stem, cleaned)
    else:  # .xlsx / .xls -> every sheet becomes a table
        for sheet_name, raw in _read_excel_sheets(data).items():
            cleaned = _clean_dataframe(raw)
            if cleaned is not None:
                _register(sheet_name, cleaned)

    return frames


# ---------------------------------------------------------------------------
# Streaming CSV path (large uploads)
# ---------------------------------------------------------------------------

# Bytes peeked to locate the header of a large CSV. Only the first few rows are
# ever examined; the prefix is generous so a wide header is never cut short.
_PEEK_BYTES = 256 * 1024

# Candidate SQL expressions for turning a text column into real timestamps,
# tried in order. TRY_CAST covers ISO and other unambiguous layouts; the two
# STRPTIME lists disambiguate day-first from month-first, which TRY_CAST alone
# cannot do (see analytics._parse_dates_best for why this matters).
_DATE_CASTS = (
    'TRY_CAST({c} AS TIMESTAMP)',
    "TRY_STRPTIME({c}, ['%d/%m/%Y','%d-%m-%Y','%d.%m.%Y','%d/%m/%y','%d-%b-%Y'])",
    "TRY_STRPTIME({c}, ['%m/%d/%Y','%m-%d-%Y','%m.%d.%Y','%m/%d/%y'])",
)

# A cast is adopted only if it parses this share of non-null values, matching
# the threshold the pandas path uses in _clean_dataframe.
_DATE_PARSE_MIN = 0.8

# Rows DuckDB samples to infer column types on the first read attempt.
_TYPE_SAMPLE_ROWS = 20480


class _LazyFrames:
    """Presents loaded tables as ``{name: DataFrame}`` without holding them all.

    ``analytics.profile_dataset`` only iterates ``.items()``, so yielding each
    table as it is needed lets the previous one be collected. On a workbook with
    many sheets that is the difference between one frame resident and all of
    them.
    """

    def __init__(self, con, names):
        self._con = con
        self._names = list(names)

    def items(self):
        for name in self._names:
            yield name, self._con.execute(f'SELECT * FROM "{name}"').df()


def _detect_header_skip(data: bytes) -> int:
    """Physical rows to skip before a large CSV's header row.

    Mirrors the header choice ``_clean_dataframe`` makes -- the first "widest"
    row near the top, so title rows above the real header are skipped -- but
    reads only a small prefix with the stdlib csv reader rather than parsing the
    file into pandas. The stdlib reader tolerates ragged rows (a one-cell title
    above an eight-column header), which ``pd.read_csv(header=None)`` does not.

    Returns 0 whenever the header already looks like the first row, or if
    anything about the peek is uncertain -- DuckDB's own sniffer handles that
    case well, so 0 is the safe default.
    """
    try:
        text = data[:_PEEK_BYTES].decode("utf-8", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel  # fall back to comma
        rows = []
        for i, row in enumerate(csv.reader(io.StringIO(text), dialect)):
            if i >= _PEEK_ROWS:
                break
            rows.append(row)
    except Exception:
        return 0

    # Index rows by physical position, keeping only those with real content --
    # blank lines above the header still have to be skipped, so the physical
    # index is what we return, not the position within this filtered list.
    filled = [
        (idx, sum(1 for cell in row if str(cell).strip()))
        for idx, row in enumerate(rows)
    ]
    non_blank = [(idx, n) for idx, n in filled if n]
    if not non_blank:
        return 0

    search = non_blank[:_HEADER_SEARCH_ROWS]
    widest = max(n for _, n in search)
    for idx, n in search:
        if n == widest:
            return idx
    return 0


def _table_columns(con, table: str) -> list[tuple[str, str]]:
    """[(column_name, duckdb_type), ...] for a loaded table."""
    rows = con.execute(f'DESCRIBE "{table}"').fetchall()
    return [(r[0], r[1]) for r in rows]


def _quote(name: str) -> str:
    """Quote an identifier for use in SQL (doubling any embedded quote)."""
    return '"' + str(name).replace('"', '""') + '"'


def _prune_blank(con, table: str) -> None:
    """Drop entirely-empty columns and rows, as the pandas path's dropna does.

    Trailing delimiters are the common cause: they give every row a phantom
    final column that is NULL all the way down.
    """
    cols = [c for c, _ in _table_columns(con, table)]
    if not cols:
        return

    counts = con.execute(
        f'SELECT {", ".join(f"count({_quote(c)})" for c in cols)} FROM "{table}"'
    ).fetchone() or ()
    blank = [c for c, n in zip(cols, counts) if not n]
    # Never drop everything -- an all-empty table is reported as "no rows" later.
    if blank and len(blank) < len(cols):
        for c in blank:
            con.execute(f'ALTER TABLE "{table}" DROP COLUMN {_quote(c)}')
        cols = [c for c in cols if c not in blank]

    # Rows where every remaining column is NULL (e.g. a ",,,," separator line).
    predicate = " AND ".join(f"{_quote(c)} IS NULL" for c in cols)
    con.execute(f'DELETE FROM "{table}" WHERE {predicate}')


def _normalize_columns(con, table: str) -> None:
    """Apply the pandas path's naming rules to DuckDB's sniffed header."""
    cols = [c for c, _ in _table_columns(con, table)]
    fixed = _make_unique_columns(cols)
    for old, new in zip(cols, fixed):
        if old != new:
            con.execute(
                f'ALTER TABLE "{table}" RENAME COLUMN {_quote(old)} TO {_quote(new)}'
            )


def _upgrade_datetime_columns(con, table: str) -> None:
    """Convert text columns that are really dates into real TIMESTAMPs.

    DuckDB's sniffer already types unambiguous dates, so this only has to catch
    the layouts it leaves as text -- chiefly day-first exports. Keeping the same
    rule as the pandas path (adopt only if >=80% of non-null values parse) means
    both ingest paths hand the agent the same column types, so a question
    behaves identically whichever path loaded the file.
    """
    for col, dtype in _table_columns(con, table):
        if not str(dtype).upper().startswith("VARCHAR"):
            continue
        q = _quote(col)

        # Cheap gate: does a small sample even look like dates?
        sample = con.execute(
            f'SELECT {q} FROM "{table}" WHERE {q} IS NOT NULL LIMIT 200'
        ).fetchall()
        if not sample:
            continue
        series = pd.Series([r[0] for r in sample], dtype="object")
        if not analytics._looks_datetime(series, str(col)):
            continue

        non_null = con.execute(
            f'SELECT count({q}) FROM "{table}"'
        ).fetchone()[0]
        if not non_null:
            continue

        for template in _DATE_CASTS:
            expr = template.format(c=q)
            try:
                parsed = con.execute(
                    f'SELECT count({expr}) FROM "{table}"'
                ).fetchone()[0]
            except duckdb.Error:
                continue
            if parsed / non_null >= _DATE_PARSE_MIN:
                con.execute(
                    f'ALTER TABLE "{table}" ALTER COLUMN {q} '
                    f'SET DATA TYPE TIMESTAMP USING {expr}'
                )
                break


def _upgrade_numeric_columns(con, table: str) -> None:
    """Convert text columns that are grouped numbers ("1,234") into real numbers.

    The pandas path does this in ``_clean_dataframe``; doing it here too is what
    keeps both ingest paths handing the agent the same column types, so the same
    file answers a question identically whichever side of the size threshold it
    falls on. Same rule as the pandas path, expressed in SQL: every comma-bearing
    value must match ``_GROUPED_NUMBER``, and every non-null value must then
    convert. Runs after the datetime upgrade so real dates are already typed.
    """
    for col, dtype in _table_columns(con, table):
        if not str(dtype).upper().startswith("VARCHAR"):
            continue
        q = _quote(col)

        commas, matching = con.execute(
            f'SELECT count(*) FILTER (WHERE contains({q}, \',\')), '
            f'count(*) FILTER (WHERE contains({q}, \',\') '
            f'                 AND regexp_full_match(trim({q}), $1)) '
            f'FROM "{table}" WHERE {q} IS NOT NULL',
            [_GROUPED_NUMBER],
        ).fetchone()
        if not commas or commas != matching:
            continue

        unconvertible = con.execute(
            f'SELECT count(*) FROM "{table}" WHERE {q} IS NOT NULL '
            f"AND TRY_CAST(replace(trim({q}), ',', '') AS DOUBLE) IS NULL"
        ).fetchone()[0]
        if unconvertible:
            continue

        con.execute(
            f'ALTER TABLE "{table}" ALTER COLUMN {q} SET DATA TYPE DOUBLE '
            f"USING TRY_CAST(replace(trim({q}), ',', '') AS DOUBLE)"
        )


def _read_csv_streaming(con, data: bytes, table: str) -> None:
    """Parse CSV bytes straight into a typed DuckDB table -- no pandas.

    DuckDB reads the in-memory buffer through fsspec, so this keeps the
    never-touches-disk guarantee while avoiding a Python object per cell.
    """
    skip = _detect_header_skip(data)

    # DuckDB infers column types from a leading sample. That is right almost
    # always and costs nothing, but a stray non-numeric value far below the
    # sample -- "N/A" at row 900,000 of an otherwise numeric column -- aborts
    # the load. Rather than pay for a full type scan on every upload (~4x the
    # read time), take the cheap sample first and re-read scanning everything
    # only if it actually fails.
    for sample_size in (_TYPE_SAMPLE_ROWS, -1):
        try:
            rel = con.read_csv(
                io.BytesIO(data), header=True, skiprows=skip, sample_size=sample_size,
            )
            rel.create(table)
            break
        except duckdb.Error:
            con.execute(f'DROP TABLE IF EXISTS "{table}"')
            if sample_size == -1:
                raise
    _prune_blank(con, table)
    _normalize_columns(con, table)
    _upgrade_datetime_columns(con, table)
    _upgrade_numeric_columns(con, table)


def ingest_files(files):
    """Load one or more spreadsheets into a single fresh in-memory DuckDB database.

    Every sheet of every file becomes its own table in the *same* database, so
    the agent can query -- and join -- across the whole upload in one SQL
    statement. Table names are handed out by one shared ``_TableNamer`` for
    exactly that reason (see its docstring).

    Args:
        files: Iterable of ``(data, filename)`` pairs, consumed lazily. A caller
            can therefore yield each upload's bytes only when it is about to be
            loaded and let the previous file's bytes be collected, so peak memory
            is one file plus the loaded tables -- not the whole batch twice over.

    Returns:
        (engine, base, tables, profile) where ``engine`` is a SQLAlchemy engine
        to hand to ``SQLDatabase(engine)`` (its pool gives each thread a private
        cursor for concurrent queries), ``base`` is the DuckDB connection that
        owns the in-memory database and must be closed to free the data,
        ``tables`` maps each created table name to its row count, and ``profile``
        is the data-quality report (health score + per-column stats + issues).

    Raises:
        ValueError: On unsupported file types, or when a file yields no rows.
            One bad file fails the whole upload rather than loading the rest:
            answering questions over a silently partial dataset would give the
            user real-looking numbers computed from missing data. The message
            names the file at fault.
    """
    # One base connection owns the in-memory database and holds every file's data.
    base = duckdb.connect(":memory:")
    try:
        namer = _TableNamer()
        tables: dict[str, int] = {}
        for data, filename in files:
            ext = pathlib.Path(filename).suffix.lower()
            if ext not in ALLOWED_EXTENSIONS:
                raise ValueError(
                    f"Unsupported file type '{ext}'. Please upload .xlsx, .xls, or .csv."
                )
            try:
                loaded = _load_tables(base, data, ext, filename, namer)
            except Exception as exc:
                # Readers raise about the bytes they were handed ("No columns to
                # parse from file"), which tells a user with five files nothing.
                raise ValueError(f"'{filename}': {exc}") from exc
            if not loaded:
                raise ValueError(
                    f"No usable data found in '{filename}' (all sheets were empty)."
                )
            tables.update(loaded)

        if not tables:
            raise ValueError("No files were uploaded.")

        # Data is now in memory -- revoke the filesystem/extension access that
        # only ingest needed, so the agent's SQL can never reach server files.
        _harden(base)

        # Profile from the loaded tables. Pulling them back as *typed* frames is
        # far cheaper than the object-per-cell frame the reader would otherwise
        # build, and it keeps a single profiler for both paths so the
        # data-quality report never depends on how the file was read.
        profile = analytics.profile_dataset(_LazyFrames(base, tables))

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


def ingest_bytes(data: bytes, filename: str):
    """Load a single spreadsheet's bytes. Thin wrapper over ``ingest_files``."""
    return ingest_files([(data, filename)])


def _load_tables(
    base, data: bytes, ext: str, filename: str, namer: _TableNamer
) -> dict[str, int]:
    """Create this file's tables in the database, returning {table: row count}.

    Routes large CSVs through DuckDB's own parser and everything else through
    pandas. A failure in the streaming path is never fatal: it falls back to the
    pandas path, which is what handled these files before it existed.
    """
    if ext == ".csv" and len(data) > _STREAM_THRESHOLD_BYTES:
        table = namer.take(pathlib.Path(filename).stem)
        try:
            _read_csv_streaming(base, data, table)
            rows = base.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            if rows:
                return {table: int(rows)}
            # Parsed but empty -- let pandas' cleaning have a go before giving up.
        except (duckdb.Error, ValueError, OSError, ImportError):
            pass
        # Leave no half-built table behind for the fallback to trip over, and
        # give the name back so the pandas path reuses it rather than suffixing.
        base.execute(f'DROP TABLE IF EXISTS "{table}"')
        namer.release(table)

    frames = _read_frames(data, ext, filename, namer)
    tables: dict[str, int] = {}
    for table, df in frames.items():
        base.register("_ingest_df", df)
        base.execute(f'CREATE OR REPLACE TABLE "{table}" AS SELECT * FROM _ingest_df')
        base.unregister("_ingest_df")
        tables[table] = len(df)
    return tables

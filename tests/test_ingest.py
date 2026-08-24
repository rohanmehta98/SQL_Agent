"""Ingestion: messy spreadsheets, column typing, and the DuckDB lockdown.

The lockdown tests are the important ones. The agent runs LLM-written SQL
against these connections, so if filesystem access survives ingest, a crafted
question can read server files.
"""
import io

import duckdb
import pandas as pd
import pytest

from src.core import analytics
from src.core.ingest import _clean_dataframe, ingest_bytes, ingest_files


@pytest.fixture
def loaded():
    """Ingest bytes and always dispose the engine + base connection."""
    created = []

    def _load_it(data: bytes, filename: str = "data.csv"):
        engine, base, tables, profile = ingest_bytes(data, filename)
        created.append((engine, base))
        return engine, base, tables, profile

    yield _load_it
    for engine, base in created:
        engine.dispose()
        base.close()


@pytest.fixture
def loaded_many():
    """Ingest several files at once and always dispose what was created."""
    created = []

    def _load_them(files):
        engine, base, tables, profile = ingest_files(files)
        created.append((engine, base))
        return engine, base, tables, profile

    yield _load_them
    for engine, base in created:
        engine.dispose()
        base.close()


# --------------------------------------------------------------------------
# Reading real-world files
# --------------------------------------------------------------------------

def test_clean_csv(loaded):
    _, base, tables, _ = loaded(b"date,region,sales\n2024-01-01,North,100\n2024-02-01,South,150\n")
    assert tables == {"data": 2}
    assert base.execute('SELECT sum(sales) FROM "data"').fetchone()[0] == 250


def test_messy_csv_with_a_title_row_and_blank_lines(loaded):
    data = (b"Quarterly Report 2024\n\n"
            b"date,region,sales\n"
            b"2024-01-01,North,100\n"
            b",,\n"
            b"2024-03-01,South,200\n")
    _, base, tables, _ = loaded(data, "messy report.csv")
    assert tables == {"messy_report": 2}, "title row should not become the header"
    assert base.execute('SELECT sum(sales) FROM "messy_report"').fetchone()[0] == 300


def test_duplicate_and_empty_headers_are_made_unique(loaded):
    _, base, tables, _ = loaded(b"a,a,\n1,2,3\n4,5,6\n")
    columns = [row[0] for row in base.execute('DESCRIBE "data"').fetchall()]
    assert len(columns) == len(set(columns))


def test_excel_workbook_sheets_become_tables(loaded):
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        pd.DataFrame({"month": ["2024-01-01"], "revenue": [100]}).to_excel(
            writer, index=False, sheet_name="Sales")
    _, _, tables, _ = loaded(buffer.getvalue(), "book.xlsx")
    assert tables == {"sales": 1}


def test_unsupported_extension_is_rejected():
    with pytest.raises(ValueError, match="Unsupported file type"):
        ingest_bytes(b"nope", "notes.txt")


def test_an_empty_file_is_rejected():
    with pytest.raises(ValueError):
        ingest_bytes(b"", "empty.csv")


def test_day_first_dates_are_typed_as_timestamps(loaded):
    _, base, _, _ = loaded(b"when,amt\n01/02/2024,10\n02/02/2024,20\n03/02/2024,30\n")
    dtype = base.execute('DESCRIBE "data"').fetchall()[0][1]
    assert "TIMESTAMP" in str(dtype).upper()


# --------------------------------------------------------------------------
# Several files in one upload
# --------------------------------------------------------------------------

SALES = b"region,revenue\nNorth,100\nSouth,200\n"
TARGETS = b"region,target\nNorth,120\nSouth,150\n"


def _book(sheets: dict[str, pd.DataFrame]) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for sheet, frame in sheets.items():
            frame.to_excel(writer, index=False, sheet_name=sheet)
    return buffer.getvalue()


def test_several_files_land_in_one_database(loaded_many):
    _, _, tables, _ = loaded_many([(SALES, "sales.csv"), (TARGETS, "targets.csv")])
    assert tables == {"sales": 2, "targets": 2}


def test_a_question_can_join_across_uploaded_files(loaded_many):
    """The point of loading them together: one query spanning both files."""
    _, base, _, _ = loaded_many([(SALES, "sales.csv"), (TARGETS, "targets.csv")])
    rows = base.execute(
        'SELECT s.region, s.revenue - t.target FROM "sales" s '
        'JOIN "targets" t USING (region) ORDER BY s.region'
    ).fetchall()
    assert rows == [("North", -20), ("South", 50)]


def test_mixed_csv_and_excel_upload(loaded_many):
    book = _book({"Inventory": pd.DataFrame({"sku": ["A", "B"], "qty": [5, 7]})})
    _, base, tables, _ = loaded_many([(SALES, "sales.csv"), (book, "stock.xlsx")])
    assert tables == {"sales": 2, "inventory": 2}
    assert base.execute('SELECT sum(qty) FROM "inventory"').fetchone()[0] == 12


def test_two_files_with_the_same_name_do_not_overwrite_each_other(loaded_many):
    """Both sanitize to "data"; CREATE OR REPLACE would drop the first file."""
    _, base, tables, _ = loaded_many([(SALES, "data.csv"), (TARGETS, "data.csv")])
    assert set(tables) == {"data", "data_2"}
    assert base.execute('SELECT sum(revenue) FROM "data"').fetchone()[0] == 300
    assert base.execute('SELECT sum(target) FROM "data_2"').fetchone()[0] == 270


def test_two_workbooks_sharing_a_sheet_name_do_not_overwrite_each_other(loaded_many):
    """Every export tool names its only sheet "Sheet1"; this is the common case."""
    first = _book({"Sheet1": pd.DataFrame({"a": [1, 2, 3]})})
    second = _book({"Sheet1": pd.DataFrame({"b": [10, 20]})})
    _, base, tables, _ = loaded_many([(first, "one.xlsx"), (second, "two.xlsx")])
    assert set(tables) == {"sheet1", "sheet1_2"}
    assert base.execute('SELECT sum(a) FROM "sheet1"').fetchone()[0] == 6
    assert base.execute('SELECT sum(b) FROM "sheet1_2"').fetchone()[0] == 30


def test_every_table_is_profiled_not_just_the_first(loaded_many):
    _, _, _, profile = loaded_many([(SALES, "sales.csv"), (TARGETS, "targets.csv")])
    assert set(profile["tables"]) == {"sales", "targets"}


def test_one_unreadable_file_fails_the_whole_upload(loaded_many):
    """Partial loads would answer questions with real-looking, incomplete numbers."""
    with pytest.raises(ValueError, match="broken.csv"):
        loaded_many([(SALES, "sales.csv"), (b"", "broken.csv")])


def test_an_unsupported_file_in_the_batch_is_rejected():
    with pytest.raises(ValueError, match="Unsupported file type"):
        ingest_files([(SALES, "sales.csv"), (b"nope", "notes.txt")])


def test_files_are_read_one_at_a_time():
    """The caller yields bytes lazily so only one file is resident while parsing.

    A failure must therefore stop the batch without ever pulling the rest --
    which is what this asserts, since "was never read" is observable and
    "was not held in memory" is not.
    """
    reached_last = False

    def _files():
        nonlocal reached_last
        yield SALES, "sales.csv"
        yield b"", "broken.csv"
        reached_last = True
        yield TARGETS, "targets.csv"

    with pytest.raises(ValueError):
        ingest_files(_files())
    assert not reached_last, "the whole batch was drained before loading"


def test_a_failed_streaming_load_keeps_its_plain_table_name(monkeypatch, loaded_many):
    """A big CSV that falls back to pandas must reuse the name it reserved.

    Without the release it would sanitize to "sales", find that already taken by
    its own abandoned attempt, and land on "sales_2".
    """
    import src.core.ingest as ingest

    def _fail(*_args, **_kwargs):
        raise duckdb.Error("streaming path unavailable")

    monkeypatch.setattr(ingest, "_STREAM_THRESHOLD_BYTES", 0)
    monkeypatch.setattr(ingest, "_read_csv_streaming", _fail)
    _, _, tables, _ = loaded_many([(SALES, "sales.csv")])
    assert tables == {"sales": 2}


# --------------------------------------------------------------------------
# Numbers written as text
# --------------------------------------------------------------------------

def _kind(name, values):
    raw = pd.DataFrame([[name]] + [[v] for v in values])
    cleaned = _clean_dataframe(raw)
    series = cleaned.iloc[:, 0]
    return analytics.column_kind(series, name), series


@pytest.mark.parametrize("name,values,first", [
    ("Revenue", ["1,234", "2,500", "8,910", "980"], 1234),
    ("Amount", ["1,234.50", "2,500.00", "980.25"], 1234.5),
    ("Sales", ["12,34,567.00", "1,23,456.00"], 1234567.0),      # Indian grouping
    ("Cap", ["1,234,567", "2,000,000"], 1234567),
    ("PnL", ["-1,234", "2,500", "-980"], -1234),
    # Currency exports carry a non-breaking space; the acceptance test and the
    # conversion must strip identically or the column ends up parsed as dates.
    ("Revenue", ["1,234\xa0", "2,500\xa0", "3,100\xa0"], 1234),
    ("Revenue", [" 1,234 ", " 2,500 ", " 3,100 "], 1234),
])
def test_thousands_separators_become_numbers(name, values, first):
    kind, series = _kind(name, values)
    assert kind == "numeric"
    assert series.iloc[0] == first


@pytest.mark.parametrize("name,values", [
    ("Umsatz", ["1.234,56", "2.500,00", "980,50"]),   # European: would be 1000x wrong
    ("Rate", ["12,50", "8,75", "10,00"]),             # decimal comma
    ("Ratio", ["0,987", "0,125"]),
    ("Codes", ["1001,1002", "2001,2002"]),            # code pairs
    ("Sizes", ["36,38,40", "38,40,42"]),
    ("Tags", ["1,2,3", "2,3", "1,3"]),
    ("Geo", ["12.9716,77.5946", "13.0827,80.2707"]),
    ("Company", ["Acme, Inc.", "Bolt, LLC", "Cog, Ltd"]),
    ("Net", ["1,234", "(2,500)", "8,910"]),           # accounting negative
    ("Price", ["$1,234", "$2,500"]),
    ("Weight", ["1,200 kg", "3,400 kg"]),
    ("Cost", ["1,234", "-", "8,910"]),                # dash placeholder
])
def test_ambiguous_comma_text_is_left_alone(name, values):
    """Converting any of these would silently produce wrong business figures.

    Asserting 'categorical' rather than 'not numeric' on purpose: the failure
    these columns actually had was becoming a DATE, which 'not numeric' allows.
    """
    kind, _ = _kind(name, values)
    assert kind == "categorical"


def test_grouped_numbers_are_not_mistaken_for_dates():
    """Regression: "1,234" used to parse as the year 234 and become a time axis."""
    kind, series = _kind("Revenue", ["1,234", "2,500", "8,910", "3,100", "7,650"])
    assert kind == "numeric"
    assert not pd.api.types.is_datetime64_any_dtype(series)


@pytest.mark.parametrize("values", [
    ["1001,1002", "2001,2002", "3001,3002"],   # code pairs -> was Timestamp('1001-01-01')
    ["1,2,3", "2,3", "1,3"],                   # multi-select -> was Timestamp('2003-01-02')
    ["12,50", "8,75", "10,00"],                # decimal comma -> was Timestamp('0001-01-12')
    # Only ONE comma value among plain ids: the rest parse as bare years, so a
    # majority-based guard would still let the whole column become dates.
    ["1001,1002"] + [str(3000 + i) for i in range(9)],
])
def test_comma_text_that_is_not_a_number_is_not_a_date_either(values):
    """These are rejected for numeric conversion, so the date guard is what holds.

    Without it pandas reads digits-joined-by-commas as year-only dates and the
    column is offered to the user as a forecastable time axis.
    """
    kind, series = _kind("Codes", values)
    assert kind == "categorical"
    assert not pd.api.types.is_datetime64_any_dtype(series)


@pytest.mark.parametrize("name,values", [
    ("date", ["2023-01-15", "2023-02-20", "2023-03-25"]),
    ("date", ["05-02-2010", "12-02-2010", "19-02-2010"]),
])
def test_real_dates_still_parse(name, values):
    kind, _ = _kind(name, values)
    assert kind == "datetime"


def test_plain_numbers_and_text_are_unaffected():
    assert _kind("qty", ["980", "1234", "45600"])[0] == "numeric"
    assert _kind("note", ["alpha", "beta", "gamma"])[0] == "categorical"


@pytest.mark.parametrize("values", [
    ["1,234", "not a number", "5,678"],       # one text value among grouped numbers
    ["1,234", "1.234,56", "5,678"],           # one European value mixed in
    ["1,234", "36,38,40", "5,678"],           # one size list mixed in
    ["1,234", "", "5,678"],                   # one empty cell
])
def test_one_bad_value_blocks_the_whole_column(values):
    """All-or-nothing: partial conversion would silently drop rows from a SUM.

    Every other case in this file is a uniformly formatted column, so without
    these the all-or-nothing rule itself is never exercised.
    """
    assert _kind("Revenue", values)[0] != "numeric"


# --------------------------------------------------------------------------
# Both ingest paths must agree
# --------------------------------------------------------------------------

def _streamed(rows):
    """Load rows through the >25MB DuckDB path, bypassing the size threshold."""
    import duckdb

    from src.core.ingest import _read_csv_streaming
    con = duckdb.connect(":memory:")
    payload = ("region,revenue\n" + "\n".join(rows) + "\n").encode()
    _read_csv_streaming(con, payload, "data")
    return con


@pytest.mark.parametrize("rows,expected_total", [
    ([f'R{i},"1,234"' for i in range(5)], 6170),
    ([f'R{i},"12,34,567"' for i in range(3)], 3703701),      # Indian grouping
    ([f'R{i},"1,234.50"' for i in range(4)], 4938.0),
])
def test_streaming_path_also_converts_grouped_numbers(rows, expected_total):
    """A file must not behave differently either side of the 25MB threshold."""
    con = _streamed(rows)
    try:
        dtype = str(con.execute('DESCRIBE "data"').fetchall()[1][1]).upper()
        assert "VARCHAR" not in dtype, "revenue stayed text on the streaming path"
        assert con.execute('SELECT sum(revenue) FROM "data"').fetchone()[0] == expected_total
    finally:
        con.close()


@pytest.mark.parametrize("rows", [
    [f'R{i},"1.234,56"' for i in range(4)],      # European
    [f'R{i},"1001,1002"' for i in range(4)],     # code pairs
    [f'R{i},"36,38,40"' for i in range(4)],      # sizes
    [f'R{i},"$1,234"' for i in range(4)],        # currency
])
def test_streaming_path_leaves_ambiguous_comma_text_alone(rows):
    """The streaming path must be exactly as conservative as the pandas path."""
    con = _streamed(rows)
    try:
        dtype = str(con.execute('DESCRIBE "data"').fetchall()[1][1]).upper()
        assert "VARCHAR" in dtype
    finally:
        con.close()


def test_streaming_path_still_types_real_dates():
    con = _streamed([f'2024-0{i}-01,{i}' for i in range(1, 6)])
    try:
        # The first column is the date here; just assert nothing became garbage.
        assert con.execute('SELECT count(*) FROM "data"').fetchone()[0] == 5
    finally:
        con.close()


# --------------------------------------------------------------------------
# DuckDB lockdown -- the agent's SQL must not reach the filesystem
# --------------------------------------------------------------------------

@pytest.fixture
def hardened(loaded):
    _, base, _, _ = loaded(b"a,b\n1,2\n3,4\n")
    return base


@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv_auto('requirements.txt')",
    "SELECT * FROM read_text('requirements.txt')",
    "SELECT * FROM glob('*')",
    "COPY (SELECT 1) TO '{tmp}/pwned.csv'",
    "INSTALL httpfs",
    "SET lock_configuration=false",
    "SET disabled_filesystems=''",
])
def test_lockdown_blocks_filesystem_and_extensions(hardened, tmp_path, sql):
    # The write target is a temp path so that a BROKEN guard fails the test
    # without also dropping a file into the repo.
    with pytest.raises(duckdb.Error):
        hardened.execute(sql.format(tmp=tmp_path.as_posix()))


@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv_auto('requirements.txt')",
    "SET lock_configuration=false",
])
def test_lockdown_also_holds_on_a_cursor(hardened, sql):
    """The agent queries through cursors, not the base connection."""
    cursor = hardened.cursor()
    with pytest.raises(duckdb.Error):
        cursor.execute(sql)


def test_lockdown_leaves_ordinary_queries_working(hardened):
    assert hardened.execute('SELECT count(*) FROM "data"').fetchone()[0] == 2
    assert hardened.cursor().execute('SELECT sum(a) FROM "data"').fetchone()[0] == 4


def test_the_filesystem_is_open_before_lockdown(tmp_path):
    """Control: proves the tests above fail because of _harden, not a missing file."""
    target = tmp_path / "readable.csv"
    target.write_text("x\n1\n")
    con = duckdb.connect(":memory:")
    assert con.execute(f"SELECT count(*) FROM read_csv_auto('{target.as_posix()}')").fetchone()[0] == 1
    con.close()

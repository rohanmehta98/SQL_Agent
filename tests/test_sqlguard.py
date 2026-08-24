"""The read-only SQL guard.

DuckDB has no read-only mode for an in-memory database, so this string check is
the only thing standing between LLM-written SQL and the user's loaded data. The
statement-splitting cases matter most: a leading-keyword test alone passes
"SELECT 1; DROP TABLE t", which DuckDB executes in full.
"""
import duckdb
import pytest

from src.agent import sqlguard
from src.agent.pipeline import _run_sql_df


@pytest.mark.parametrize("sql", [
    "SELECT * FROM t",
    "  select a from t",
    "\n\nSELECT 1",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "SELECT * FROM t;",
    "SELECT * FROM t ;  ",
    "DESCRIBE t",
    "SHOW TABLES",
    "EXPLAIN SELECT 1",
    "SUMMARIZE t",
    "PRAGMA table_info('t')",
    # separators inside literals and comments are not statement separators
    "SELECT 'a;b' AS c",
    'SELECT "odd;name" FROM t',
    "SELECT 'it''s; fine' AS c",
    "SELECT 1 -- ; DROP TABLE t",
    "SELECT 1 /* ; DROP TABLE t */",
])
def test_accepts_single_read_only_statements(sql):
    assert sqlguard.is_readonly(sql) is True


@pytest.mark.parametrize("sql", [
    # stacked statements -- the case a prefix check misses
    "SELECT 1; DROP TABLE t",
    "select 1;drop table t",
    "SELECT 1;\nDELETE FROM t",
    "SELECT 1 ; UPDATE t SET a = 2",
    "WITH x AS (SELECT 1) SELECT * FROM x; DROP TABLE t",
    # plain writes
    "DROP TABLE t",
    "DELETE FROM t",
    "UPDATE t SET a=1",
    "INSERT INTO t VALUES (1)",
    "CREATE TABLE u AS SELECT 1",
    "ALTER TABLE t ADD COLUMN b INT",
    "TRUNCATE t",
    # escaping the sandbox
    "ATTACH 'x.db'",
    "COPY t TO 'f.csv'",
    "INSTALL httpfs",
    "LOAD httpfs",
    "SET lock_configuration=false",
    # nothing at all
    "",
    None,
    "   ",
])
def test_rejects_writes_and_stacked_statements(sql):
    assert sqlguard.is_readonly(sql) is False


def test_stacked_drop_does_not_reach_the_database():
    """End-to-end: the guard, not just the predicate."""
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE t AS SELECT 1 AS a")

    assert _run_sql_df(con, "SELECT 1; DROP TABLE t") is None
    assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 1


def test_ordinary_select_still_runs():
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE t AS SELECT 1 AS a")

    frame = _run_sql_df(con, "SELECT * FROM t")
    assert frame is not None and len(frame) == 1


def test_write_statement_is_refused_by_the_runner():
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE t AS SELECT 1 AS a")

    assert _run_sql_df(con, "DELETE FROM t") is None
    assert con.execute("SELECT count(*) FROM t").fetchone()[0] == 1

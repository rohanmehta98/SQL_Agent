"""The agent's query tool must be read-only in fact, not just in its prompt.

The system prompt tells the model not to write DML, but the model reads the
uploaded spreadsheet and a crafted cell can talk it out of following a prompt.
These tests cover the wrapper that makes the refusal real.
"""
import duckdb
import duckdb_engine
import pytest
from langchain_community.agent_toolkits import SQLDatabaseToolkit
from langchain_community.utilities import SQLDatabase
from sqlalchemy import create_engine

from src.agent.nodes import _readonly_query_tool
from src.core.llm import init_model


@pytest.fixture
def guarded():
    """The wrapped sql_db_query tool, over a two-row in-memory table."""
    base = duckdb.connect(":memory:")
    base.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1), (2)) AS v(a)")
    engine = create_engine(
        "duckdb:///:memory:",
        creator=lambda: duckdb_engine.ConnectionWrapper(base.cursor()),
    )
    tools = SQLDatabaseToolkit(db=SQLDatabase(engine), llm=init_model()).get_tools()
    tool = _readonly_query_tool(next(t for t in tools if t.name == "sql_db_query"))
    yield tool, base
    engine.dispose()
    base.close()


def test_the_wrapper_is_a_drop_in_replacement(guarded):
    """graph.py matches on the tool name and check_query reads args['query']."""
    tool, _ = guarded
    assert tool.name == "sql_db_query"
    assert list(tool.args_schema.model_json_schema()["properties"]) == ["query"]
    assert tool.description


def test_select_still_works(guarded):
    tool, _ = guarded
    assert "Error" not in str(tool.invoke({"query": "SELECT * FROM t"}))


@pytest.mark.parametrize("sql", [
    "DELETE FROM t",
    "DROP TABLE t",
    "UPDATE t SET a = 99",
    "INSERT INTO t VALUES (3)",
    "SELECT 1; DROP TABLE t",
    "COPY t TO 'out.csv'",
    "INSTALL httpfs",
])
def test_write_statements_are_refused_and_the_data_survives(guarded, sql):
    tool, base = guarded
    result = str(tool.invoke({"query": sql}))
    assert "Error" in result
    assert base.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    assert base.execute("SELECT sum(a) FROM t").fetchone()[0] == 3


def test_the_refusal_tells_the_model_how_to_recover(guarded):
    """It comes back as a tool result, so the agent can rewrite rather than crash."""
    tool, _ = guarded
    message = str(tool.invoke({"query": "DELETE FROM t"}))
    assert "SELECT" in message


def test_the_graph_is_actually_wired_to_the_guarded_tool():
    """Testing the wrapper in isolation would not notice build_nodes unwrapping it.

    This drives the run_query node the graph really uses, so swapping the guarded
    tool back for the raw one fails here.
    """
    from src.agent.nodes import build_nodes

    base = duckdb.connect(":memory:")
    base.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1), (2)) AS v(a)")
    engine = create_engine(
        "duckdb:///:memory:",
        creator=lambda: duckdb_engine.ConnectionWrapper(base.cursor()),
    )
    try:
        nodes = build_nodes(SQLDatabase(engine), init_model())
        # Reach the tool the run_query node will actually call. Invoking the
        # ToolNode itself needs a LangGraph runtime that only the compiled graph
        # supplies, so this is the closest assertion that stays offline.
        wired = nodes["run_query"].tools_by_name["sql_db_query"]

        assert "Error" in str(wired.invoke({"query": "DELETE FROM t"}))
        assert base.execute("SELECT count(*) FROM t").fetchone()[0] == 2
        assert "Error" not in str(wired.invoke({"query": "SELECT * FROM t"}))
    finally:
        engine.dispose()
        base.close()

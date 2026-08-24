from typing import Literal
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
from langgraph.graph import END
from langgraph.prebuilt import ToolNode

from langchain_community.agent_toolkits import SQLDatabaseToolkit

from src.agent import sqlguard

_NOT_READONLY = (
    "Error: this tool runs only ONE read-only statement (SELECT or WITH). "
    "Data-modifying statements and multiple statements separated by ';' are refused. "
    "Rewrite it as a single SELECT."
)


def _readonly_query_tool(query_tool):
    """Wrap ``sql_db_query`` so only a single read-only statement can ever run.

    The system prompt below tells the model not to write DML, but the model reads
    the uploaded spreadsheet, and a crafted cell can talk it out of following a
    prompt. Refusing here means the dataset cannot be modified whatever the model
    is persuaded to emit. The refusal comes back as an ordinary tool result, so
    the agent sees the error and rewrites the query rather than the run crashing.
    """
    def run(query: str) -> str:
        if not sqlguard.is_readonly(query):
            return _NOT_READONLY
        return query_tool.invoke({"query": query})

    return StructuredTool.from_function(
        run,
        name=query_tool.name,
        description=query_tool.description,
        args_schema=query_tool.args_schema,
    )

GENERATE_QUERY_SYSTEM_PROMPT = """You are an expert data analyst who is a master of SQL,
interacting with a SQL database to answer a business owner's question.
Given an input question, create a syntactically correct {dialect} query to run,
then look at the results of the query and return the answer.

Whole-dataset coverage (CRITICAL — read carefully):
- The sample rows shown in the schema are just the FIRST rows of the file. They may all
  share the same value of an id/category column (e.g. every sample row is Store 1). This
  does NOT mean the table is about that one entity. NEVER add a WHERE filter for a value
  you saw in the sample rows unless the user explicitly asks about that value.
- For overview / summary / analytical questions ("analyze this data", "give me an
  overview", "build a framework", "key drivers", "compare", "segment", "which is best"),
  cover the ENTIRE table. If there is an entity/category column (store, region, product,
  customer, department, etc.), GROUP BY it so EVERY entity is included. Do NOT answer a
  whole-company question from a single entity's rows.
- NEVER let a bare "SELECT ... LIMIT n" (a LIMIT with no WHERE and no ORDER BY) be the
  query that answers an analytical question. On a sorted file that returns a biased slice
  — often just the first store/region — not a representative sample of the data.

Result size:
- For AGGREGATED/ANALYTICAL questions (GROUP BY totals, trends over time, breakdowns by
  category), return ALL groups so the full picture is available — do NOT truncate a
  per-category or per-period breakdown.
- Only use LIMIT for an explicit "top/bottom N" (always with ORDER BY) or when the user
  asks for a specific number of raw rows.
- Prefer aggregating (SUM/AVG/COUNT with GROUP BY) over dumping raw rows when the question
  is analytical. When a question is about a trend or "over time", GROUP BY the relevant
  date/period and order chronologically.

Only select the columns relevant to the question, never all columns blindly.

DO NOT make any DML statements (INSERT, UPDATE, DELETE, DROP etc.) to the database.

IMPORTANT: When returning the final answer, format it beautifully using Markdown.
Use bullet points, bold text, and tables where helpful. Do not output raw SQL unless asked.
"""

CHECK_QUERY_SYSTEM_PROMPT = """You are a SQL expert with a strong attention to detail.
Double check the {dialect} query for common mistakes, including:
- Using NOT IN with NULL values
- Using UNION when UNION ALL should have been used
- Using BETWEEN for exclusive ranges
- Data type mismatch in predicates
- Properly quoting identifiers
- Using the correct number of arguments for functions
- Casting to the correct data type
- Using the proper columns for joins

If there are any of the above mistakes, rewrite the query. If there are no mistakes,
just reproduce the original query.

You will call the appropriate tool to execute the query after running this check.
"""


def build_nodes(db, model, top_k: int = 1000) -> dict:
    """Build the set of graph nodes bound to a specific database + model.

    The database is no longer a module-level singleton: every uploaded dataset's
    in-memory DuckDB gets its own toolkit, tools, and prompt dialect. Returns a
    dict of node name -> callable/ToolNode consumed by ``build_agent`` in
    graph.py.
    """
    toolkit = SQLDatabaseToolkit(db=db, llm=model)
    tools = toolkit.get_tools()

    list_tables_tool = next(t for t in tools if t.name == "sql_db_list_tables")
    get_schema_tool = next(t for t in tools if t.name == "sql_db_schema")
    run_query_tool = _readonly_query_tool(next(t for t in tools if t.name == "sql_db_query"))

    get_schema_node = ToolNode([get_schema_tool], name="get_schema")
    run_query_node = ToolNode([run_query_tool], name="run_query")

    generate_query_prompt = GENERATE_QUERY_SYSTEM_PROMPT.format(
        dialect=db.dialect, top_k=top_k
    )
    check_query_prompt = CHECK_QUERY_SYSTEM_PROMPT.format(dialect=db.dialect)

    def list_tables(state):
        tool_call = {
            "name": "sql_db_list_tables",
            "args": {},
            "id": "list_tables_call",
            "type": "tool_call",
        }
        tool_call_message = AIMessage(content="", tool_calls=[tool_call])
        tool_message = list_tables_tool.invoke(tool_call)
        response = AIMessage(f"Available tables:\n{tool_message.content}")
        return {"messages": [tool_call_message, tool_message, response]}

    def call_get_schema(state):
        llm_with_tools = model.bind_tools([get_schema_tool], tool_choice="any")
        response = llm_with_tools.invoke(state["messages"])
        return {"messages": [response]}

    def generate_query(state):
        system_message = {"role": "system", "content": generate_query_prompt}
        llm_with_tools = model.bind_tools([run_query_tool])
        response = llm_with_tools.invoke([system_message] + state["messages"])
        return {"messages": [response]}

    def check_query(state):
        system_message = {"role": "system", "content": check_query_prompt}
        tool_call = state["messages"][-1].tool_calls[0]
        user_message = {"role": "user", "content": tool_call["args"]["query"]}
        llm_with_tools = model.bind_tools([run_query_tool], tool_choice="any")
        response = llm_with_tools.invoke([system_message, user_message])
        response.id = state["messages"][-1].id
        return {"messages": [response]}

    def should_continue(state) -> Literal[END, "check_query"]:  # type: ignore
        last_message = state["messages"][-1]
        if not last_message.tool_calls:
            return END
        return "check_query"

    return {
        "list_tables": list_tables,
        "call_get_schema": call_get_schema,
        "get_schema": get_schema_node,
        "generate_query": generate_query,
        "check_query": check_query,
        "run_query": run_query_node,
        "should_continue": should_continue,
    }

from typing import Literal
from langchain_core.messages import AIMessage
from langgraph.graph import END
from langgraph.prebuilt import ToolNode

from langchain_community.agent_toolkits import SQLDatabaseToolkit

GENERATE_QUERY_SYSTEM_PROMPT = """You are an agent designed to interact with a SQL database.
Given an input question, create a syntactically correct {dialect} query to run,
then look at the results of the query and return the answer. Unless the user
specifies a specific number of examples they wish to obtain, always limit your
query to at most {top_k} results.

You can order the results by a relevant column to return the most interesting
examples in the database. Never query for all the columns from a specific table,
only ask for the relevant columns given the question.

DO NOT make any DML statements (INSERT, UPDATE, DELETE, DROP etc.) to the database.

IMPORTANT: When returning the final answer, format it beautifully using Markdown.
Use bullet points, bold text, and tables if the result contains multiple rows or columns.
Make it look like a professional dashboard summary. Do not output raw SQL unless asked.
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


def build_nodes(db, model, top_k: int = 5) -> dict:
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
    run_query_tool = next(t for t in tools if t.name == "sql_db_query")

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

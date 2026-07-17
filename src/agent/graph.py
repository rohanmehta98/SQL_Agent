from langgraph.graph import StateGraph, START
from langgraph.checkpoint.memory import InMemorySaver

from src.agent.state import AgentState
from src.agent.nodes import (
    list_tables,
    call_get_schema,
    get_schema_node,
    generate_query,
    check_query,
    run_query_node,
    should_continue
)

def build_agent():
    builder = StateGraph(AgentState)
    builder.add_node("list_tables", list_tables)
    builder.add_node("call_get_schema", call_get_schema)
    builder.add_node("get_schema", get_schema_node)
    builder.add_node("generate_query", generate_query)
    builder.add_node("check_query", check_query)
    builder.add_node("run_query", run_query_node)

    builder.add_edge(START, "list_tables")
    builder.add_edge("list_tables", "call_get_schema")
    builder.add_edge("call_get_schema", "get_schema")
    builder.add_edge("get_schema", "generate_query")
    builder.add_conditional_edges("generate_query", should_continue)
    builder.add_edge("check_query", "run_query")
    builder.add_edge("run_query", "generate_query")

    checkpointer = InMemorySaver()
    agent = builder.compile(checkpointer=checkpointer)

    return agent

# Singleton agent instance
_AGENT = None

def get_agent():
    global _AGENT
    if _AGENT is None:
        _AGENT = build_agent()
    return _AGENT

def run_question(question: str, thread_id: str = "web") -> str:
    agent = get_agent()
    config = {"configurable": {"thread_id": thread_id}}
    answer = None

    for step in agent.stream(
        {"messages": [{"role": "user", "content": question}]},
        config,
        stream_mode="values",
    ):
        if "messages" in step:
            message = step["messages"][-1]
            if hasattr(message, "content") and message.content is not None:
                answer = str(message.content)
            else:
                answer = str(message)

    return answer or "No answer generated."

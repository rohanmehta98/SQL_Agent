from langgraph.graph import StateGraph, START
from langgraph.checkpoint.memory import InMemorySaver

from src.agent.state import AgentState
from src.agent.nodes import build_nodes
from src.core.llm import init_model

# Human-readable labels for each node, used by the streaming trace.
NODE_STEPS = {
    "list_tables": "Inspecting available tables",
    "call_get_schema": "Reading table schema",
    "get_schema": "Schema loaded",
    "generate_query": "Writing SQL query",
    "check_query": "Validating SQL",
    "run_query": "Executing query",
}


def build_agent(db):
    """Compile a SQL agent bound to a specific database.

    ``db`` is a langchain ``SQLDatabase`` wrapping an uploaded dataset's
    in-memory DuckDB engine. There is no default database -- the user must
    upload a file first.
    """
    model = init_model()
    nodes = build_nodes(db, model)

    builder = StateGraph(AgentState)
    builder.add_node("list_tables", nodes["list_tables"])
    builder.add_node("call_get_schema", nodes["call_get_schema"])
    builder.add_node("get_schema", nodes["get_schema"])
    builder.add_node("generate_query", nodes["generate_query"])
    builder.add_node("check_query", nodes["check_query"])
    builder.add_node("run_query", nodes["run_query"])

    builder.add_edge(START, "list_tables")
    builder.add_edge("list_tables", "call_get_schema")
    builder.add_edge("call_get_schema", "get_schema")
    builder.add_edge("get_schema", "generate_query")
    builder.add_conditional_edges("generate_query", nodes["should_continue"])
    builder.add_edge("check_query", "run_query")
    builder.add_edge("run_query", "generate_query")

    checkpointer = InMemorySaver()
    return builder.compile(checkpointer=checkpointer)


def _extract_text(content) -> str:
    """Get plain text from a message's content.

    LangChain 1.x returns content as a list of typed blocks
    (e.g. ``[{"type": "text", "text": "..."}]``) rather than a plain string.
    Concatenate the text of any text blocks; fall back to str() otherwise.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type", "text") == "text" and "text" in block:
                    parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        if parts:
            return "".join(parts)
    return str(content)


def run_agent(agent, question: str, thread_id: str = "web") -> str:
    """Run a question to completion and return the final answer text."""
    config = {"configurable": {"thread_id": thread_id}}
    answer = None
    for step in agent.stream(
        {"messages": [{"role": "user", "content": question}]},
        config,
        stream_mode="values",
    ):
        if "messages" in step:
            message = step["messages"][-1]
            text = _extract_text(getattr(message, "content", None))
            answer = text if text else str(message)
    return answer or "No answer generated."


def stream_agent_events(agent, question: str, thread_id: str = "web"):
    """Yield structured events as the agent works (for a live thinking trace).

    Event shapes:
      {"type": "step", "node": ..., "label": ..., "sql"?: ..., "detail"?: ...}
      {"type": "token", "text": ...}      # streamed final-answer text
      {"type": "final", "markdown": ...}  # complete final answer
    """
    config = {"configurable": {"thread_id": thread_id}}
    inputs = {"messages": [{"role": "user", "content": question}]}
    final_answer = ""

    for mode, chunk in agent.stream(
        inputs, config, stream_mode=["updates", "messages"]
    ):
        if mode == "updates":
            for node, update in chunk.items():
                messages = update.get("messages", []) if isinstance(update, dict) else []
                last = messages[-1] if messages else None
                tool_calls = getattr(last, "tool_calls", None) or []

                # generate_query with no tool call == the final answer pass.
                if node == "generate_query" and not tool_calls:
                    final_answer = _extract_text(getattr(last, "content", None)) or final_answer
                    continue

                event = {"type": "step", "node": node, "label": NODE_STEPS.get(node, node)}
                for tc in tool_calls:
                    if tc.get("name") == "sql_db_query":
                        event["sql"] = (tc.get("args") or {}).get("query")
                if node == "run_query" and last is not None:
                    preview = _extract_text(getattr(last, "content", None))
                    if preview:
                        event["detail"] = preview[:240]
                yield event
        else:  # messages -> token stream of the final answer
            chunk_msg, meta = chunk
            if meta.get("langgraph_node") != "generate_query":
                continue
            text = _extract_text(getattr(chunk_msg, "content", None))
            if text:
                yield {"type": "token", "text": text}

    yield {"type": "final", "markdown": final_answer}

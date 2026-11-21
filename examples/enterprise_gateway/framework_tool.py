"""Register one governed read tool with an installed framework and invoke it without a model."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from uuid import uuid4

from agentbus.enterprise.frameworks import GovernedTool
from agentbus.enterprise.sdk import GatewayClient


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("framework", choices=("generic", "langchain", "langgraph", "crewai", "openai-agents"))
    args = parser.parse_args()
    os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
    os.environ.setdefault("LANGSMITH_TRACING", "false")
    os.environ.setdefault("OPENAI_AGENTS_DISABLE_TRACING", "1")
    gateway = GatewayClient(
        os.getenv("SYNDRA_GATEWAY_URL", "http://127.0.0.1:17880/v1/mcp/preview-peer"),
        os.environ["SYNDRA_GATEWAY_TOKEN"],
    )
    binding = GovernedTool(gateway, "read_status", "Read the owned preview service's current status.")
    request = {"arguments_json": "{}", "operation_key": uuid4().hex}
    if args.framework == "langchain":
        result = binding.langchain().invoke(request)
    elif args.framework == "langgraph":
        from langchain_core.messages import AIMessage
        from langgraph.graph import END, START, MessagesState, StateGraph
        from langgraph.prebuilt import ToolNode

        graph = StateGraph(MessagesState)
        graph.add_node("tools", ToolNode([binding.langchain()]))
        graph.add_edge(START, "tools")
        graph.add_edge("tools", END)
        state = graph.compile().invoke({"messages": [
            AIMessage(content="", tool_calls=[{"name": binding.name, "args": request, "id": "preview-tool"}]),
        ]})
        result = state["messages"][-1].content
    elif args.framework == "crewai":
        result = binding.crewai().run(**request)
    elif args.framework == "openai-agents":
        from agents import RunContextWrapper
        from agents.tool_context import ToolContext

        context = ToolContext(context=None, tool_name=binding.name, tool_call_id="preview", tool_arguments=json.dumps(request))
        assert isinstance(context, RunContextWrapper)
        result = asyncio.run(binding.openai_agents().on_invoke_tool(context, json.dumps(request)))
    else:
        result = binding.callable()(**request)
    parsed = json.loads(result)
    if parsed.get("structuredContent") != {"status": "ready"}:
        raise SystemExit("The governed operation was denied or did not return the expected owned state.")
    print("Governed tool returned the preview service status.")


if __name__ == "__main__":
    main()

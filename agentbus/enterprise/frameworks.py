"""Framework tool adapters that dispatch only through Syndra Guard."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

from .gateway.wire import parse_json
from .sdk import GatewayClient, McpCallError


@dataclass(frozen=True)
class GovernedTool:
    client: GatewayClient
    name: str
    description: str

    def callable(self) -> Callable[[str, str], str]:
        def invoke(arguments_json: str, operation_key: str) -> str:
            if len(arguments_json) > 64 * 1024:
                raise ValueError("Tool arguments are too large")
            arguments = parse_json(arguments_json.encode("utf-8"))
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be a JSON object")
            try:
                result = self.client.call_tool(self.name, arguments, idempotency_key=operation_key)
            except McpCallError as error:
                return json.dumps({"error": error.code, "status": error.status, "action_id": error.action_id})
            return json.dumps(result, ensure_ascii=True, allow_nan=False)

        invoke.__doc__ = self.description
        return invoke

    def langchain(self):
        from langchain_core.tools import StructuredTool

        return StructuredTool.from_function(self.callable(), name=self.name, description=self.description)

    def crewai(self):
        from crewai.tools import tool

        return tool(self.name)(self.callable())

    def openai_agents(self):
        from agents import function_tool

        return function_tool(self.callable(), name_override=self.name, description_override=self.description)

"""Generic Python agent calls an owned tool through Syndra's enforced route."""

from __future__ import annotations

import argparse
import json
import os

from agentbus.enterprise.sdk import GatewayClient, McpCallError


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("catalog")
    subcommands.add_parser("read")
    change = subcommands.add_parser("change")
    change.add_argument("label")
    change.add_argument("--revision", type=int, required=True)
    change.add_argument("--key", required=True)
    args = parser.parse_args()
    client = GatewayClient(
        os.environ.get("SYNDRA_GATEWAY_URL", "http://127.0.0.1:8120/v1/mcp/label-fixture"),
        os.environ["SYNDRA_GATEWAY_TOKEN"],
    )
    try:
        if args.command == "catalog":
            output = client.list_tools()
        elif args.command == "read":
            output = client.call_tool("read_label", {})
        else:
            output = client.call_tool(
                "change_label", {"expected_revision": args.revision, "label": args.label},
                idempotency_key=args.key,
            )
    except McpCallError as error:
        print(json.dumps({
            "status": error.status, "code": error.code,
            "message": str(error), "action_id": error.action_id,
        }))
        return 1
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

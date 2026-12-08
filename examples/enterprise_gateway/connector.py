"""Print reviewed connector JSON for a disposable Syndra organization."""

from __future__ import annotations

import argparse
import json


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("--endpoint", default="http://127.0.0.1:8121/mcp")
    args = parser.parse_args()
    schema = {
        "type": "object",
        "properties": {
            "expected_revision": {"type": "integer", "minimum": 0},
            "label": {"type": "string", "minLength": 1, "maxLength": 80},
        },
        "required": ["expected_revision", "label"],
        "additionalProperties": False,
    }
    print(json.dumps([{
        "tenant": args.tenant,
        "name": "label-fixture",
        "endpoint": args.endpoint,
        "revision": "v1",
        "allow_private": True,
        "allow_development_http": True,
        "tools": [
            {
                "name": "read_label", "risk": "read_only", "revision": "v1",
                "description": "Read the current label and revision",
            },
            {
                "name": "change_label", "risk": "consequential", "revision": "v1",
                "description": "Change the label only at the specified revision",
                "input_schema": schema,
            },
        ],
    }], indent=2))


if __name__ == "__main__":
    main()

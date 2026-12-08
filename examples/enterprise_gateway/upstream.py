"""Disposable SQLite-backed MCP fixture served by the official MCP SDK v2."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TypedDict

from mcp.server import MCPServer


class Label(TypedDict):
    label: str
    revision: int


class Change(TypedDict):
    changed: bool
    revision: int


database = Path(os.environ.get("SYNDRA_MCP_FIXTURE_DB", ".syndra/mcp-fixture.sqlite3"))
database.parent.mkdir(parents=True, exist_ok=True)
with closing(sqlite3.connect(database)) as initial:
    with initial:
        initial.execute(
            "CREATE TABLE IF NOT EXISTS label (id INTEGER PRIMARY KEY, value TEXT NOT NULL, revision INTEGER NOT NULL)"
        )
        initial.execute("INSERT OR IGNORE INTO label VALUES (1, 'new', 0)")

server = MCPServer("Syndra owned example", version="1")


@server.tool()
def read_label() -> Label:
    """Read the current label revision from the owned fixture."""
    with closing(sqlite3.connect(database)) as connection:
        value, revision = connection.execute("SELECT value, revision FROM label WHERE id = 1").fetchone()
    return {"label": value, "revision": revision}


@server.tool()
def change_label(expected_revision: int, label: str) -> Change:
    """Change the label only if the requested revision remains current."""
    if expected_revision < 0 or not 1 <= len(label) <= 80:
        raise ValueError("Use a nonnegative revision and a label between 1 and 80 characters")
    with closing(sqlite3.connect(database)) as connection:
        with connection:
            updated = connection.execute(
                "UPDATE label SET value = ?, revision = revision + 1 WHERE id = 1 AND revision = ?",
                (label, expected_revision),
            )
            revision = connection.execute("SELECT revision FROM label WHERE id = 1").fetchone()[0]
            return {"changed": updated.rowcount == 1, "revision": revision}


app = server.streamable_http_app(json_response=True, stateless_http=True)

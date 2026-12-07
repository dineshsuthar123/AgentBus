"""Owned acceptance peer with separate credentials and durable invoice history."""

from __future__ import annotations

import argparse
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
import time


DATABASE = Path("/invoice-state/invoices.sqlite3")
OBSERVATION_ENABLED = Path("/tmp/mediation-observation-enabled")
PORT = 19865


def snapshot() -> dict:
    with sqlite3.connect(DATABASE) as database:
        database.row_factory = sqlite3.Row
        return {
            name: [dict(row) for row in database.execute(query)]
            for name, query in {
                "invoices": "SELECT * FROM invoices ORDER BY invoice",
                "operations": "SELECT * FROM operations ORDER BY operation_id",
                "history": "SELECT * FROM history ORDER BY invoice,revision",
                "records": "SELECT phase,operation_id FROM peer_records ORDER BY sequence",
            }.items()
        }


def serve() -> None:
    writer = os.environ["SYNDRA_MEDIATION_WRITER"]
    observer = os.environ["SYNDRA_MEDIATION_OBSERVER"]
    if writer == observer:
        raise RuntimeError("Use distinct fixture credentials")
    with sqlite3.connect(DATABASE) as database:
        database.executescript("""
            CREATE TABLE IF NOT EXISTS invoices (invoice TEXT PRIMARY KEY, revision INTEGER NOT NULL, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS operations (
                operation_id TEXT PRIMARY KEY, invoice TEXT NOT NULL, expected_revision INTEGER NOT NULL,
                status TEXT NOT NULL, result TEXT NOT NULL, revision INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history (
                invoice TEXT NOT NULL, revision INTEGER NOT NULL, operation_id TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY (invoice,revision)
            );
            CREATE TABLE IF NOT EXISTS peer_records (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, phase TEXT NOT NULL, operation_id TEXT NOT NULL
            );
            INSERT OR IGNORE INTO invoices VALUES ('reviewed',0,'draft'), ('after-lockdown',0,'draft');
        """)

    class InvoiceHandler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _reply(self, status: int, body: dict | None = None) -> None:
            wire = json.dumps(body or {}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            try:
                self.wfile.write(wire)
            except (BrokenPipeError, ConnectionResetError):
                # A worker process can be stopped during an observation.
                pass

        def do_PATCH(self) -> None:
            if self.headers.get("Authorization") != f"Bearer {writer}":
                self._reply(401)
                return
            route = self.path.strip("/").split("/")
            if len(route) != 4 or route[:2] != ["v1", "invoices"] or route[3] != "status":
                self._reply(404)
                return
            invoice = route[2]
            operation = self.headers["Idempotency-Key"]
            expected = int(self.headers["If-Match"].strip('"'))
            requested = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["status"]
            with sqlite3.connect(DATABASE) as database:
                database.execute("BEGIN IMMEDIATE")
                current = database.execute("SELECT revision FROM invoices WHERE invoice = ?", (invoice,)).fetchone()
                if current is None:
                    self._reply(404)
                    return
                revision, = current
                prior = database.execute(
                    "SELECT invoice,expected_revision,status FROM operations WHERE operation_id = ?", (operation,),
                ).fetchone()
                if prior is not None and prior != (invoice, expected, requested):
                    self._reply(409)
                    return
                if prior is None:
                    result = "conflict"
                    if revision == expected:
                        revision += 1
                        result = "applied"
                        database.execute("UPDATE invoices SET revision = ?,status = ? WHERE invoice = ?",
                                         (revision, requested, invoice))
                        database.execute("INSERT INTO history VALUES (?, ?, ?, ?)",
                                         (invoice, revision, operation, requested))
                    database.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?)",
                                     (operation, invoice, expected, requested, result, revision))
                database.execute("INSERT INTO peer_records (phase,operation_id) VALUES ('write_received',?)",
                                 (operation,))
            # Simulate an acknowledged domain commit with a lost transport response.
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)

        def do_GET(self) -> None:
            if self.headers.get("Authorization") != f"Bearer {observer}":
                self._reply(401)
                return
            route = self.path.strip("/").split("/")
            if len(route) == 3 and route[:2] == ["v1", "operations"]:
                operation = route[2]
                with sqlite3.connect(DATABASE) as database:
                    database.row_factory = sqlite3.Row
                    row = database.execute("SELECT * FROM operations WHERE operation_id = ?",
                                           (operation,)).fetchone()
                    database.execute("INSERT INTO peer_records (phase,operation_id) VALUES ('operation_read',?)",
                                     (operation,))
                # Enable observations after the first worker has exited.
                deadline = time.monotonic() + 8
                while not OBSERVATION_ENABLED.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self._reply(200 if row and OBSERVATION_ENABLED.exists() else 404,
                            dict(row) if row and OBSERVATION_ENABLED.exists() else None)
                return
            if len(route) == 5 and route[:2] == ["v1", "invoices"] and route[3] == "revisions":
                with sqlite3.connect(DATABASE) as database:
                    database.row_factory = sqlite3.Row
                    row = database.execute("SELECT * FROM history WHERE invoice = ? AND revision = ?",
                                           (route[2], route[4])).fetchone()
                    if row is not None:
                        database.execute("INSERT INTO peer_records (phase,operation_id) VALUES ('revision_read',?)",
                                         (row["operation_id"],))
                self._reply(200 if row else 404, dict(row) if row else None)
                return
            self._reply(404)

    with ThreadingHTTPServer(("127.0.0.1", PORT), InvoiceHandler) as server:
        server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "snapshot", "allow-observation", "ready"))
    args = parser.parse_args()
    if args.command == "serve":
        serve()
    elif args.command == "snapshot":
        print(json.dumps(snapshot(), sort_keys=True))
    elif args.command == "allow-observation":
        OBSERVATION_ENABLED.touch(exist_ok=True)
    else:
        connection = HTTPConnection("127.0.0.1", PORT, timeout=1)
        try:
            connection.request("GET", "/v1/operations/owned-fixture-probe")
            if connection.getresponse().status != 401:
                raise RuntimeError("The invoice target is not enforcing observer authentication")
        finally:
            connection.close()


if __name__ == "__main__":
    main()
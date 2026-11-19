"""Private first-launch receiver and independent per-message outbox worker."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError

from agentbus.onboarding.common import (
    CAPABILITY, EVENT_ID, MILESTONE, RETENTION, PrivateDatabase, Registration, digest, email_address, endpoint,
)

_MAX_BODY = 4096
_RETRY_WINDOW = 23 * 60 * 60  # Resend retains idempotency keys for 24 hours.
_LEASE = 60
_SCHEMA = (
    "CREATE TABLE capabilities (token_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL, bound_event TEXT)",
    """CREATE TABLE events (id TEXT PRIMARY KEY, token_hash TEXT NOT NULL, expires INTEGER NOT NULL)""",
    """CREATE TABLE delivery (
        event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE, kind TEXT NOT NULL,
        payload TEXT, state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        first_attempt INTEGER, next_attempt INTEGER NOT NULL DEFAULT 0, lease TEXT,
        PRIMARY KEY (event_id, kind)
    )""",
    "CREATE INDEX delivery_due ON delivery(state, next_attempt)",
)


class Receiver:
    def __init__(self, directory: Path, *, sender: str, founder: str, api_key: str,
                 guide: str, help_url: str, provider_url: str = "https://api.resend.com/emails"):
        self.db = PrivateDatabase(directory, _SCHEMA)
        self.sender = email_address(sender)
        self.founder = email_address(founder)
        self.guide = endpoint(guide)
        self.help_url = endpoint(help_url)
        self.provider_url = endpoint(provider_url, loopback=True)
        self.api_key = api_key
        if not api_key.strip():
            raise ValueError("A transactional email API key is required.")

    @staticmethod
    def issue(directory: Path) -> str:
        token = secrets.token_urlsafe(32)
        with PrivateDatabase(directory, _SCHEMA).transaction() as db:
            db.execute("INSERT INTO capabilities (token_hash, expires) VALUES (?, ?)",
                       (digest(token), int(time.time()) + RETENTION))
        return token

    def authorized(self, token_hash: str) -> bool:
        now = int(time.time())
        with self.db.transaction() as db:
            return db.execute("""SELECT 1 FROM capabilities c WHERE token_hash = ? AND
                (expires > ? OR EXISTS (SELECT 1 FROM events e WHERE e.id = c.bound_event AND e.expires > ?))""",
                              (token_hash, now, now)).fetchone() is not None

    def register(self, token_hash: str, event: Registration) -> dict:
        now = int(time.time())
        with self.db.transaction() as db:
            token = db.execute("SELECT * FROM capabilities WHERE token_hash = ?", (token_hash,)).fetchone()
            if not token:
                raise HTTPException(401, "Registration invitation unavailable.")
            if token["bound_event"] is not None:
                if token["bound_event"] != event.event_id:
                    raise HTTPException(409, "Invitation already used.")
                return self._status(db, token_hash, event.event_id, now)
            if token["expires"] <= now:
                raise HTTPException(410, "Registration invitation expired.")
            if db.execute("SELECT 1 FROM events WHERE id = ?", (event.event_id,)).fetchone():
                raise HTTPException(409, "Event already registered.")
            expires = min(now + RETENTION, int(event.observed_at.timestamp()) + RETENTION)
            if expires <= now:
                raise HTTPException(410, "Registration window expired.")
            db.execute("INSERT INTO events VALUES (?, ?, ?)", (event.event_id, token_hash, expires))
            db.execute("UPDATE capabilities SET bound_event = ? WHERE token_hash = ?", (event.event_id, token_hash))
            for kind, message in self._messages(event).items():
                db.execute("INSERT INTO delivery (event_id, kind, payload) VALUES (?, ?, ?)",
                           (event.event_id, kind, json.dumps(message, ensure_ascii=False)))
            return self._status(db, token_hash, event.event_id, now)

    def status(self, token_hash: str, event_id: str) -> dict:
        with self.db.transaction() as db:
            return self._status(db, token_hash, event_id, int(time.time()))

    @staticmethod
    def _status(db: sqlite3.Connection, token_hash: str, event_id: str, now: int) -> dict:
        if not db.execute("SELECT 1 FROM events WHERE id = ? AND token_hash = ? AND expires > ?",
                          (event_id, token_hash, now)).fetchone():
            raise HTTPException(410, "Registration receipt unavailable.")
        states = dict(db.execute("SELECT kind, state FROM delivery WHERE event_id = ?", (event_id,)).fetchall())
        state = "sent" if set(states.values()) == {"sent"} else "accepted"
        if "queued" not in states.values() and "unconfirmed" in states.values():
            state = "unconfirmed"
        return {"state": state, "deliveries": states}

    def _messages(self, event: Registration) -> dict[str, dict]:
        timestamp = event.observed_at.isoformat(timespec="seconds")
        fields = (
            ("Preferred name", event.name), ("Email", event.email), ("Observed at (UTC)", timestamp),
            ("Syndra version", event.version), ("Platform", event.platform),
        )
        detail_text = "\n".join(f"{label}: {value}" for label, value in fields)
        detail_html = "".join(f"<dt>{label}</dt><dd>{escape(value)}</dd>" for label, value in fields)
        return {
            "founder": {
                "from": self.sender, "to": [self.founder], "subject": "New Syndra first successful launch",
                "text": f"A user chose to share their Syndra {MILESTONE}.\n\n{detail_text}",
                "html": f"<h1>New Syndra {MILESTONE}</h1><p>A Studio user chose to share this milestone.</p><dl>{detail_html}</dl>",
            },
            "user": {
                "from": self.sender, "to": [event.email], "subject": "Thanks for trying Syndra",
                "text": f"Hi {event.name},\n\nThanks for sharing your {MILESTONE} of Syndra Studio.\n\n"
                        f"Open the First Run guide: {self.guide}\n\nGet help: {self.help_url}",
                "html": f"<h1>Thanks for trying Syndra</h1><p>Hi {escape(event.name)},</p>"
                        f"<p>Thanks for sharing your {MILESTONE} of Syndra Studio.</p>"
                        f'<p><a href="{escape(self.guide, quote=True)}">Open the First Run guide</a></p>'
                        f'<p><a href="{escape(self.help_url, quote=True)}">Get help</a></p>',
            },
        }

    def deliver_one(self) -> bool:
        now = int(time.time())
        lease = secrets.token_hex(16)
        with self.db.transaction() as db:
            db.execute("DELETE FROM events WHERE expires <= ?", (now,))
            db.execute("""DELETE FROM capabilities WHERE expires <= ? AND NOT EXISTS
                       (SELECT 1 FROM events WHERE id = capabilities.bound_event)""", (now,))
            db.execute("""UPDATE delivery SET state = 'unconfirmed', payload = NULL, lease = NULL
                       WHERE state = 'queued' AND first_attempt <= ?""", (now - _RETRY_WINDOW,))
            row = db.execute("""SELECT * FROM delivery WHERE state = 'queued' AND next_attempt <= ?
                             ORDER BY next_attempt, event_id, kind LIMIT 1""", (now,)).fetchone()
            if not row:
                return False
            key = (row["event_id"], row["kind"])
            db.execute("""UPDATE delivery SET attempts = attempts + 1, first_attempt = coalesce(first_attempt, ?),
                       next_attempt = ?, lease = ? WHERE event_id = ? AND kind = ?""", (now, now + _LEASE, lease, *key))

        state = self._send(row)
        with self.db.transaction() as db:
            if state == "queued":
                delay = min(30 * 2 ** min(row["attempts"], 7), 3600)
                db.execute("UPDATE delivery SET next_attempt = ?, lease = NULL WHERE event_id = ? AND kind = ? AND lease = ?",
                           (int(time.time()) + delay, *key, lease))
            else:
                db.execute("UPDATE delivery SET state = ?, payload = NULL, lease = NULL WHERE event_id = ? AND kind = ? AND lease = ?",
                           (state, *key, lease))
        return True

    def _send(self, row: sqlite3.Row) -> str:
        key = f"syndra-first-launch/{row['event_id']}/{row['kind']}"
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.post(self.provider_url, data=row["payload"].encode(), timeout=(3, 8), allow_redirects=False,
                                        headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                                                 "Idempotency-Key": key})
            if response.ok and response.status_code < 300 and response.json().get("id"):
                return "sent"
            if response.status_code == 409:
                if response.json().get("name") == "invalid_idempotent_request":
                    return "unconfirmed"
            elif 400 <= response.status_code < 500 and response.status_code not in {401, 403, 408, 425, 429}:
                return "unconfirmed"
        except (requests.RequestException, ValueError, AttributeError):
            pass
        return "queued"


def create_receiver(receiver: Receiver, *, worker: bool = True) -> FastAPI:
    async def deliver() -> None:
        while True:
            try:
                changed = await asyncio.to_thread(receiver.deliver_one)
            except sqlite3.OperationalError:
                changed = False
            await asyncio.sleep(0.05 if changed else 2)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(deliver()) if worker else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    async def authorized_body(request: Request) -> tuple[str, bytes]:
        prefix, _, token = request.headers.get("authorization", "").partition(" ")
        if request.headers.get("origin") or prefix != "Bearer" or not CAPABILITY.fullmatch(token):
            raise HTTPException(401, "Registration invitation required.")
        key = digest(token)
        if not await asyncio.to_thread(receiver.authorized, key):
            raise HTTPException(401, "Registration invitation unavailable.")
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            raise HTTPException(415, "Use application/json.")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_BODY:
                raise HTTPException(413, "Registration request too large.")
            body.extend(chunk)
        return key, bytes(body)

    @app.post("/v1/register", status_code=202)
    async def register(request: Request):
        key, body = await authorized_body(request)
        try:
            event = Registration.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "Invalid first-launch registration.") from None
        return await asyncio.to_thread(receiver.register, key, event)

    @app.post("/v1/status")
    async def status(request: Request):
        key, body = await authorized_body(request)
        try:
            data = json.loads(body)
            event_id = data["event_id"]
            if set(data) != {"event_id"} or not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise HTTPException(422, "Invalid registration receipt request.") from None
        return await asyncio.to_thread(receiver.status, key, event_id)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("issue", "serve"))
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.command == "issue":
        print(Receiver.issue(args.data_dir))
        return
    import uvicorn

    try:
        receiver = Receiver(args.data_dir, sender=os.environ["SYNDRA_INSTALL_FROM"],
                            founder=os.environ["SYNDRA_INSTALL_NOTIFY_TO"], api_key=os.environ["SYNDRA_INSTALL_RESEND_API_KEY"],
                            guide=os.environ["SYNDRA_INSTALL_GUIDE_URL"], help_url=os.environ["SYNDRA_INSTALL_HELP_URL"])
    except (KeyError, ValueError, OSError):
        parser.exit(2, "Configure the first-launch sender, founder, API key, HTTPS URLs, and private data directory.\n")
    uvicorn.run(create_receiver(receiver), host="127.0.0.1", port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()

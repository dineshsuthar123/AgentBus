from __future__ import annotations

import os
import sqlite3
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import requests

from agentbus import __version__
from agentbus.onboarding.common import CAPABILITY, RETENTION, Contact, PrivateDatabase, digest, endpoint

_SCHEMA = ("""
    CREATE TABLE first_launch (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        event_id TEXT NOT NULL, observed_at INTEGER NOT NULL, platform TEXT NOT NULL, version TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'offer', name TEXT, email TEXT, binding TEXT,
        next_retry INTEGER NOT NULL DEFAULT 0
    )
""",)


def _user_directory() -> Path:
    installation = digest(os.path.normcase(str(Path(sys.prefix).resolve())))
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return root / "Syndra" / "onboarding" / installation
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return root / "syndra" / "onboarding" / installation


class LocalOnboarding:
    def __init__(self, directory: Path, url: str = "", capability: str = ""):
        self.directory = directory
        self.url = ""
        self.capability = ""
        if url and CAPABILITY.fullmatch(capability):
            try:
                self.url = endpoint(url, loopback=True).rstrip("/")
                self.capability = capability
            except ValueError:
                pass
        self.binding = digest(f"{self.url}\n{self.capability}") if self.url else None

    @classmethod
    def from_environment(cls) -> LocalOnboarding:
        return cls(_user_directory(), os.environ.get("SYNDRA_INSTALL_REGISTRATION_URL", ""),
                   os.environ.get("SYNDRA_INSTALL_REGISTRATION_TOKEN", ""))

    def visit(self, *, contact: Contact | None = None, skip: bool = False, retry: bool = False) -> str:
        database = PrivateDatabase(self.directory, _SCHEMA)
        now = int(time.time())
        with database.transaction() as db:
            row = db.execute("SELECT * FROM first_launch").fetchone()
            if row is None:
                if contact or skip or retry:
                    return "unavailable"
                db.execute(
                    "INSERT INTO first_launch (singleton, event_id, observed_at, platform, version) VALUES (1, ?, ?, ?, ?)",
                    (uuid.uuid4().hex, now, sys.platform, __version__),
                )
                return "offer" if self.binding else "unavailable"
            if row["state"] in {"offer", "queued", "accepted"} and now - row["observed_at"] >= RETENTION:
                db.execute("UPDATE first_launch SET state = 'expired', name = NULL, email = NULL, binding = NULL")
                return "expired"
            if row["state"] == "offer":
                if skip:
                    db.execute("UPDATE first_launch SET state = 'skipped'")
                    return "skipped"
                if not self.binding:
                    return "unavailable"
                if contact:
                    db.execute(
                        "UPDATE first_launch SET state = 'queued', name = ?, email = ?, binding = ?",
                        (contact.name, contact.email, self.binding),
                    )
                    return "queued"
            if row["state"] not in {"queued", "accepted"} or not retry:
                return row["state"]
            if row["binding"] != self.binding or row["next_retry"] > now:
                return row["state"]
            db.execute("UPDATE first_launch SET next_retry = ?", (now + 15,))

        state = self._sync(row)
        if state:
            with database.transaction() as db:
                db.execute(
                    "UPDATE first_launch SET state = ?, name = NULL, email = NULL WHERE state IN ('queued', 'accepted')",
                    (state,),
                )
            return state
        return row["state"]

    def _sync(self, row: sqlite3.Row) -> str | None:
        payload = {"event_id": row["event_id"]}
        action = "status"
        if row["state"] == "queued":
            action = "register"
            payload.update(
                observed_at=datetime.fromtimestamp(row["observed_at"], UTC).isoformat(),
                platform=row["platform"], version=row["version"], consent="first-launch-v1",
                name=row["name"], email=row["email"],
            )
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.post(f"{self.url}/v1/{action}", json=payload,
                                        headers={"Authorization": f"Bearer {self.capability}"},
                                        timeout=(3, 4), allow_redirects=False)
            if response.status_code in {400, 401, 403, 409, 410, 422}:
                return "unconfirmed"
            if response.status_code in {200, 202}:
                remote = response.json().get("state")
                if remote in {"sent", "accepted", "unconfirmed"}:
                    return remote
        except (requests.RequestException, ValueError, AttributeError):
            pass
        return None

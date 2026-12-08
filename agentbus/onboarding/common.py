from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

RETENTION = 7 * 24 * 60 * 60
MILESTONE = "first successful launch"
CAPABILITY = re.compile(r"[A-Za-z0-9_-]{43}")
EVENT_ID = re.compile(r"[a-f0-9]{32}")
EMAIL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def email_address(value: str) -> str:
    value = value.strip()
    if len(value) > 254 or not EMAIL.fullmatch(value):
        raise ValueError("Enter a valid email address.")
    local, domain = value.rsplit("@", 1)
    if len(local) > 64:
        raise ValueError("Enter a valid email address.")
    return f"{local}@{domain.lower()}"


def endpoint(value: str, *, loopback: bool = False) -> str:
    if any(character.isspace() or not character.isprintable() for character in value):
        raise ValueError("Use an HTTPS URL or a numeric loopback sandbox URL.")
    url = urlsplit(value)
    secure = url.scheme == "https" and bool(url.hostname)
    local = loopback and url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"}
    if not (secure or local) or url.username is not None or url.password is not None or url.query or url.fragment:
        raise ValueError("Use an HTTPS URL or a numeric loopback sandbox URL.")
    return value


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)
    name: str = Field(min_length=1, max_length=80)
    email: str = Field(min_length=3, max_length=254)

    @field_validator("name")
    @classmethod
    def safe_name(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Enter a name without control characters.")
        return value

    @field_validator("email")
    @classmethod
    def safe_email(cls, value: str) -> str:
        return email_address(value)


class Registration(Contact):
    event_id: str = Field(pattern=r"^[a-f0-9]{32}$", min_length=32, max_length=32)
    observed_at: datetime
    platform: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,23}$")
    version: str = Field(pattern=r"^[a-zA-Z0-9.+-]{1,32}$")
    consent: str = Field(pattern=r"^first-launch-v1$")

    @field_validator("observed_at")
    @classmethod
    def observed_recently(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("A UTC timestamp is required.")
        value = value.astimezone(UTC)
        age = (datetime.now(UTC) - value).total_seconds()
        if not -300 <= age <= RETENTION:
            raise ValueError("First launch timestamp outside the registration window.")
        return value


class PrivateDatabase:
    def __init__(self, directory: Path, schema: tuple[str, ...]):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or (directory / "onboarding.sqlite3").is_symlink():
            raise OSError("Onboarding database must be in a private directory.")
        if os.name != "nt" and directory.stat().st_mode & 0o077:
            raise OSError("Onboarding directory must restrict access to its owner.")
        self.path = directory / "onboarding.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        with self.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in schema:
                    db.execute(statement)
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise OSError("Unsupported onboarding database schema.")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA secure_delete = ON")
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

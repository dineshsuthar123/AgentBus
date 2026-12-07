"""Confirm the transaction boundary used by the synchronous dispatch profile."""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterator

import psycopg
from psycopg.rows import dict_row

if TYPE_CHECKING:
    from psycopg.errors import Diagnostic

ENVIRONMENT = "SYNDRA_ENTERPRISE_DB_DURABILITY"
LOCAL = "local"
SYNCHRONOUS = "remote_apply"


class DurabilityUnavailable(psycopg.OperationalError):
    """A write must not start from this connection or transaction."""


class CommitUnconfirmed(DurabilityUnavailable):
    """The server may have committed locally without confirming replication."""


def configured_durability() -> str:
    value = os.getenv(ENVIRONMENT, LOCAL)
    if value not in {LOCAL, SYNCHRONOUS}:
        raise ValueError(f"{ENVIRONMENT} must be local or remote_apply")
    return value


def check_primary(connection: psycopg.Connection, *, check_transaction: bool = False) -> None:
    # Patroni owns standby eligibility. An empty synchronous standby list is unsafe
    # even with remote_apply, since that setting then provides only local durability.
    with connection.cursor(row_factory=dict_row) as cursor:
        state = cursor.execute(
            """
            SELECT pg_catalog.pg_is_in_recovery() AS standby,
                pg_catalog.current_setting('transaction_read_only') AS read_only,
                pg_catalog.current_setting('fsync') AS fsync,
                pg_catalog.current_setting('synchronous_standby_names') AS standby_names,
                pg_catalog.current_setting('synchronous_commit') AS commit_mode,
                pg_catalog.current_setting('client_min_messages') AS notice_floor
            """
        ).fetchone()
    if state["standby"] or state["read_only"] != "off" or state["fsync"] != "on" or not state["standby_names"].strip():
        raise DurabilityUnavailable("Synchronous commit requires a writable primary with configured synchronous standbys")
    if check_transaction and (state["commit_mode"] != SYNCHRONOUS or state["notice_floor"] != "warning"):
        raise DurabilityUnavailable("The synchronous transaction settings changed before commit")


@contextmanager
def durable_transaction(connection: psycopg.Connection, mode: str) -> Iterator[None]:
    if mode == LOCAL:
        with connection.transaction():
            yield
        return

    commit_started = False
    commit_warning = False

    def capture_notice(notice: Diagnostic) -> None:
        nonlocal commit_warning
        if commit_started and notice.severity_nonlocalized == "WARNING":
            commit_warning = True

    connection.add_notice_handler(capture_notice)
    try:
        with connection.transaction():
            connection.execute("SET LOCAL synchronous_commit = 'remote_apply'")
            connection.execute("SET LOCAL client_min_messages = 'warning'")
            yield
            check_primary(connection, check_transaction=True)
            commit_started = True
        # PostgreSQL can acknowledge COMMIT and send a WARNING when cancellation
        # stops its replication wait. Treat this as unknown even on success status.
        if commit_warning:
            raise CommitUnconfirmed("PostgreSQL did not confirm synchronous commit")
    finally:
        connection.remove_notice_handler(capture_notice)

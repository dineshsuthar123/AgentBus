"""Wait for the service image's complete schema before launching a worker."""

import logging
import os
import signal
import sys
import time

import psycopg

from agentbus.enterprise.db import Database


def wait_for_schema() -> int:
    # Use a fresh restricted connection even after a failed pool startup.
    for attempt in range(60):
        if attempt:
            time.sleep(2)
        db = Database(os.environ["SYNDRA_ENTERPRISE_DSN"], max_size=1)
        try:
            db.open()
            db.check()
            return 0
        except (psycopg.Error, RuntimeError):
            # The migration Job may still be creating tables or granting access.
            continue
        finally:
            db.close()
    return 1


if __name__ == "__main__":
    # Bound even a stalled query on the Linux service image. Never log connection details.
    signal.alarm(150)
    logging.disable(logging.CRITICAL)
    try:
        status = wait_for_schema()
    except (KeyError, OSError, ValueError, RuntimeError, psycopg.Error):
        status = 1
    if status:
        print("Worker database readiness check failed.", file=sys.stderr)
    raise SystemExit(status)

"""Wait for the service image's complete schema before starting an API or worker."""

import logging
import os
import sys
import threading
import time

import psycopg

from agentbus.enterprise.db import Database


def wait_for_schema(component: str) -> int:
    if component not in {"api", "worker", "siem"}:
        return 1
    # Use a fresh restricted connection even after a failed pool startup.
    for attempt in range(60):
        if attempt:
            time.sleep(2)
        db = Database(os.environ["SYNDRA_ENTERPRISE_DSN"], max_size=1)
        try:
            db.open()
            # Only the API serves operator recovery routes during quarantine.
            if component == "api":
                db.check(allow_quarantine=True)
            else:
                db.check()
            return 0
        except (psycopg.Error, RuntimeError):
            # The migration Job may still be creating tables or granting access.
            continue
        finally:
            db.close()
    return 1


if __name__ == "__main__":
    # Linux PID 1 ignores the default SIGALRM action. Bound stalled driver calls
    # independently of the main thread, without logging connection details.
    watchdog = threading.Timer(150, os._exit, args=(1,))
    watchdog.daemon = True
    watchdog.start()
    logging.disable(logging.CRITICAL)
    try:
        (component,) = sys.argv[1:]
        status = wait_for_schema(component)
    except (KeyError, OSError, ValueError, RuntimeError, psycopg.Error):
        status = 1
    if status:
        print("Enterprise database readiness check failed.", file=sys.stderr)
    raise SystemExit(status)

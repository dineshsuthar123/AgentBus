"""Wake a polling worker when committed PostgreSQL queue state changes."""

from contextlib import closing, contextmanager
from threading import Event, Thread

import psycopg


@contextmanager
def workflow_notifications(dsn: str, wake: Event, *, enabled: bool):
    if not enabled:
        yield
        return

    shutdown = Event()

    def listen():
        while not shutdown.is_set():
            try:
                with psycopg.connect(dsn, autocommit=True, connect_timeout=2) as connection:
                    connection.execute("LISTEN syndra_runtime_changed")
                    # Coalesce delivered notifications into one local wake signal.
                    while not shutdown.is_set():
                        with closing(connection.notifies(timeout=0.5, stop_after=1)) as notices:
                            for _ in notices:
                                wake.set()
            except psycopg.Error:
                shutdown.wait(2)

    thread = Thread(target=listen, name="syndra-runtime-notifications", daemon=True)
    thread.start()
    try:
        yield
    finally:
        shutdown.set()
        thread.join(timeout=3)

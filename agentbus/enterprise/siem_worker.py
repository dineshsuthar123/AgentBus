"""Run the network-facing audit delivery worker separately from workflow execution."""
from __future__ import annotations

import logging
import os
import re
import signal
import threading

import psycopg

from .db import Database, TENANT_PATTERN
from .siem_delivery import SiemDelivery, load_siem_collectors

logger = logging.getLogger(__name__)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    tenants = tuple(dict.fromkeys(
        value.strip() for value in os.getenv("SYNDRA_ENTERPRISE_SIEM_TENANTS", "").split(",") if value.strip()
    ))
    if not tenants or len(tenants) > 100 or any(re.fullmatch(TENANT_PATTERN, tenant) is None for tenant in tenants):
        logger.error("Configure 1-100 tenant IDs in SYNDRA_ENTERPRISE_SIEM_TENANTS.")
        return 2
    dsn = os.getenv("SYNDRA_ENTERPRISE_DSN")
    if not dsn:
        logger.error("Configure SYNDRA_ENTERPRISE_DSN.")
        return 2
    try:
        collectors = load_siem_collectors(os.getenv("SYNDRA_ENTERPRISE_PREVIEW") == "1")
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    if any(tenant not in collectors for tenant in tenants):
        logger.error("Every worker tenant requires at least one reviewed SIEM collector.")
        return 2

    stop = threading.Event()

    def request_stop(*_) -> None:
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    db = Database(dsn, max_size=2)
    delivery = SiemDelivery(db, collectors)
    try:
        db.open()
        db.check()
        logger.info("SIEM worker ready for %d configured tenants.", len(tenants))
        while not stop.is_set():
            processed = False
            for tenant in tenants:
                if stop.is_set():
                    break
                try:
                    processed = delivery.deliver_once(tenant) or processed
                except psycopg.Error as exc:
                    logger.warning("SIEM database operation unavailable (%s).", type(exc).__name__)
                    stop.wait(2)
                    break
            if not processed:
                stop.wait(0.5)
    except (psycopg.Error, RuntimeError) as exc:
        logger.error("SIEM worker unavailable (%s).", type(exc).__name__)
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

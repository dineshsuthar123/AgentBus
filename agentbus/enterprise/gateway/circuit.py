"""A bounded, per-process upstream recovery circuit."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass


class CircuitOpen(Exception):
    def __init__(self, retry_after: int):
        super().__init__("MCP upstream temporarily unavailable")
        self.retry_after = retry_after


@dataclass
class UpstreamAttempt:
    healthy: bool | None = None


class UpstreamCircuit:
    def __init__(self, failures_before_open: int = 3, recovery_seconds: float = 30):
        self._failure_threshold = failures_before_open
        self._recovery_seconds = recovery_seconds
        self._failures = 0
        self._retry_at: float | None = None
        self._probe_active = False
        self._generation = 0

    @contextmanager
    def admit(self) -> Iterator[UpstreamAttempt]:
        generation = self._generation
        probe = self._retry_at is not None
        if self._retry_at is not None:
            wait = self._retry_at - time.monotonic()
            if wait > 0 or self._probe_active:
                raise CircuitOpen(max(1, math.ceil(wait)))
            self._probe_active = True

        attempt = UpstreamAttempt()
        try:
            yield attempt
        finally:
            self._finish(generation, probe, attempt.healthy)

    def _finish(self, generation: int, probe: bool, healthy: bool | None) -> None:
        if generation != self._generation:
            return
        if probe:
            self._probe_active = False
        if healthy is None:
            # A denied action or a client disconnect supplies no upstream health evidence.
            return
        if healthy:
            self._failures = 0
            self._retry_at = None
            return
        self._failures += 1
        if probe or self._failures >= self._failure_threshold:
            # Results from requests admitted before opening cannot close the circuit.
            self._generation += 1
            self._retry_at = time.monotonic() + self._recovery_seconds

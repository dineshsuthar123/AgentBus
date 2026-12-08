"""Process-local early shedding and authenticated tenant fairness."""
from __future__ import annotations

import math
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Literal

from opentelemetry import metrics
from starlette.responses import JSONResponse

from .telemetry import load_request_timing

Mode = Literal["off", "fixed", "adaptive"]
control_traffic: ContextVar[bool] = ContextVar("enterprise_control_traffic", default=False)

_CONTROL_EXACT = frozenset({
    ("GET", "/healthz"),
    ("GET", "/readyz"),
    ("PUT", "/v1/security/lockdown"),
    ("POST", "/v1/policies"),
})
_CONTROL_PATH = re.compile(
    r"(?:DELETE:/v1/(?:agents/[^/]+/(?:credentials/[^/]+|workload-identity)|members/[^/]+)"
    r"|POST:/v1/(?:actions/[^/]+/(?:cancel|complete|reconcile)|models/requests/[^/]+/(?:cancel|reconcile)"
    r"|policies/[^/]+/restore|runtime/(?:workflow-runs/[^/]+/control/(?:cancel|pause)|jobs/[^/]+/cancel)))\Z"
)
_metric = metrics.get_meter("syndra.enterprise.admission").create_counter("syndra.admission.refusals")
_STATE = "syndra_admission"


@dataclass(frozen=True, slots=True)
class AdmissionSettings:
    mode: Mode = "off"
    minimum: int = 4
    initial: int = 16
    maximum: int = 24
    tenant_limit: int = 12
    control_limit: int = 8

    def __post_init__(self) -> None:
        if self.mode not in ("off", "fixed", "adaptive"):
            raise ValueError("Enterprise admission mode must be off, fixed or adaptive")
        if not (2 <= self.minimum <= self.initial <= self.maximum <= 28
                and 1 <= self.tenant_limit <= self.maximum // 2 and 1 <= self.control_limit <= 8):
            raise ValueError("Invalid enterprise admission bounds")

    @classmethod
    def from_env(cls) -> AdmissionSettings:
        return cls(
            mode=os.getenv("SYNDRA_ENTERPRISE_ADMISSION", "off"),
            minimum=int(os.getenv("SYNDRA_ENTERPRISE_ADMISSION_MIN", "4")),
            initial=int(os.getenv("SYNDRA_ENTERPRISE_ADMISSION_INITIAL", "16")),
            maximum=int(os.getenv("SYNDRA_ENTERPRISE_ADMISSION_MAX", "24")),
            tenant_limit=int(os.getenv("SYNDRA_ENTERPRISE_ADMISSION_TENANT", "12")),
            control_limit=int(os.getenv("SYNDRA_ENTERPRISE_ADMISSION_CONTROL", "8")),
        )


@dataclass(slots=True)
class AdmissionLease:
    controller: AdmissionController
    control: bool
    start: float
    deadline: float | None
    tenant: str | None = None


class AdmissionController:
    def __init__(self, settings: AdmissionSettings):
        self.settings = settings
        self.limit = settings.initial if settings.mode == "adaptive" else settings.maximum
        self._lock = Lock()
        self._execution = 0
        self._control = 0
        self._active_tenants: dict[str, int] = {}
        self._samples = 0
        self._peak = 0
        self._recent = 0.0
        self._baseline = 0.0

    def begin(self, *, control: bool, start: float, deadline: float | None) -> AdmissionLease | None:
        with self._lock:
            if control:
                if self._control >= self.settings.control_limit:
                    return None
                self._control += 1
            else:
                if self._execution >= self.limit:
                    return None
                self._execution += 1
                self._peak = max(self._peak, self._execution)
        return AdmissionLease(self, control, start, deadline)

    def occupancy(self, tenant: str | None) -> dict[str, int]:
        with self._lock:
            return {"limit": self.limit, "execution": self._execution, "control": self._control,
                    "tenant": self._active_tenants.get(tenant, 0) if tenant is not None else 0}

    def identify(self, lease: AdmissionLease, tenant: str, now: float) -> str | None:
        if lease.control:
            return None
        with self._lock:
            if lease.deadline is not None and now + self._recent >= lease.deadline:
                return "deadline"
            if lease.tenant is not None:
                return None if lease.tenant == tenant else "tenant"
            bound = min(self.settings.tenant_limit, max(1, self.limit // 2))
            active = self._active_tenants.get(tenant, 0)
            if active >= bound:
                return "tenant"
            self._active_tenants[tenant] = active + 1
            lease.tenant = tenant
        return None

    def end(self, lease: AdmissionLease, elapsed: float | None) -> None:
        with self._lock:
            if lease.control:
                self._control -= 1
                return
            self._execution -= 1
            if lease.tenant is not None:
                remaining = self._active_tenants[lease.tenant] - 1
                if remaining:
                    self._active_tenants[lease.tenant] = remaining
                else:
                    del self._active_tenants[lease.tenant]
                if elapsed is not None:
                    self._observe(max(0.001, elapsed))

    def _observe(self, elapsed: float) -> None:
        self._recent = self._recent + (elapsed - self._recent) / 8 if self._recent else elapsed
        if self.settings.mode != "adaptive":
            return
        self._baseline = self._baseline + (elapsed - self._baseline) / 64 if self._baseline else elapsed
        self._samples += 1
        if self._samples < 32:
            return
        ratio = max(0.5, min(1.0, self._baseline / self._recent))
        target = self.limit * ratio + math.sqrt(self.limit) / 2
        estimate = (self.limit + target) / 2
        if target < self.limit:
            self.limit = max(self.settings.minimum, math.floor(estimate))
        elif self._peak >= self.limit:
            self.limit = min(self.settings.maximum, math.ceil(estimate))
        self._samples = 0
        self._peak = self._execution


def is_control(method: str, path: str) -> bool:
    return (method, path) in _CONTROL_EXACT or _CONTROL_PATH.fullmatch(f"{method}:{path}") is not None


def _deadline(headers: list[tuple[bytes, bytes]], start: float) -> float | None:
    values = [value for name, value in headers if name == b"x-syndra-deadline-ms"]
    if not values:
        return None
    if len(values) != 1 or re.fullmatch(rb"[0-9]{1,6}", values[0]) is None:
        raise ValueError("Invalid request admission deadline")
    milliseconds = int(values[0])
    if not 1 <= milliseconds <= 120_000:
        raise ValueError("Invalid request admission deadline")
    return start + milliseconds / 1000


def refusal_headers(reason: str) -> dict[str, str]:
    _metric.add(1, {"reason": reason})
    return {"Retry-After": "1", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Syndra-Admission": reason}


def identify_tenant(scope: dict, tenant: str) -> str | None:
    lease = scope.get("state", {}).get(_STATE)
    return lease.controller.identify(lease, tenant, monotonic()) if lease is not None else None


def _overloaded(path: str, reason: str) -> JSONResponse:
    message = "Enterprise admission limit reached"
    payload: dict = {"detail": message}
    if path.startswith("/v1/mcp/") or path == "/v1/a2a":
        payload.update({
            "jsonrpc": "2.0", "id": None,
            "error": {"code": 1004 if path.startswith("/v1/mcp/") else -32603, "message": message},
        })
    return JSONResponse(payload, status_code=429, headers=refusal_headers(reason))


class AdmissionBoundary:
    def __init__(self, app, controller: AdmissionController):
        self.app = app
        self.controller = controller

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        control = is_control(scope["method"], path)
        with load_request_timing(scope["headers"], control=control) as observation:
            await self._execute(scope, receive, send, path, control, observation)

    async def _execute(self, scope, receive, send, path, control, observation):
        start = monotonic()
        try:
            deadline = None if control else _deadline(scope["headers"], start)
        except ValueError:
            response = JSONResponse({"detail": "Invalid request admission deadline"}, status_code=400,
                                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
            await response(scope, receive, send)
            return
        lease = self.controller.begin(control=control, start=start, deadline=deadline)
        if observation is not None:
            observation["admission_ms"] = round((monotonic() - start) * 1000, 3)
            observation["occupancy_on_admission"] = self.controller.occupancy(None)
        if lease is None:
            response = _overloaded(path, "control" if control else "execution")
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})[_STATE] = lease
        marker = control_traffic.set(control)
        elapsed = None
        stream_sample = False

        async def measured_send(message):
            nonlocal elapsed, stream_sample
            if message["type"] == "http.response.start":
                headers_time = monotonic() - lease.start
                if 200 <= message["status"] < 300:
                    stream_sample = self.controller.settings.mode == "adaptive" and any(
                        name == b"content-type" and value.partition(b";")[0].lower() == b"text/event-stream"
                        for name, value in message.get("headers", ())
                    )
                    if not stream_sample:
                        elapsed = headers_time
                if observation is not None:
                    observation.update(headers_ms=round(headers_time * 1000, 3), status=message["status"])
            await send(message)
            if stream_sample and message["type"] == "http.response.body" and not message.get("more_body", False):
                elapsed = monotonic() - lease.start

        try:
            await self.app(scope, receive, measured_send)
        finally:
            control_traffic.reset(marker)
            if observation is not None:
                observation["occupancy_on_release"] = self.controller.occupancy(lease.tenant)
            self.controller.end(lease, elapsed)

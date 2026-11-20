from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

MAX_DOCUMENT_BYTES = 64 * 1024


def canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def digest(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


class DigestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: JsonValue
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def bound_document(self) -> DigestPayload:
        try:
            size = len(canonical_bytes(self.document))
        except (ValueError, RecursionError) as exc:
            raise ValueError("document must be finite, valid JSON") from exc
        if size > MAX_DOCUMENT_BYTES:
            raise ValueError("document exceeds the 64 KiB limit")
        return self


class JobSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["digest.verify.v1"]
    payload: DigestPayload
    idempotency_key: str = Field(min_length=8, max_length=150, pattern=r"^[A-Za-z0-9_.:-]+$")
    priority: int = Field(default=0, ge=-100, le=100, strict=True)
    max_attempts: int = Field(default=3, ge=1, le=5, strict=True)


class RuntimeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool
    max_queued: int = Field(ge=1, le=1000, strict=True)
    max_running: int = Field(ge=1, le=32, strict=True)

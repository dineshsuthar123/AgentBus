"""Render inert text. Never pass response strings to a markup/ANSI parser."""

import json
import re
import unicodedata
from dataclasses import asdict, is_dataclass

from agentbus.security.redaction import is_sensitive_key, redact_text

_JSON_SECRET = re.compile(
    r'(?i)("(?:[\w-]*_)?(?:password|token|secret|authorization|api_key|bearer|credential|cookie)"\s*:\s*)"(?:[^"\\]|\\.)*"'
)
_OPAQUE = re.compile(r"(?<![a-zA-Z0-9_-])se1\.[a-z0-9-]+\.[a-zA-Z0-9_-]{43}")


def visible(text: str, *, multiline: bool = True) -> str:
    text = _JSON_SECRET.sub(r'\1"[REDACTED]"', _OPAQUE.sub("[REDACTED]", text))
    text = redact_text(text, max_chars=1_048_576) or ""
    return "".join(
        ch
        if (multiline and ch == "\n")
        or (
            unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Zp", "Zl"}
            and ch not in "\u034f\ufe0f\ufe0e"
        )
        else f"<U+{ord(ch):04X}>"
        for ch in text
    )


def protected(value):
    from pydantic import BaseModel

    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        return {
            str(k): (
                "[withheld]"
                if (
                    is_sensitive_key(str(k))
                    and not (k == "environment" and isinstance(v, str))
                )
                or str(k).lower()
                in {
                    "prompt",
                    "raw_prompt",
                    "reasoning",
                    "reasoning_content",
                    "chain_of_thought",
                    "hidden_reasoning",
                    "archive_base64",
                    "system_prompt",
                    "developer_prompt",
                    "bearer",
                    "env",
                    "headers",
                }
                else protected(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [protected(v) for v in value]
    if isinstance(value, str):
        return visible(value)
    return value


def render(value) -> str:
    if isinstance(value, str):
        return visible(value)
    return visible(
        json.dumps(protected(value), ensure_ascii=False, indent=2, default=str)
    )

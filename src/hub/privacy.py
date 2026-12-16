"""Diagnostic and export redaction helpers preventing credential or path leaks."""

from __future__ import annotations

import re
from typing import Any

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{10,}"), "<REDACTED_KEY>"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{10,}"), "<REDACTED_KEY>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}"), "<REDACTED_TOKEN>"),
    (
        re.compile(
            r"(?i)\b(HUB_AUTH_TOKEN|auth_token|worker_token|api_key|bearer)"
            r"\s*[:= ]\s*[A-Za-z0-9._-]{8,}"
        ),
        r"\1=<REDACTED>",
    ),
    (re.compile(r"(?i)[A-Z]:\\Users\\[^\\/\s\"']+"), "%USERPROFILE%"),
    (re.compile(r"(?i)[A-Z]:/Users/[^\\/\s\"']+"), "%USERPROFILE%"),
)


# Consume a whole candidate even when its domain is missing or invalid. Otherwise
# the search retries every suffix of a long word. Resume at the end of a match
# so adjacent addresses still get masked, including a leading '+' or '%'.
_EMAIL_CANDIDATE = re.compile(r"[A-Za-z0-9._%+-]+(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})?")


def redact_sensitive_text(text: str) -> str:
    """Scrub API keys, bearer/hub tokens, emails, and user home paths from text."""
    out = text
    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)
    if "@" in out:
        out = _EMAIL_CANDIDATE.sub(lambda m: "<REDACTED_EMAIL>" if m[1] else m[0], out)
    return out


def redact_structure(obj: Any) -> Any:
    """Recursively redact sensitive strings inside nested JSON-like data."""
    if isinstance(obj, str):
        return redact_sensitive_text(obj)
    if isinstance(obj, dict):
        return {k: redact_structure(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_structure(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_structure(item) for item in obj]
    return obj

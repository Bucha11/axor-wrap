"""Personal data and credentials taken out of what production hands over.

A handoff (axor_wrap.handoff) carries a production agent's trace to the team's
coding agents — and through them to a model vendor. What a customer typed (an
email, a phone number, a card) and what the service holds (a token, a key) must
not go with it: they are taken out here, before anything leaves production. The
plane takes them out again on arrival (axor_backend/pii.py, kept in step with
this file).

Each value is replaced by its kind and a short hash — ``[email#3f2a1c]`` — so
the same customer reads as the same token across the trace (a coding agent
can still see that two calls had one input) without the value. Best-effort
patterns, not a proof: the bundle stays production data, untrusted and held,
whatever this finds.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any

# kind -> pattern; order matters: a token is taken before its digits read as
# a phone number
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("jwt", re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[\w.~+/=-]{16,}")),
    ("api_key", re.compile(
        r"\b(?:sk|pk|rk)[-_](?:live|test|ant|proj)?[-_]?[A-Za-z0-9_-]{16,}"
        r"|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}"
        r"|\bxox[abposr]-[A-Za-z0-9-]{10,}|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}")),
    ("secret", re.compile(
        r"(?i)(?<=[\"'\s{,])(?:password|passwd|secret|api[_-]?key|access[_-]?token|token)"
        r"[\"']?\s*[:=]\s*[\"']?(?!\[)[^\s\"',}]{6,}")),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-zA-Z]{2,}\b")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,3})?\b")),
    ("card", re.compile(r"\b(?:\d[ -]?){12,18}\d\b")),
    ("ip", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")),
    ("phone", re.compile(r"(?<![\w.])\+?\d[\d ()-]{8,}\d(?![\w.])")),
)


def _luhn(digits: str) -> bool:
    total, odd = 0, True
    for ch in reversed(digits):
        d = int(ch)
        if not odd:
            d *= 2
            d -= 9 if d > 9 else 0
        total += d
        odd = not odd
    return total % 10 == 0


def _token(kind: str, value: str) -> str:
    return f"[{kind}#{hashlib.sha256(value.encode()).hexdigest()[:6]}]"


def redact_text(text: str, found: Counter | None = None,
                fields: tuple[str, ...] = ()) -> str:
    """``text`` with personal data and credentials replaced; ``found`` counts
    what was taken, by kind. ``fields``: the team's own field names whose
    values always go (``"customer_name": "Ann"``)."""
    found = found if found is not None else Counter()

    def sub(kind: str) -> Any:  # noqa: ANN401
        def one(m: re.Match[str]) -> str:
            value = m.group(0)
            if kind == "card" and not _luhn(re.sub(r"\D", "", value)):
                return value
            if kind == "phone" and (len(re.sub(r"\D", "", value)) < 9 or (
                    # a bare run of digits is an id or a timestamp, not a number to call
                    not value.startswith("+") and value.isdigit())):
                return value
            found[kind] += 1
            return _token(kind, value)
        return one

    for kind, pattern in _PATTERNS:
        text = pattern.sub(sub(kind), text)
    for name in fields:
        value = r"(\"[^\"]*\"|'[^']*'|[^\s,}]+)"
        text = re.sub(rf"(?i)([\"']?{re.escape(name)}[\"']?\s*[:=]\s*){value}",
                      lambda m: (found.update(["field"]) or "")
                      + m.group(1) + _token("field", m.group(2)), text)
    return text


def redact(value: Any, found: Counter | None = None,  # noqa: ANN401
           fields: tuple[str, ...] = ()) -> Any:  # noqa: ANN401
    """Every string in a JSON value, redacted (``redact_text``); a key named
    in ``fields`` has its whole value taken."""
    found = found if found is not None else Counter()
    lowered = {f.lower() for f in fields}
    if isinstance(value, str):
        return redact_text(value, found, fields)
    if isinstance(value, list):
        return [redact(v, found, fields) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in lowered and v not in (None, ""):
                found["field"] += 1
                out[k] = _token("field", str(v))
            else:
                out[k] = redact(v, found, fields)
        return out
    return value

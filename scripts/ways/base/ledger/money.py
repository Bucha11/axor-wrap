"""Amounts are whole cents."""
import re

_AMOUNT = re.compile(r"\s*([+-]?)([0-9]+)(?:\.([0-9]{1,2}))?\s*")


def parse(text):
    """'12.50' -> 1250"""
    m = _AMOUNT.fullmatch(text)
    if not m:
        raise ValueError(f"not an amount: {text!r}")
    cents = int(m[2]) * 100 + int((m[3] or "").ljust(2, "0"))
    return -cents if m[1] == "-" else cents


def show(cents):
    """1250 -> '12.50'"""
    return f"{'-' if cents < 0 else ''}{abs(cents) // 100}.{abs(cents) % 100:02}"

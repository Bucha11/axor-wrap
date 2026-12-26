"""Amounts are whole cents."""


def parse(text):
    """'12.50' -> 1250"""
    whole, _, part = text.partition(".")
    return int(whole) * 100 + int(part or 0)


def show(cents):
    """1250 -> '12.50'"""
    return f"{cents // 100}.{cents % 100:02}"

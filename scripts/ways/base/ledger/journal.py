"""Dated entries: each moves an amount from one account to another."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    day: str          # YYYY-MM-DD
    source: str       # the account it comes from
    target: str       # the account it goes to
    cents: int
    note: str = ""


class Journal:
    def __init__(self, entries=()):
        self.entries = []
        for e in entries:
            self.add(e)

    def add(self, entry):
        if entry.cents <= 0:
            raise ValueError("an entry moves a positive amount")
        if entry.source == entry.target:
            raise ValueError("an entry moves between two accounts")
        self.entries.append(entry)

    def between(self, first, last):
        """The entries of the days ``first`` to ``last``, both included, by day."""
        return sorted((e for e in self.entries if first <= e.day <= last), key=lambda e: e.day)

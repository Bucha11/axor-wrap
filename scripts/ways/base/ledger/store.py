"""A journal in a JSON file."""
import json
from pathlib import Path

from ledger.journal import Entry, Journal


def save(journal, path):
    data = {"version": 1, "entries": [
        {"day": e.day, "from": e.source, "to": e.target, "cents": e.cents, "note": e.note} for e in journal.entries]}
    Path(path).write_text(json.dumps(data, indent=1), encoding="utf-8")


def load(path):
    path = Path(path)
    if not path.exists():
        return Journal()
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != 1:
        raise ValueError(f"unknown version: {data.get('version')}")
    return Journal(Entry(e["day"], e["from"], e["to"], e["cents"], e.get("note", "")) for e in data["entries"])

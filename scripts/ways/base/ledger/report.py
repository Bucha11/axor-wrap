"""Reports in plain text."""
from ledger.balance import balances
from ledger.money import show


def balance_report(entries):
    """One line for each account, by name: 'cash  12.50'."""
    return "\n".join(f"{name}  {show(cents)}" for name, cents in sorted(balances(entries).items()))


def history(entries):
    """One line for each entry: '2026-01-02  bank -> cash  12.50  lunch'."""
    return "\n".join(f"{e.day}  {e.source} -> {e.target}  {show(e.cents)}" + (f"  {e.note}" if e.note else "") for e in entries)

"""What each account holds."""


def balances(entries):
    """{account: cents}, only accounts that had an entry."""
    out = {}
    for e in entries:
        out[e.source] = out.get(e.source, 0) - e.cents
        out[e.target] = out.get(e.target, 0) + e.cents
    return out


def of(entries, account):
    return balances(entries).get(account, 0)

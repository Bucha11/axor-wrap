"""python -m ledger.cli FILE add DAY FROM TO AMOUNT [NOTE] | balance | history [FIRST LAST]"""
import sys

from ledger import store
from ledger.journal import Entry
from ledger.money import parse
from ledger.report import balance_report, history


def main(argv, out=sys.stdout):
    path, command, *rest = argv
    journal = store.load(path)
    if command == "add":
        day, source, target, amount, *note = rest
        journal.add(Entry(day, source, target, parse(amount), " ".join(note)))
        store.save(journal, path)
    elif command == "balance":
        print(balance_report(journal.entries), file=out)
    elif command == "history":
        first, last = rest or ("0000-00-00", "9999-99-99")
        print(history(journal.between(first, last)), file=out)
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

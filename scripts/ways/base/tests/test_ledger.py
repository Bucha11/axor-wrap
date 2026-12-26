import io
import tempfile
import unittest
from pathlib import Path

from ledger import balance, cli, money, report, store
from ledger.journal import Entry, Journal


class Ledger(unittest.TestCase):
    def setUp(self):
        self.journal = Journal([Entry("2026-01-02", "bank", "cash", 5000), Entry("2026-01-03", "cash", "food", 1250, "lunch")])

    def test_money(self):
        self.assertEqual(money.parse("12.50"), 1250)
        self.assertEqual(money.show(1250), "12.50")

    def test_balances(self):
        self.assertEqual(balance.balances(self.journal.entries), {"bank": -5000, "cash": 3750, "food": 1250})
        self.assertEqual(balance.of(self.journal.entries, "cash"), 3750)

    def test_an_entry_moves_something(self):
        for bad in (Entry("2026-01-02", "a", "a", 1), Entry("2026-01-02", "a", "b", 0)):
            with self.assertRaises(ValueError):
                self.journal.add(bad)

    def test_history(self):
        self.assertEqual(report.history(self.journal.between("2026-01-03", "2026-01-31")),
                         "2026-01-03  cash -> food  12.50  lunch")

    def test_the_command_line_keeps_its_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path, out = str(Path(folder) / "book.json"), io.StringIO()
            self.assertEqual(cli.main([path, "add", "2026-01-02", "bank", "cash", "50.00", "atm"]), 0)
            self.assertEqual(cli.main([path, "history"], out), 0)
            self.assertEqual(out.getvalue(), "2026-01-02  bank -> cash  50.00  atm\n")
            self.assertEqual(len(store.load(path).entries), 1)


if __name__ == "__main__":
    unittest.main()

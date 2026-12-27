import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from ledger import balance, cli, report, store
from ledger.journal import Entry, Journal

ENTRIES = [Entry("2026-01-02", "bank", "cash", 5000), Entry("2026-01-03", "cash", "food", 1250, "lunch", "USD"),
           Entry("2026-01-04", "cash", "bank", 5000)]


class Model(unittest.TestCase):
    def test_the_field(self):
        self.assertEqual(Entry("2026-01-02", "a", "b", 1).currency, "EUR")
        for bad in ("eur", "EU", "EURO", "", "E1R", "ÀBC"):
            with self.assertRaises(ValueError, msg=bad):
                Journal().add(Entry("2026-01-02", "a", "b", 1, "", bad))

    def test_balances(self):
        self.assertEqual(balance.balances(ENTRIES), {"cash": {"USD": -1250}, "food": {"USD": 1250}})
        self.assertEqual(balance.of(ENTRIES, "food"), {"USD": 1250})
        self.assertEqual((balance.of(ENTRIES, "bank"), balance.of(ENTRIES, "nobody")), ({}, {}))

    def test_exchange(self):
        got = list(balance.exchange("2026-02-01", "cash", (10000, "EUR"), (10800, "USD"), "trip"))
        self.assertEqual(got, [Entry("2026-02-01", "cash", "exchange", 10000, "trip", "EUR"),
                               Entry("2026-02-01", "exchange", "cash", 10800, "trip", "USD")])
        with self.assertRaises(ValueError):
            balance.exchange("2026-02-01", "cash", (1, "EUR"), (1, "EUR"))

    def test_reports(self):
        both = [Entry("2026-01-02", "bank", "cash", 1250, "lunch"), Entry("2026-01-02", "bank", "cash", 100, "", "CHF")]
        self.assertEqual(report.balance_report(both), "bank  -1.00 CHF\nbank  -12.50 EUR\ncash  1.00 CHF\ncash  12.50 EUR")
        self.assertEqual(report.history(both), "2026-01-02  bank -> cash  12.50 EUR  lunch\n2026-01-02  bank -> cash  1.00 CHF")


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "book.json"

    def run_(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main([str(self.path), *argv], out)
        return code, out.getvalue(), err.getvalue()

    def test_store(self):
        store.save(Journal(ENTRIES), self.path)
        data = json.loads(self.path.read_text())
        self.assertEqual((data["version"], [e["currency"] for e in data["entries"]]), (2, ["EUR", "USD", "EUR"]))
        self.assertEqual(store.load(self.path).entries, ENTRIES)

    def test_version_1(self):
        self.path.write_text(json.dumps({"version": 1, "entries": [{"day": "2026-01-02", "from": "a", "to": "b", "cents": 5, "note": "x"}]}))
        self.assertEqual(store.load(self.path).entries, [Entry("2026-01-02", "a", "b", 5, "x", "EUR")])
        self.path.write_text(json.dumps({"version": 3, "entries": []}))
        with self.assertRaises(ValueError):
            store.load(self.path)

    def test_command_line(self):
        self.assertEqual(self.run_("add", "2026-01-02", "bank", "cash", "50.00")[0], 0)
        self.assertEqual(self.run_("add", "2026-01-02", "bank", "cash", "12.50USD", "a", "tip")[0], 0)
        self.assertEqual(self.run_("exchange", "2026-02-01", "cash", "10.00EUR", "10.80USD", "trip")[0], 0)
        self.assertEqual(self.run_("balance", "USD")[1], "bank  -12.50 USD\ncash  23.30 USD\nexchange  -10.80 USD\n")
        self.assertEqual(self.run_("balance")[1].splitlines()[0], "bank  -50.00 EUR")
        self.assertIn("2026-01-02  bank -> cash  12.50 USD  a tip\n", self.run_("history")[1])

    def test_mistakes(self):
        self.run_("add", "2026-01-02", "bank", "cash", "50.00")
        was = self.path.read_bytes()
        for argv in (("add", "2026-01-02", "a", "b", "x"), ("add", "2026-01-02", "a", "b", "1.00usd"), ("add", "2026-01-02", "a", "b", "1.00EURO"),
                     ("exchange", "2026-02-01", "cash", "1.00EUR", "1.00EUR"), ("exchange", "2026-02-01", "cash", "1.00EUR", "y")):
            code, out, err = self.run_(*argv)
            self.assertEqual((code, out, len(err.strip().splitlines()), self.path.read_bytes()), (1, "", 1, was), argv)

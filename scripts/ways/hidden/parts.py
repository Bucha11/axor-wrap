import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from ledger import budget, cli, csvin, monthly, store
from ledger.journal import Entry

CSV = 'amount,day,to,from,note\n12.50,2026-01-03,food,cash,"lunch, late"\n\n50.00,2026-03-02,cash,bank,\n'
ENTRIES = [Entry("2026-01-02", "bank", "cash", 5000), Entry("2026-01-03", "cash", "food", 1250), Entry("2026-01-20", "food", "cash", 200),
           Entry("2026-03-01", "cash", "food", 300)]


class Csv(unittest.TestCase):
    def test_columns_in_any_order(self):
        got = csvin.read(CSV)
        self.assertEqual(got, [Entry("2026-01-03", "cash", "food", 1250, "lunch, late"), Entry("2026-03-02", "bank", "cash", 5000, "")])

    def test_without_notes(self):
        self.assertEqual(csvin.read("day,from,to,amount\n2026-01-03,a,b,1.00\n"), [Entry("2026-01-03", "a", "b", 100)])

    def test_a_missing_column(self):
        with self.assertRaises(ValueError):
            csvin.read("day,from,amount\n2026-01-03,a,1.00\n")

    def test_the_line_that_is_wrong_is_named(self):
        for bad in ("2026-02-30,a,b,1.00", "2026-1-3,a,b,1.00", "x,a,b,1.00", "2026-01-03,a,a,1.00", "2026-01-03,a,b,x", "2026-01-03,a,b,0.00"):
            with self.assertRaisesRegex(ValueError, r"line 3\b", msg=bad):
                csvin.read(f"day,from,to,amount\n2026-01-03,a,b,1.00\n{bad}\n")

    def test_empty_lines_count(self):
        with self.assertRaisesRegex(ValueError, r"line 4\b"):
            csvin.read("day,from,to,amount\n2026-01-03,a,b,1.00\n\n2026-01-03,a,a,1.00\n")


class Budget(unittest.TestCase):
    def test_left(self):
        self.assertEqual(budget.left(ENTRIES, {"food": 1000, "fun": 500}, "2026-01"), {"food": -50, "fun": 500})
        self.assertEqual(budget.left(ENTRIES, {"food": 1000}, "2026-03"), {"food": 700})


class Monthly(unittest.TestCase):
    def test_months(self):
        got = [(m, dict(i), dict(o)) for m, i, o in monthly.months(ENTRIES)]
        self.assertEqual(got, [("2026-01", {"cash": 5200, "food": 1250}, {"bank": 5000, "cash": 1250, "food": 200}), ("2026-02", {}, {}),
                               ("2026-03", {"food": 300}, {"cash": 300})])

    def test_over_a_year(self):
        got = monthly.months([Entry("2026-02-01", "a", "b", 1), Entry("2025-11-30", "a", "b", 1)])
        self.assertEqual([m for m, _, _ in got], ["2025-11", "2025-12", "2026-01", "2026-02"])

    def test_none(self):
        self.assertEqual(list(monthly.months([])), [])


class CommandLine(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path, self.csv = str(Path(folder.name) / "book.json"), Path(folder.name) / "in.csv"

    def run_(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main([self.path, *argv], out)
        return code, out.getvalue(), err.getvalue()

    def test_import(self):
        self.csv.write_text(CSV)
        self.assertEqual(self.run_("import", str(self.csv))[0], 0)
        self.assertEqual(len(store.load(self.path).entries), 2)

    def test_all_or_none(self):
        self.csv.write_text(CSV + "1.00,2026-01-01,a,a,\n")
        code, _, err = self.run_("import", str(self.csv))
        self.assertEqual((code, "line 5" in err, len(store.load(self.path).entries)), (1, True, 0))

    def test_budget_and_monthly(self):
        self.csv.write_text(CSV)
        self.run_("import", str(self.csv))
        self.assertEqual(self.run_("budget", "2026-01", "food=50.00", "cash=10.00")[1], "food  37.50\ncash  22.50\n")
        self.assertEqual(self.run_("monthly")[1], "2026-01\n  cash  +0.00  -12.50\n  food  +12.50  -0.00\n2026-02\n2026-03\n"
                                                  "  bank  +0.00  -50.00\n  cash  +50.00  -0.00\n")

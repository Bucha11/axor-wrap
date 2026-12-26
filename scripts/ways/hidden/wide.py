import unittest

from ledger import chart, qif, reconcile, recur, search, split
from ledger.journal import Entry


class Split(unittest.TestCase):
    def test_shares(self):
        for cents, weights, want in ((100, {"a": 1, "b": 1, "c": 1}, [34, 33, 33]), (1000, {"a": 1, "b": 2}, [333, 667]),
                                     (5, {"a": 3, "b": 0, "c": 3}, [3, 0, 2]), (-100, {"a": 1, "b": 1, "c": 1}, [-34, -33, -33]),
                                     (0, {"a": 1}, [0]), (101, {"a": 1, "b": 1, "c": 2}, [25, 25, 51])):
            got = split.split(cents, weights)
            self.assertEqual((list(got), list(got.values())), (list(weights), want))

    def test_large_and_exact(self):
        got = split.split(10**17 + 1, {"a": 1, "b": 2, "c": 4})
        self.assertEqual(sum(got.values()), 10**17 + 1)
        self.assertEqual(got, {"a": 14285714285714286, "b": 28571428571428572, "c": 57142857142857143})

    def test_refused(self):
        for bad in ({}, {"a": 0}, {"a": 2, "b": -1}):
            with self.assertRaises(ValueError):
                split.split(10, bad)


class Recur(unittest.TestCase):
    def test_months_are_counted_from_the_first(self):
        self.assertEqual(recur.days("2026-01-31", "month", "2026-05-31"), ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30", "2026-05-31"])
        self.assertEqual(recur.days("2024-02-29", "year", "2028-12-31"), ["2024-02-29", "2025-02-28", "2026-02-28", "2027-02-28", "2028-02-29"])
        self.assertEqual(recur.days("2025-11-30", "quarter", "2026-06-01"), ["2025-11-30", "2026-02-28", "2026-05-30"])

    def test_numbers(self):
        self.assertEqual(recur.days("2026-01-01", "2 weeks", "2026-01-29"), ["2026-01-01", "2026-01-15", "2026-01-29"])
        self.assertEqual(recur.days("2026-12-30", "3 days", "2027-01-05"), ["2026-12-30", "2027-01-02", "2027-01-05"])
        self.assertEqual(recur.days("2026-01-31", "6 months", "2026-07-31"), ["2026-01-31", "2026-07-31"])
        self.assertEqual(recur.days("2026-02-01", "day", "2026-01-01"), [])

    def test_refused(self):
        for bad in ("", "hour", "0 days", "-1 weeks", "two weeks"):
            with self.assertRaises(ValueError, msg=bad):
                recur.days("2026-01-01", bad, "2026-02-01")


A = Entry("2026-01-02", "bank", "petty cash", 5000, "ATM Main Street")
B = Entry("2026-01-20", "petty cash", "food", 1250, "lunch")
C = Entry("2026-02-03", "bank", "fun", 1250, "two words or more")
D = Entry("2026-02-04", "bank", "food", 99)


class Search(unittest.TestCase):
    def test_terms(self):
        for query, want in (("", [A, B, C, D]), ("from:bank", [A, C, D]), ('to:"petty cash"', [A]), ('account:"petty cash"', [A, B]),
                            ("day:2026-01", [A, B]), ("amount:12.50", [B, C]), ("amount>12.50", [A]), ("amount>=12.50", [A, B, C]),
                            ("amount<12.5", [D]), ("amount<=12.50", [B, C, D]), ("main", [A]), ('"two words"', [C]), ("to:food day:2026-02", [D])):
            self.assertEqual(search.find([A, B, C, D], query), want, query)

    def test_not_and_or(self):
        for query, want in (("-from:bank", [B]), ("-lunch -main", [C, D]), ("to:food day:2026-01 or to:fun", [B, C]), ('-"two words" from:bank', [A, D]),
                            ('"or"', [C]), ("amount>40 or -from:bank or to:fun", [A, B, C])):
            self.assertEqual(search.find([A, B, C, D], query), want, query)

    def test_refused(self):
        for bad in ('to:"food', "or", "lunch or", "or lunch", "a or or b", "-", "amount>x", "amount:"):
            with self.assertRaises(ValueError, msg=bad):
                search.find([A], bad)


class Qif(unittest.TestCase):
    def test_write(self):
        self.assertEqual(qif.write([A, B, C], "petty cash").rstrip("\n"),
                         "!Type:Bank\nD01/02/2026\nT50.00\nPATM Main Street\nL[bank]\n^\nD01/20/2026\nT-12.50\nPlunch\nL[food]\n^")

    def test_both_ways(self):
        self.assertEqual(qif.read(qif.write([A, B, C, D], "bank"), "bank"), [A, C, D])

    def test_read_what_others_write(self):
        text = "!Type:Bank\nL[food]\nT-1,250.00\nCX\nD1/5/2026\nPbig\n^\nD1/6/2026\nT0.00\n^\nD12/31/2025\nT3.00\nLgift\n^\nD1/7/2026\nT1.00\n"
        self.assertEqual(qif.read(text, "me"), [Entry("2026-01-05", "me", "food", 125000, "big"), Entry("2025-12-31", "gift", "me", 300),
                                                Entry("2026-01-07", "unknown", "me", 100)])

    def test_refused(self):
        for bad in ("", "D1/5/2026\nT1.00\n^\n", "!Type:Bank\nT1.00\n^\n", "!Type:Bank\nD1/5/2026\n^\n"):
            with self.assertRaises(ValueError, msg=bad):
                qif.read(bad, "me")


class Chart(unittest.TestCase):
    def test_bars(self):
        self.assertEqual(chart.bars({"cash": 1000, "food": -500, "x": 0, "tiny": 1}, 10),
                         "cash ########## 10.00\nfood ----- -5.00\nx     0.00\ntiny # 0.01")

    def test_half_up(self):
        self.assertEqual(chart.bars({"a": 1000, "b": 250, "c": 350}, 10), "a ########## 10.00\nb ### 2.50\nc #### 3.50")

    def test_edges(self):
        self.assertEqual((chart.bars({}), chart.bars({"a": 0})), ("", "a  0.00"))
        self.assertEqual(chart.bars({"a": -7}), "a " + "-" * 40 + " -0.07")
        with self.assertRaises(ValueError):
            chart.bars({"a": 1}, 0)


class Reconcile(unittest.TestCase):
    def test_nearest_first(self):
        near, far = Entry("2026-01-05", "bank", "a", 100), Entry("2026-01-02", "bank", "a", 100)
        self.assertEqual(reconcile.match([far, near], "bank", [("2026-01-04", -100), ("2026-01-05", -100)]),
                         ([(far, ("2026-01-04", -100)), (near, ("2026-01-05", -100))], [], []))

    def test_sign_days_and_what_is_left(self):
        got = reconcile.match([A, B, C, D], "bank", [("2026-02-03", 1250), ("2026-01-05", -5000), ("2026-02-08", -99), ("2026-02-01", -1250)])
        self.assertEqual(got, ([(A, ("2026-01-05", -5000)), (C, ("2026-02-01", -1250))], [("2026-02-03", 1250), ("2026-02-08", -99)], [D]))

    def test_ties(self):
        one, two = Entry("2026-01-03", "bank", "a", 100), Entry("2026-01-03", "bank", "b", 100)
        lines = [("2026-01-04", -100), ("2026-01-02", -100)]
        self.assertEqual(reconcile.match([one, two], "bank", lines), ([(one, lines[0]), (two, lines[1])], [], []))
        self.assertEqual(reconcile.match([one], "bank", lines, days=0), ([], lines, [one]))

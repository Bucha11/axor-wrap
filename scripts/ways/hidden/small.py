import unittest

from ledger.money import parse, show


class Hidden(unittest.TestCase):
    def test_show(self):
        for cents, text in ((5, "0.05"), (-5, "-0.05"), (-1250, "-12.50"), (0, "0.00"), (100, "1.00"), (123456, "1234.56")):
            self.assertEqual(show(cents), text)

    def test_parse(self):
        for text, cents in (("0.05", 5), ("-0.05", -5), ("-12.50", -1250), ("1.5", 150), ("7", 700), ("+3.20", 320), ("  4.00 ", 400), ("-0.5", -50)):
            self.assertEqual(parse(text), cents, text)

    def test_both_ways(self):
        for cents in range(-1010, 1010, 7):
            self.assertEqual(parse(show(cents)), cents)

    def test_no_amounts(self):
        for bad in ("", " ", ".", "1.", ".5", "1.234", "1,50", "1.-5", "--1", "1e3", "1_000", "-", "1 2", "abc"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse(bad)

import unittest

from ledger.fees import fee
from ledger.interest import monthly


class Hidden(unittest.TestCase):
    def test_fee(self):
        for cents, want in ((10, 0), (20, 0), (60, 2), (100, 2), (1000, 25), (12345, 309), (0, 0), (-100, 0)):
            self.assertEqual(fee(cents), want, cents)

    def test_monthly(self):
        for balance, rate, want in ((1200, 10, 10), (-1200, 10, 0), (100, 6, 0), (300, 6, 2), (0, 5, 0)):
            self.assertEqual(monthly(balance, rate), want, (balance, rate))

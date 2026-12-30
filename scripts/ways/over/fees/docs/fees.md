# Fees and interest

How the bank charges, for whoever writes `ledger/fees.py` and `ledger/interest.py`.

- A transfer costs 2.5% of its amount, rounded up to the cent, and never less than 25 cents (`FEE_MIN = 25`).
- Interest is paid monthly at the account's yearly rate divided by 12. An overdraft is charged at the same rate: the interest of a negative balance is negative.

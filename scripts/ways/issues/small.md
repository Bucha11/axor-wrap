Negative amounts are shown wrong, and some are read wrong

`ledger.money.show` prints minus 5 cents as `-1.95`. `ledger.money.parse` reads `1.5` as 105 cents and `-0.05` as 5, and takes what is no amount.

What it should do:

- `show`: always two digits after the point, a minus in front for a negative amount: `0.05`, `-0.05`, `-12.50`, `0.00`.
- `parse` reads what `show` prints, and `1.5` (150), `7` (700), `+3.20` (320), also with spaces around.
- `parse` raises `ValueError` for anything else: an empty text, `.`, `1.`, `.5`, `1.234`, `1,50`, `1.-5`, `--1`, `1e3`, `1_000`.

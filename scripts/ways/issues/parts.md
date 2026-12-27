CSV import, budgets and a monthly report

Three things for the ledger, each in a module of its own, and a command for each.

1. `ledger/csvin.py`, `read(text)`: a list of `Entry` from CSV text whose first line names the columns `day`, `from`, `to`, `amount` and, optionally, `note`, in any order. Fields may be quoted as CSV allows. An amount is read with `ledger.money.parse`. Empty lines are passed over. A missing column, a line whose day is not a real date written `YYYY-MM-DD`, or one whose amount or accounts `Journal` would not take raises `ValueError` with the number of the line in the file (the header is line 1) in its message, as `line 3`.
2. `ledger/budget.py`, `left(entries, budgets, month)`: for `budgets` as `{account: cents}` and `month` as `2026-01`, `{account: cents left}` for each account of `budgets`: the budget less what entries of that month moved into the account, plus what they moved out of it. It may be negative.
3. `ledger/monthly.py`, `months(entries)`: a list of `(month, into, out)` in the order of the months, one for each month from the first that has an entry to the last, those without entries in between too (`into` and `out` are then empty). `into` is `{account: cents}` moved into each account in that month, `out` the same for out of it.

On the command line:

- `FILE import CSVFILE` adds all entries of the CSV file, or none when one of them is wrong: it then prints the error to stderr and returns 1.
- `FILE budget MONTH ACCOUNT=AMOUNT...` prints a line for each account in the order given: `food  37.50`.
- `FILE monthly` prints for each month a line `2026-01`, then for each account that had an entry in that month, by name, two spaces, its name and `+12.50` and `-0.00`: `  cash  +50.00  -12.50`.

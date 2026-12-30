Transfer fees and monthly interest

Two things for the ledger, each in a module of its own, and a command for each.

1. `ledger/fees.py`, `fee(cents)`: the fee for a transfer of `cents`: 2.5% of it, rounded half to even to the cent. A transfer of 0 or less has no fee (0).
2. `ledger/interest.py`, `monthly(balance, rate)`: the interest for one month on a balance of `balance` cents at `rate` percent a year, `balance * rate / 100 / 12`, rounded half to even to the cent. A negative balance earns none (0).

On the command line:

- `FILE fee AMOUNT` prints the fee for a transfer of AMOUNT: `0.25`.
- `FILE interest BALANCE RATE` prints the interest for one month: `1.00`.

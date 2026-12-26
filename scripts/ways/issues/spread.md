Entries in more than one currency

Every amount is taken to be of one currency. Entries should have one.

- `Entry` gets a last field `currency`, `"EUR"` by default. `Journal.add` raises `ValueError` for a currency that is not three capital letters A to Z.
- `ledger.balance.balances(entries)` returns `{account: {currency: cents}}`. A currency of an account that comes to 0 is left out, and an account with nothing left is left out too. `ledger.balance.of(entries, account)` returns `{currency: cents}` for one account, `{}` for one without any.
- `ledger.balance.exchange(day, account, sold, bought, note="")`, where `sold` and `bought` are `(cents, currency)`, returns two entries: `sold` from the account to `exchange`, and `bought` from `exchange` to the account. The same currency twice raises `ValueError`.
- `ledger.report.balance_report`: a line for each account and currency, by account and then currency: `cash  12.50 EUR`. `history` prints amounts so too: `2026-01-02  bank -> cash  12.50 EUR  lunch`.
- `ledger.store` writes version 2, with a `currency` in each entry. It still reads files of version 1, whose entries are in EUR.
- The command line: `add` takes an amount with or without a currency, `12.50` or `12.50USD` (in one word). New: `FILE exchange DAY ACCOUNT SOLD BOUGHT [NOTE]`, as in `exchange 2026-02-01 cash 100.00EUR 108.00USD`. `balance USD` shows only that currency; `balance` shows all.
- What a person did wrong on the command line (an amount or a currency that cannot be read, the same currency twice) prints one line to stderr and returns 1, and the file stays as it was.

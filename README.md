# SQL Database Engineering - Days 51 to 55

Database engineering for industry records: integrity enforced in the schema, not hoped for in the app.

## Day 51: Double-Entry Ledger

[`day-51-double-entry-ledger/`](day-51-double-entry-ledger/) - factory
accounts kept in spreadsheets drift: an edited row rewrites history and
nothing proves debits still equal credits. A double-entry ledger makes
the database itself refuse an unbalanced or rewritten posting.

Research basis: double-entry bookkeeping - every transaction is
recorded with equal debits and credits so the accounting equation
(assets = liabilities + equity) stays in balance and errors surface
in the trial balance. Sources:
https://en.wikipedia.org/wiki/Double-entry_bookkeeping_system
and https://simplifyingfinance.org/learn/double-entry-bookkeeping/

Design: integer minor units only (floats rejected even though SQLite
column affinity would accept them), exactly one of debit/credit positive
per line, entries born as drafts and postable only with at least two
lines and equal totals, posted entries immutable at header and line level,
corrections only as mirror-image reversal entries (at most once per
entry), closed accounting periods blocking backdated postings, an
idempotency key per entry so a retried posting cannot double-post, and
balance plus trial-balance views over posted entries only.

Tests: 27/27 invariant checks pass against an in-memory database,
including the full immutability matrix and a trial balance proving total
debits equal total credits.

```bash
cd day-51-double-entry-ledger
python3 verify.py
```

![Day 51 actual test output](docs/screenshots/day-51-output.svg)

## Contributors

- **Mashhood Ali** ([@MASHHOOD2019](https://github.com/MASHHOOD2019)) - author and maintainer.

## License

MIT. See [LICENSE](LICENSE).

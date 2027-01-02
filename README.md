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

## Day 53: FIFO Inventory Valuation (SQL)

[`day-53-fifo-inventory-valuation/`](day-53-fifo-inventory-valuation/) -
identical steel sheets bought in January and March sit in one pile, but
they did not cost the same. FIFO charges the oldest cost layers to cost
of goods sold first and leaves the newest costs in closing inventory;
done with a running average or float money, the stock value quietly
stops reconciling with the ledger.

Research basis: FIFO is a cost-flow assumption implemented as genuine
cost layers - each receipt keeps its quantity and unit cost, consumption
draws layers oldest-first, and stock value is always the sum of
remaining quantity times unit cost across open layers. Under IAS 2,
FIFO and weighted average are the permitted formulas for
interchangeable goods, which makes FIFO the default in IFRS reporting.
Sources: https://nordlet.com/en/docs/glossary/fifo-inventory-valuation
and https://www.4calculators.com/calculators/fifo-inventory-valuation-calculator/

Design: perpetual FIFO in self-contained SQLite with money as integer
minor units only (float costs rejected by CHECK). The database itself
enforces the invariants: layers are received whole, layer identity and
unit cost are immutable, allocation triggers verify item match, original
cost and sufficient layer stock before decrementing, returns restore
the original layers at original cost capped at the original allocation,
and issues are immutable - correction happens by return, never by
editing history. Views give inventory value per item, COGS per issue,
net COGS after returns, and layer ageing. Allocation runs in an
explicit transaction that rolls back whole on insufficient stock: no
partial allocation, no orphan header.

Tests: 42/42 asserted checks pass in verify.py, with exact COGS and
closing-value numbers, oversell and over-return refusals, and
receipts = COGS + closing reconciliation per item.

```bash
cd day-53-fifo-inventory-valuation
python3 verify.py
```

![Day 53 actual test output](docs/screenshots/day-53-output.svg)

## Day 55: Double-Entry Ledger (SQL)

[`day-55-double-entry-ledger/`](day-55-double-entry-ledger/) - SQLite double-entry ledger where the database itself refuses unbalanced journal entries, negative or floating point postings, edits to posted entries, and entries in a closed period.

Research basis: Double-entry bookkeeping treats every transaction as a movement between at least two accounts, so total debits must equal total credits for each entry and therefore for the whole ledger, which is what makes the trial balance a real integrity check rather than a report (https://harikharel.dev/study/practical/ledger/). Putting that rule in database triggers instead of application code means every future writer, script, or manual SQL session is held to it, and integer minor units keep money exact with no floating point rounding (https://arsalan.sh/blog/a-ledger-that-never-edits/).

Design: Accounts carry a type and a normal side that must agree, journal entries start as drafts and collect debit and credit lines in integer minor units, and a posting trigger allows the move to posted only when at least two lines balance exactly inside an open period. Posted entries and their lines are immutable, so corrections need a new reversing entry, periods cannot close with drafts pending and cannot reopen, and balances are derived from posted lines through the account_balances view with a trial_balance view whose debit and credit totals must match.

Tests: 25/25 checks passed, covering balanced and compound posting, exact cash and revenue balances, a trial balance totalling 200000 on both sides, rejected unbalanced and single-line entries, rejected zero, negative, and floating point amounts, invalid side and unknown account rejection, posted entry immutability, and the full period close lock including rejected entries in a closed period.

```bash
cd day-55-double-entry-ledger
python3 verify.py
```

![Day 55 actual test output](docs/screenshots/day-55-output.svg)

## Contributors

- **Mashhood Ali** ([@MASHHOOD2019](https://github.com/MASHHOOD2019)) - author and maintainer.

## License

MIT. See [LICENSE](LICENSE).

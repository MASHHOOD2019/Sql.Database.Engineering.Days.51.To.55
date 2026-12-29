#!/usr/bin/env python3
"""Prove the double-entry ledger invariants in schema.sql.

Builds an in-memory SQLite database, then exercises the rules a factory
accounts ledger depends on: balanced posting, rejection of unbalanced /
float / negative / two-sided lines, idempotent retries, immutability of
posted entries, correction by reversal only, closed-period protection,
and correctness of the balance views against hand-computed figures.

All money is integer minor units (e.g. 150_000 = 1,500.00). No floats.
Prints one PASS line per invariant; exits non-zero on the first failure.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")

CHECKS = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAIL: {label} {detail}".rstrip())
    CHECKS += 1
    print(f"PASS {CHECKS:02d}: {label}" + (f" ({detail})" if detail else ""))


def expect_rejected(conn: sqlite3.Connection, label: str, sql: str,
                    params: tuple = ()) -> None:
    """Run sql inside a savepoint; it must raise IntegrityError."""
    conn.execute("SAVEPOINT probe")
    try:
        conn.execute(sql, params)
    except sqlite3.IntegrityError as exc:
        conn.execute("ROLLBACK TO probe")
        conn.execute("RELEASE probe")
        check(label, True, f"rejected: {exc}")
        return
    conn.execute("ROLLBACK TO probe")
    conn.execute("RELEASE probe")
    check(label, False, "statement was accepted but must be rejected")


def require_minor(value: object, field: str) -> int:
    """Caller-side guard mirroring the DB checks (bool is not money)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be integer minor units, got {value!r}")
    if value < 0:
        raise ValueError(f"{field} must be >= 0, got {value}")
    return value


def create_draft(conn, key, entry_date, memo, lines, reversal_of=None):
    """lines: iterable of (account_id, debit_minor, credit_minor)."""
    cur = conn.execute(
        "INSERT INTO journal_entries"
        " (idempotency_key, entry_date, memo, currency_code, reversal_of_entry_id)"
        " VALUES (?, ?, ?, 'PKR', ?)",
        (key, entry_date, memo, reversal_of),
    )
    entry_id = cur.lastrowid
    for account_id, debit, credit in lines:
        require_minor(debit, "debit_minor")
        require_minor(credit, "credit_minor")
        conn.execute(
            "INSERT INTO journal_lines (entry_id, account_id, debit_minor, credit_minor)"
            " VALUES (?, ?, ?, ?)",
            (entry_id, account_id, debit, credit),
        )
    return entry_id


def post(conn, entry_id):
    conn.execute(
        "UPDATE journal_entries SET status = 'posted',"
        " posted_at = '2026-12-29T09:42:00+05:00' WHERE id = ?",
        (entry_id,),
    )


def balance(conn, code):
    row = conn.execute(
        "SELECT total_debit_minor, total_credit_minor, balance_minor,"
        " normal_balance_minor FROM account_balances WHERE code = ?",
        (code,),
    ).fetchone()
    assert row is not None, f"account {code} missing from account_balances"
    return row


def main() -> int:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))

    # Chart of accounts for a small manufacturing business.
    accounts = {}
    for code, name, acc_type, side in [
        ("1010", "Cash at bank", "asset", "debit"),
        ("1200", "Raw material inventory", "asset", "debit"),
        ("2010", "Accounts payable - suppliers", "liability", "credit"),
        ("3010", "Owner equity", "equity", "credit"),
        ("4010", "Sales revenue", "revenue", "credit"),
        ("5010", "Raw material consumed", "expense", "debit"),
    ]:
        cur = conn.execute(
            "INSERT INTO accounts (code, name, account_type, normal_side, currency_code)"
            " VALUES (?, ?, ?, ?, 'PKR')",
            (code, name, acc_type, side),
        )
        accounts[code] = cur.lastrowid
    conn.executemany(
        "INSERT INTO accounting_periods (period_key, starts_on, ends_on)"
        " VALUES (?, ?, ?)",
        [("2026-11", "2026-11-01", "2026-11-30"),
         ("2026-12", "2026-12-01", "2026-12-31"),
         ("2027-01", "2027-01-01", "2027-01-31")],
    )
    conn.commit()

    cash, inventory = accounts["1010"], accounts["1200"]
    payable, equity = accounts["2010"], accounts["3010"]
    revenue, consumed = accounts["4010"], accounts["5010"]

    # 1. Balanced posting works: owner funds the business, 500,000.00.
    opening = create_draft(conn, "open-2026-11-01", "2026-11-01",
                           "Owner capital introduced",
                           [(cash, 50_000_000, 0), (equity, 0, 50_000_000)])
    post(conn, opening)
    conn.commit()
    check("balanced entry posts and moves balances",
          balance(conn, "1010") == (50_000_000, 0, 50_000_000, 50_000_000)
          and balance(conn, "3010") == (0, 50_000_000, -50_000_000, 50_000_000))

    # 2. Multi-line balanced entry: buy raw material on credit plus cash.
    purchase = create_draft(conn, "po-8841-receipt", "2026-12-03",
                            "Raw material received against PO-8841",
                            [(inventory, 1_200_000, 0),
                             (payable, 0, 900_000),
                             (cash, 0, 300_000)])
    post(conn, purchase)
    conn.commit()
    row = conn.execute(
        "SELECT line_count, total_debit_minor, total_credit_minor, is_balanced"
        " FROM entry_balance_check WHERE entry_id = ?", (purchase,)).fetchone()
    check("multi-line entry balances in entry_balance_check",
          row == (3, 1_200_000, 1_200_000, 1), f"row={row}")

    # 3. Unbalanced entry cannot post; it stays a draft and moves nothing.
    bad = create_draft(conn, "bad-unbalanced", "2026-12-04", "Typo entry",
                       [(consumed, 100_000, 0), (inventory, 0, 99_999)])
    conn.commit()
    expect_rejected(conn, "unbalanced entry is refused at posting",
                    "UPDATE journal_entries SET status='posted',"
                    " posted_at='2026-12-29T09:42:00+05:00' WHERE id=?", (bad,))
    status = conn.execute("SELECT status FROM journal_entries WHERE id=?",
                          (bad,)).fetchone()[0]
    check("refused entry remains draft and excluded from balances",
          status == "draft" and balance(conn, "5010")[2] == 0)
    conn.execute("DELETE FROM journal_entries WHERE id=?", (bad,))  # drafts deletable
    conn.commit()

    # 4. Single-line and direct-to-posted inserts are refused.
    single = create_draft(conn, "bad-single", "2026-12-04", "One-sided",
                          [(cash, 1_000, 0)])
    conn.commit()
    expect_rejected(conn, "single-line entry cannot post",
                    "UPDATE journal_entries SET status='posted',"
                    " posted_at='2026-12-29T09:42:00+05:00' WHERE id=?", (single,))
    conn.execute("DELETE FROM journal_entries WHERE id=?", (single,))
    expect_rejected(
        conn, "inserting directly as posted is refused",
        "INSERT INTO journal_entries (idempotency_key, entry_date, memo,"
        " currency_code, status, posted_at)"
        " VALUES ('bad-direct', '2026-12-04', 'Skip draft', 'PKR', 'posted',"
        " '2026-12-29T09:42:00+05:00')")
    conn.commit()

    # 5. Idempotency: replaying the same key cannot double-post.
    before = balance(conn, "1200")
    expect_rejected(
        conn, "duplicate idempotency_key is rejected (no double post)",
        "INSERT INTO journal_entries (idempotency_key, entry_date, memo, currency_code)"
        " VALUES ('po-8841-receipt', '2026-12-03', 'Retry of PO-8841', 'PKR')")
    count = conn.execute(
        "SELECT COUNT(*) FROM journal_entries WHERE idempotency_key='po-8841-receipt'"
    ).fetchone()[0]
    check("retry left exactly one entry and unchanged balances",
          count == 1 and balance(conn, "1200") == before)

    # 6. Money discipline at the line level.
    probe = create_draft(conn, "probe-lines", "2026-12-05", "Line probes",
                         [(cash, 500, 0), (equity, 0, 500)])
    conn.commit()
    line_sql = ("INSERT INTO journal_lines (entry_id, account_id, debit_minor,"
                " credit_minor) VALUES (?, ?, ?, ?)")
    expect_rejected(conn, "float amount (10.5) is rejected, money is integer minor units",
                    line_sql, (probe, cash, 10.5, 0))
    expect_rejected(conn, "negative amount is rejected",
                    line_sql, (probe, cash, -100, 0))
    expect_rejected(conn, "two-sided line (debit and credit) is rejected",
                    line_sql, (probe, cash, 100, 100))
    expect_rejected(conn, "zero line is rejected",
                    line_sql, (probe, cash, 0, 0))
    try:
        require_minor(10.5, "debit_minor")  # type: ignore[arg-type]
        check("caller guard rejects float before it reaches the DB", False)
    except TypeError:
        check("caller guard rejects float before it reaches the DB", True)
    conn.execute("DELETE FROM journal_entries WHERE id=?", (probe,))
    conn.commit()

    # 7. Posted entries are immutable: header, lines, insert, delete.
    expect_rejected(conn, "posted entry header cannot be updated",
                    "UPDATE journal_entries SET memo='edited' WHERE id=?", (purchase,))
    expect_rejected(conn, "posted entry cannot be un-posted",
                    "UPDATE journal_entries SET status='draft', posted_at=NULL"
                    " WHERE id=?", (purchase,))
    expect_rejected(conn, "posted entry cannot be deleted",
                    "DELETE FROM journal_entries WHERE id=?", (purchase,))
    line_id = conn.execute("SELECT id FROM journal_lines WHERE entry_id=?"
                           " ORDER BY id LIMIT 1", (purchase,)).fetchone()[0]
    expect_rejected(conn, "posted line cannot be updated",
                    "UPDATE journal_lines SET debit_minor=1 WHERE id=?", (line_id,))
    expect_rejected(conn, "posted line cannot be deleted",
                    "DELETE FROM journal_lines WHERE id=?", (line_id,))
    expect_rejected(conn, "lines cannot be added to a posted entry",
                    line_sql, (purchase, cash, 100, 0))

    # 8. Sale, then correction by reversal restores balances exactly.
    sale = create_draft(conn, "inv-5520-sale", "2026-12-10",
                        "Cash sale INV-5520",
                        [(cash, 750_000, 0), (revenue, 0, 750_000)])
    post(conn, sale)
    conn.commit()
    cash_after_sale = balance(conn, "1010")[2]
    reversal = create_draft(conn, "inv-5520-reversal", "2026-12-11",
                            "Reversal of INV-5520 (wrong customer)",
                            [(revenue, 750_000, 0), (cash, 0, 750_000)],
                            reversal_of=sale)
    post(conn, reversal)
    conn.commit()
    check("reversal restores cash and revenue balances",
          balance(conn, "1010")[2] == cash_after_sale - 750_000
          and balance(conn, "4010") == (750_000, 750_000, 0, 0),
          f"cash={balance(conn, '1010')[2]}")
    expect_rejected(
        conn, "an entry cannot be reversed twice",
        "INSERT INTO journal_entries (idempotency_key, entry_date, memo,"
        " currency_code, reversal_of_entry_id)"
        " VALUES ('inv-5520-reversal-2', '2026-12-12', 'Second reversal', 'PKR', ?)",
        (sale,))

    # 9. A reversal that does not mirror the original cannot post.
    wrong = create_draft(conn, "po-8841-wrong-reversal", "2026-12-12",
                         "Non-mirroring reversal attempt",
                         [(payable, 900_000, 0), (inventory, 0, 900_000)],
                         reversal_of=purchase)
    conn.commit()
    expect_rejected(conn, "non-mirroring reversal is refused at posting",
                    "UPDATE journal_entries SET status='posted',"
                    " posted_at='2026-12-29T09:42:00+05:00' WHERE id=?", (wrong,))
    conn.execute("DELETE FROM journal_entries WHERE id=?", (wrong,))
    conn.commit()

    # 10. Closed period blocks backdating, both at insert and at posting.
    stale_draft = create_draft(conn, "nov-late-draft", "2026-11-20",
                               "Draft left over from November",
                               [(consumed, 40_000, 0), (inventory, 0, 40_000)])
    conn.commit()
    conn.execute("UPDATE accounting_periods SET is_closed=1 WHERE period_key='2026-11'")
    conn.commit()
    expect_rejected(
        conn, "backdated entry into a closed period is rejected at insert",
        "INSERT INTO journal_entries (idempotency_key, entry_date, memo, currency_code)"
        " VALUES ('nov-backdated', '2026-11-15', 'Backdated', 'PKR')")
    expect_rejected(conn, "draft dated in a now-closed period cannot post",
                    "UPDATE journal_entries SET status='posted',"
                    " posted_at='2026-12-29T09:42:00+05:00' WHERE id=?",
                    (stale_draft,))
    jan = create_draft(conn, "jan-2027-opening-check", "2027-01-05",
                       "January entry still allowed (open period)",
                       [(consumed, 40_000, 0), (inventory, 0, 40_000)])
    post(conn, jan)
    conn.commit()
    check("open-period entry still posts after November close",
          balance(conn, "5010")[2] == 40_000)

    # 11. Balance view and trial balance match hand-computed figures.
    # Cash: +50,000,000 -300,000 +750,000 -750,000 = 49,700,000
    # Inventory: +1,200,000 -40,000 = 1,160,000 ; Payable credit 900,000
    # Equity credit 50,000,000 ; Revenue net 0 ; Consumed debit 40,000
    expected = {
        "1010": 49_700_000, "1200": 1_160_000, "2010": 900_000,
        "3010": 50_000_000, "4010": 0, "5010": 40_000,
    }
    actual = {code: balance(conn, code)[3] for code in expected}
    check("account_balances normal balances match hand-computed figures",
          actual == expected, f"actual={actual}")
    trial = conn.execute(
        "SELECT total_debit_minor, total_credit_minor, difference_minor"
        " FROM trial_balance WHERE currency_code='PKR'").fetchone()
    check("trial balance proves total debits equal total credits",
          trial is not None and trial[0] == trial[1] and trial[2] == 0,
          f"debits={trial[0]} credits={trial[1]}")

    print(f"\nALL {CHECKS} LEDGER CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)

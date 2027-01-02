"""Verify the Day 55 double-entry ledger schema against in-memory SQLite."""

import sqlite3
from pathlib import Path

CHECKS = []


def check(name, condition):
    CHECKS.append((name, bool(condition)))
    print(f"{'PASS' if condition else 'FAIL'}: {name}")


def expect_rejected(conn, name, sql, params=()):
    try:
        conn.execute(sql, params)
    except sqlite3.IntegrityError:
        conn.rollback()
        check(name, True)
    else:
        conn.rollback()
        check(name, False)


def add_entry(conn, period_id, date, memo, lines):
    cur = conn.execute(
        "INSERT INTO journal_entries (period_id, entry_date, memo) VALUES (?, ?, ?)",
        (period_id, date, memo),
    )
    entry_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO journal_lines (entry_id, account_id, side, amount_minor) "
        "VALUES (?, ?, ?, ?)",
        [(entry_id, account, side, amount) for account, side, amount in lines],
    )
    conn.commit()
    return entry_id


def post(conn, entry_id):
    conn.execute(
        "UPDATE journal_entries SET status = 'posted' WHERE id = ?", (entry_id,)
    )
    conn.commit()


def main():
    schema = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(schema)

    conn.execute(
        "INSERT INTO periods (id, name, starts_on, ends_on) "
        "VALUES (1, '2027-01', '2027-01-01', '2027-01-31')"
    )
    accounts = [
        (1, "1000", "Cash", "asset", "debit"),
        (2, "4000", "Sales Revenue", "revenue", "credit"),
        (3, "5000", "Rent Expense", "expense", "debit"),
        (4, "5100", "Card Fees", "expense", "debit"),
        (5, "3000", "Owner Equity", "equity", "credit"),
    ]
    conn.executemany(
        "INSERT INTO accounts (id, code, name, type, normal_side) "
        "VALUES (?, ?, ?, ?, ?)",
        accounts,
    )
    conn.commit()
    cash, revenue, rent, fees = 1, 2, 3, 4

    # Balanced two-line entry posts.
    sale = add_entry(conn, 1, "2027-01-05", "Cash sale",
                     [(cash, "debit", 100000), (revenue, "credit", 100000)])
    post(conn, sale)
    check("balanced entry posts",
          conn.execute("SELECT status FROM journal_entries WHERE id = ?",
                       (sale,)).fetchone()[0] == "posted")

    # Balanced compound entry (one credit, two debits) posts.
    card_sale = add_entry(conn, 1, "2027-01-06", "Card sale net of fees",
                          [(cash, "debit", 97000), (fees, "debit", 3000),
                           (revenue, "credit", 100000)])
    post(conn, card_sale)
    rent_entry = add_entry(conn, 1, "2027-01-07", "Rent paid",
                           [(rent, "debit", 25000), (cash, "credit", 25000)])
    post(conn, rent_entry)
    check("compound entry posts",
          conn.execute("SELECT status FROM journal_entries WHERE id = ?",
                       (card_sale,)).fetchone()[0] == "posted")

    balances = {
        code: (balance, normal)
        for code, balance, normal in conn.execute(
            "SELECT code, balance_minor, normal_balance_minor FROM account_balances"
        )
    }
    check("cash balance is 172000 minor units", balances["1000"] == (172000, 172000))
    check("revenue normal balance reads positive 200000",
          balances["4000"] == (-200000, 200000))
    check("untouched account balance is zero", balances["3000"] == (0, 0))

    total_debits, total_credits = conn.execute(
        "SELECT SUM(debit_minor), SUM(credit_minor) FROM trial_balance"
    ).fetchone()
    check("trial balance debits equal credits at 200000",
          total_debits == total_credits == 200000)

    # Unbalanced entry is rejected at posting and stays a draft.
    bad = add_entry(conn, 1, "2027-01-08", "Unbalanced",
                    [(cash, "debit", 50000), (revenue, "credit", 49999)])
    expect_rejected(conn, "unbalanced entry rejected at posting",
                    "UPDATE journal_entries SET status = 'posted' WHERE id = ?",
                    (bad,))
    check("rejected entry remains draft",
          conn.execute("SELECT status FROM journal_entries WHERE id = ?",
                       (bad,)).fetchone()[0] == "draft")
    check("draft lines excluded from balances",
          conn.execute("SELECT balance_minor FROM account_balances WHERE code = '1000'")
          .fetchone()[0] == 172000)

    single = add_entry(conn, 1, "2027-01-08", "One line only",
                       [(cash, "debit", 1000)])
    expect_rejected(conn, "single-line entry rejected at posting",
                    "UPDATE journal_entries SET status = 'posted' WHERE id = ?",
                    (single,))

    # Posting rules on line amounts and sides.
    expect_rejected(conn, "zero amount rejected",
                    "INSERT INTO journal_lines (entry_id, account_id, side, amount_minor) "
                    "VALUES (?, ?, 'debit', 0)", (bad, cash))
    expect_rejected(conn, "negative amount rejected",
                    "INSERT INTO journal_lines (entry_id, account_id, side, amount_minor) "
                    "VALUES (?, ?, 'debit', -500)", (bad, cash))
    expect_rejected(conn, "floating point amount rejected",
                    "INSERT INTO journal_lines (entry_id, account_id, side, amount_minor) "
                    "VALUES (?, ?, 'debit', 10.5)", (bad, cash))
    expect_rejected(conn, "invalid side rejected",
                    "INSERT INTO journal_lines (entry_id, account_id, side, amount_minor) "
                    "VALUES (?, ?, 'left', 500)", (bad, cash))
    expect_rejected(conn, "unknown account rejected by foreign key",
                    "INSERT INTO journal_lines (entry_id, account_id, side, amount_minor) "
                    "VALUES (?, 999, 'debit', 500)", (bad,))
    expect_rejected(conn, "entry cannot be inserted already posted",
                    "INSERT INTO journal_entries (period_id, entry_date, memo, status) "
                    "VALUES (1, '2027-01-09', 'Sneaky', 'posted')")
    expect_rejected(conn, "entry date outside period rejected",
                    "INSERT INTO journal_entries (period_id, entry_date, memo) "
                    "VALUES (1, '2027-02-01', 'Wrong month')")
    expect_rejected(conn, "account with wrong normal side rejected",
                    "INSERT INTO accounts (code, name, type, normal_side) "
                    "VALUES ('9000', 'Bad Asset', 'asset', 'credit')")

    # Posted entries are immutable.
    expect_rejected(conn, "line cannot be added to posted entry",
                    "INSERT INTO journal_lines (entry_id, account_id, side, amount_minor) "
                    "VALUES (?, ?, 'debit', 100)", (sale, cash))
    expect_rejected(conn, "posted entry cannot be edited",
                    "UPDATE journal_entries SET memo = 'changed' WHERE id = ?", (sale,))
    expect_rejected(conn, "posted entry cannot be deleted",
                    "DELETE FROM journal_entries WHERE id = ?", (sale,))

    # Period close lock.
    expect_rejected(conn, "period with draft entries cannot close",
                    "UPDATE periods SET is_closed = 1 WHERE id = 1")
    conn.execute("DELETE FROM journal_entries WHERE status = 'draft'")
    conn.commit()
    conn.execute("UPDATE periods SET is_closed = 1 WHERE id = 1")
    conn.commit()
    check("period closes once drafts are cleared",
          conn.execute("SELECT is_closed FROM periods WHERE id = 1").fetchone()[0] == 1)
    expect_rejected(conn, "new entry in closed period rejected",
                    "INSERT INTO journal_entries (period_id, entry_date, memo) "
                    "VALUES (1, '2027-01-10', 'Too late')")
    expect_rejected(conn, "closed period cannot be reopened",
                    "UPDATE periods SET is_closed = 0 WHERE id = 1")

    passed = sum(1 for _, ok in CHECKS if ok)
    print(f"\n{passed}/{len(CHECKS)} checks passed")
    if passed != len(CHECKS):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

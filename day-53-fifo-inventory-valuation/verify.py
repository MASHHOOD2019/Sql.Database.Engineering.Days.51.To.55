#!/usr/bin/env python3
"""Prove the FIFO inventory valuation invariants in schema.sql.

Builds an in-memory SQLite database, then runs a factory-store scenario:
receipts in cost layers at different prices, an issue spanning layers,
a sales return restored to the original layers at original cost, an
oversell attempt that must roll back with no partial allocation, a
second item that must stay isolated, and the database guards (float
money, negative layers, re-pricing, immutability) that keep the books
honest whoever the caller is.

All money is integer minor units (e.g. 10_000 = 100.00). No floats.
Prints one PASS line per check; exits non-zero on the first failure.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")

CHECKS = 0


class InsufficientStockError(Exception):
    """Raised when an issue exceeds total stock; transaction rolled back."""


class ReturnExceedsIssueError(Exception):
    """Raised when a return exceeds the unreturned quantity of an issue."""


def check(label: str, condition: bool, detail: str = "") -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAIL: {label} {detail}".rstrip())
    CHECKS += 1
    print(f"PASS {CHECKS:02d}: {label}" + (f" ({detail})" if detail else ""))


def expect_rejected_fn(conn: sqlite3.Connection, label: str, fn) -> None:
    """Run fn inside a savepoint; it must raise IntegrityError.

    The savepoint is rolled back either way, so probes never pollute the
    scenario data.
    """
    conn.execute("SAVEPOINT probe")
    try:
        fn()
    except sqlite3.IntegrityError as exc:
        conn.execute("ROLLBACK TO probe")
        conn.execute("RELEASE probe")
        check(label, True, f"rejected: {exc}")
        return
    conn.execute("ROLLBACK TO probe")
    conn.execute("RELEASE probe")
    check(label, False, "statement was accepted but must be rejected")


def expect_rejected(conn: sqlite3.Connection, label: str, sql: str,
                    params: tuple = ()) -> None:
    expect_rejected_fn(conn, label, lambda: conn.execute(sql, params))


def require_positive_int(value: object, field: str) -> int:
    """Caller-side guard mirroring the DB checks (bool is not a quantity)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer, got {value!r}")
    if value <= 0:
        raise ValueError(f"{field} must be > 0, got {value}")
    return value


def receive(conn, item_id, qty, unit_cost_minor, received_at, seq, source_ref):
    cur = conn.execute(
        "INSERT INTO cost_layers"
        " (item_id, qty_received, qty_remaining, unit_cost_minor,"
        "  received_at, seq, source_ref)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (item_id, qty, qty, unit_cost_minor, received_at, seq, source_ref),
    )
    return cur.lastrowid


def issue_stock(conn, item_id, qty, issued_at, reference):
    """Issue qty oldest-first in one transaction; return (issue_id, cogs).

    If total stock is insufficient the whole transaction rolls back: no
    issue header, no allocations, no layer touched. There is no partial
    allocation state to clean up.
    """
    require_positive_int(qty, "qty")
    conn.execute("BEGIN IMMEDIATE")
    try:
        available = conn.execute(
            "SELECT COALESCE(SUM(qty_remaining), 0) FROM cost_layers"
            " WHERE item_id = ?", (item_id,)).fetchone()[0]
        if available < qty:
            raise InsufficientStockError(
                f"requested {qty}, only {available} in stock")
        cur = conn.execute(
            "INSERT INTO issues (item_id, qty_issued, issued_at, reference)"
            " VALUES (?, ?, ?, ?)",
            (item_id, qty, issued_at, reference),
        )
        issue_id = cur.lastrowid
        layers = conn.execute(
            "SELECT id, qty_remaining, unit_cost_minor FROM cost_layers"
            " WHERE item_id = ? AND qty_remaining > 0"
            " ORDER BY received_at, seq", (item_id,)).fetchall()
        remaining, cogs_minor = qty, 0
        for layer_id, layer_qty, unit_cost in layers:
            if remaining == 0:
                break
            take = min(remaining, layer_qty)
            # The allocation trigger decrements the layer and refuses any
            # allocation beyond what the layer holds.
            conn.execute(
                "INSERT INTO issue_allocations"
                " (issue_id, cost_layer_id, qty, unit_cost_minor)"
                " VALUES (?, ?, ?, ?)",
                (issue_id, layer_id, take, unit_cost),
            )
            cogs_minor += take * unit_cost
            remaining -= take
        assert remaining == 0, "allocation fell short inside its transaction"
        conn.execute("COMMIT")
        return issue_id, cogs_minor
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def return_stock(conn, original_issue_id, qty, returned_at, reference):
    """Return qty against an issue, restoring original layers/cost.

    Partial returns restore in reverse consumption order (last layer
    consumed first), mirroring a reversal of the issue. Returns
    (return_id, restored_value_minor). Over-returns roll back whole.
    """
    require_positive_int(qty, "qty")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT qty_issued FROM issues WHERE id = ?",
            (original_issue_id,)).fetchone()
        if row is None:
            raise ReturnExceedsIssueError(f"unknown issue {original_issue_id}")
        already = conn.execute(
            "SELECT COALESCE(SUM(qty_returned), 0) FROM stock_returns"
            " WHERE original_issue_id = ?", (original_issue_id,)).fetchone()[0]
        if qty > row[0] - already:
            raise ReturnExceedsIssueError(
                f"returning {qty}, only {row[0] - already} unreturned")
        cur = conn.execute(
            "INSERT INTO stock_returns"
            " (original_issue_id, qty_returned, returned_at, reference)"
            " VALUES (?, ?, ?, ?)",
            (original_issue_id, qty, returned_at, reference),
        )
        return_id = cur.lastrowid
        # Reverse consumption order: allocation ids were inserted FIFO.
        allocations = conn.execute(
            "SELECT a.id, a.qty, a.unit_cost_minor,"
            "       a.qty - COALESCE(SUM(ra.qty), 0) AS returnable"
            " FROM issue_allocations a"
            " LEFT JOIN return_allocations ra ON ra.issue_allocation_id = a.id"
            " WHERE a.issue_id = ?"
            " GROUP BY a.id ORDER BY a.id DESC", (original_issue_id,)).fetchall()
        remaining, restored_value = qty, 0
        for allocation_id, _alloc_qty, unit_cost, returnable in allocations:
            if remaining == 0:
                break
            take = min(remaining, returnable)
            if take == 0:
                continue
            # The return-allocation trigger increments the original layer.
            conn.execute(
                "INSERT INTO return_allocations"
                " (return_id, issue_allocation_id, qty) VALUES (?, ?, ?)",
                (return_id, allocation_id, take),
            )
            restored_value += take * unit_cost
            remaining -= take
        assert remaining == 0, "return allocation fell short in transaction"
        conn.execute("COMMIT")
        return return_id, restored_value
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def inventory(conn, sku):
    row = conn.execute(
        "SELECT qty_remaining, value_minor, open_layer_count"
        " FROM inventory_value WHERE sku = ?", (sku,)).fetchone()
    assert row is not None, f"sku {sku} missing from inventory_value"
    return row


def layer_remaining(conn, layer_id):
    return conn.execute(
        "SELECT qty_remaining FROM cost_layers WHERE id = ?",
        (layer_id,)).fetchone()[0]


def allocations_of(conn, issue_id):
    return conn.execute(
        "SELECT cost_layer_id, qty, unit_cost_minor FROM issue_allocations"
        " WHERE issue_id = ? ORDER BY id", (issue_id,)).fetchall()


def main() -> int:
    # isolation_level=None: transactions are explicit BEGIN/COMMIT below,
    # so the no-partial-allocation rollback is exactly what production
    # code would do, not a sqlite3-module convenience.
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))

    items = {}
    for sku, name, unit in [
        ("RM-STEEL-01", "Mild steel sheet 2mm", "sheet"),
        ("RM-PAINT-02", "Industrial enamel paint", "tin"),
        ("SP-GASKET-03", "Pump gasket set", "set"),
        ("RM-EMPTY-04", "Never stocked item", "piece"),
    ]:
        cur = conn.execute(
            "INSERT INTO items (sku, name, unit) VALUES (?, ?, ?)",
            (sku, name, unit))
        items[sku] = cur.lastrowid
    steel, paint = items["RM-STEEL-01"], items["RM-PAINT-02"]
    gasket = items["SP-GASKET-03"]

    # --- Receipts: three steel layers at rising prices, paint, old stock.
    # Steel: 10 @ 100.00 + 10 @ 120.00 + 10 @ 150.00 = 3,700.00 total.
    l1 = receive(conn, steel, 10, 10_000, "2026-01-05", 1, "GRN-101")
    l2 = receive(conn, steel, 10, 12_000, "2026-02-05", 2, "GRN-118")
    l3 = receive(conn, steel, 10, 15_000, "2026-03-05", 3, "GRN-131")
    check("opening steel inventory is 30 sheets worth 370000 minor",
          inventory(conn, "RM-STEEL-01") == (30, 370_000, 3),
          f"row={inventory(conn, 'RM-STEEL-01')}")

    # Paint seq restarts per item: seq is a per-item FIFO position.
    p1 = receive(conn, paint, 5, 2_500, "2026-02-01", 1, "GRN-120")
    p2 = receive(conn, paint, 5, 3_000, "2026-03-01", 2, "GRN-133")
    check("opening paint inventory is 10 tins worth 27500 minor",
          inventory(conn, "RM-PAINT-02") == (10, 27_500, 2))
    receive(conn, gasket, 2, 100, "2020-01-01", 1, "GRN-OLD")
    check("item with no receipts reports zero, not missing",
          inventory(conn, "RM-EMPTY-04") == (0, 0, 0))

    # --- Issue 1 spans layers: 15 = 10 @ 100.00 + 5 @ 120.00.
    issue1, cogs1 = issue_stock(conn, steel, 15, "2026-03-10", "ISS-5001")
    check("issue spanning layers costs exactly 160000 minor COGS",
          cogs1 == 160_000, f"cogs={cogs1}")
    check("allocations consume oldest layer first, then next",
          allocations_of(conn, issue1) == [(l1, 10, 10_000), (l2, 5, 12_000)],
          f"allocations={allocations_of(conn, issue1)}")
    check("layers decremented to 0 / 5 / 10 after issue 1",
          [layer_remaining(conn, layer) for layer in (l1, l2, l3)] == [0, 5, 10])
    check("steel closing after issue 1 is 15 sheets worth 210000 minor",
          inventory(conn, "RM-STEEL-01") == (15, 210_000, 2))
    row = conn.execute(
        "SELECT qty_issued, allocated_qty, cogs_minor, is_fully_allocated"
        " FROM issue_cogs WHERE issue_id = ?", (issue1,)).fetchone()
    check("issue_cogs view agrees and shows full allocation",
          row == (15, 15, 160_000, 1), f"row={row}")

    # --- Sales return of 3: reverse consumption restores layer 2 @ 120.00,
    # not layer 1 and not at any current price.
    _return1, restored = return_stock(conn, issue1, 3, "2026-03-12", "RET-9001")
    check("return of 3 restores exactly 36000 minor at original cost",
          restored == 36_000, f"restored={restored}")
    check("return restored the last-consumed layer (L2 5->8, L1 stays 0)",
          layer_remaining(conn, l1) == 0 and layer_remaining(conn, l2) == 8)
    row = conn.execute(
        "SELECT gross_cogs_minor, returned_qty, returned_value_minor,"
        " net_cogs_minor FROM issue_net_cogs WHERE issue_id = ?",
        (issue1,)).fetchone()
    check("net COGS after return is 160000 - 36000 = 124000 minor",
          row == (160_000, 3, 36_000, 124_000), f"row={row}")
    check("steel closing after return is 18 sheets worth 246000 minor",
          inventory(conn, "RM-STEEL-01") == (18, 246_000, 2))

    # --- Issue 2 consumes the restored units first (they sit in L2):
    # 10 = 8 @ 120.00 + 2 @ 150.00 = 126000.
    issue2, cogs2 = issue_stock(conn, steel, 10, "2026-03-15", "ISS-5002")
    check("second issue costs exactly 126000 minor COGS",
          cogs2 == 126_000, f"cogs={cogs2}")
    check("second issue allocations are L2 x8 then L3 x2",
          allocations_of(conn, issue2) == [(l2, 8, 12_000), (l3, 2, 15_000)])
    check("steel closing is 8 sheets in one layer worth 120000 minor",
          inventory(conn, "RM-STEEL-01") == (8, 120_000, 1))

    # --- Oversell: 9 requested, 8 in stock. Whole transaction rolls back.
    counts_before = (
        conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM issue_allocations").fetchone()[0],
    )
    try:
        issue_stock(conn, steel, 9, "2026-03-16", "ISS-OVERSELL")
        check("oversell issue is refused", False, "issue_stock succeeded")
    except InsufficientStockError:
        check("oversell issue is refused", True)
    counts_after = (
        conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM issue_allocations").fetchone()[0],
    )
    check("oversell left no header, no allocation, no layer change",
          counts_after == counts_before
          and inventory(conn, "RM-STEEL-01") == (8, 120_000, 1)
          and layer_remaining(conn, l3) == 8)

    # --- Over-return: issue 1 had 15, 3 already returned, 13 cannot return.
    returns_before = conn.execute(
        "SELECT COUNT(*) FROM stock_returns").fetchone()[0]
    try:
        return_stock(conn, issue1, 13, "2026-03-17", "RET-OVER")
        check("return exceeding unreturned quantity is refused", False)
    except ReturnExceedsIssueError:
        check("return exceeding unreturned quantity is refused", True)
    check("over-return left no return header and no stock change",
          conn.execute("SELECT COUNT(*) FROM stock_returns").fetchone()[0]
          == returns_before
          and inventory(conn, "RM-STEEL-01") == (8, 120_000, 1))

    # --- Second item isolation: paint issue touches paint layers only.
    # 6 = 5 @ 25.00 + 1 @ 30.00 = 15500; closing 4 @ 30.00 = 12000.
    paint_issue, paint_cogs = issue_stock(conn, paint, 6, "2026-03-18", "ISS-5003")
    check("paint issue costs exactly 15500 minor COGS",
          paint_cogs == 15_500
          and allocations_of(conn, paint_issue) == [(p1, 5, 2_500), (p2, 1, 3_000)])
    check("paint closing is 4 tins worth 12000, steel untouched",
          inventory(conn, "RM-PAINT-02") == (4, 12_000, 1)
          and inventory(conn, "RM-STEEL-01") == (8, 120_000, 1))

    # --- Ageing view: only open layers, old stock bucketed >180 days.
    ageing = conn.execute(
        "SELECT sku, qty_remaining, value_minor, age_bucket FROM layer_ageing"
        " ORDER BY sku, received_at").fetchall()
    check("layer_ageing lists open layers only with values",
          ("RM-STEEL-01", 8, 120_000) in [(r[0], r[1], r[2]) for r in ageing]
          and all(r[1] > 0 for r in ageing)
          and len(ageing) == 3, f"ageing={ageing}")
    gasket_age = [r for r in ageing if r[0] == "SP-GASKET-03"]
    check("2020 gasket layer ages into the >180 bucket",
          gasket_age == [("SP-GASKET-03", 2, 200, ">180")],
          f"row={gasket_age}")

    # --- Accounting identity: receipts = net COGS + closing, per item.
    check("steel reconciles: 370000 received = 124000 + 126000 COGS + 120000 closing",
          370_000 == 124_000 + 126_000 + inventory(conn, "RM-STEEL-01")[1])
    check("paint reconciles: 27500 received = 15500 COGS + 12000 closing",
          27_500 == 15_500 + inventory(conn, "RM-PAINT-02")[1])

    # --- Caller-side guard: float quantities never reach the database.
    try:
        issue_stock(conn, steel, 1.5, "2026-03-19", "ISS-FLOAT")  # type: ignore[arg-type]
        check("caller guard rejects float quantity", False)
    except TypeError:
        check("caller guard rejects float quantity", True)

    # --- Database guards, each probed inside a rolled-back savepoint.
    layer_sql = (
        "INSERT INTO cost_layers (item_id, qty_received, qty_remaining,"
        " unit_cost_minor, received_at, seq, source_ref)"
        " VALUES (?, ?, ?, ?, ?, ?, 'PROBE')")
    expect_rejected(conn, "float unit cost (10.5) is rejected, money is integer minor",
                    layer_sql, (steel, 1, 1, 10.5, "2026-04-01", 90))
    expect_rejected(conn, "zero-quantity layer is rejected",
                    layer_sql, (steel, 0, 0, 100, "2026-04-01", 91))
    expect_rejected(conn, "layer born partially consumed is rejected",
                    layer_sql, (steel, 10, 4, 100, "2026-04-01", 92))
    expect_rejected(conn, "duplicate FIFO seq for same item is rejected",
                    layer_sql, (steel, 1, 1, 100, "2026-04-01", 1))
    expect_rejected(conn, "duplicate SKU is rejected",
                    "INSERT INTO items (sku, name, unit)"
                    " VALUES ('RM-STEEL-01', 'Copy', 'sheet')")
    expect_rejected(conn, "qty_remaining cannot go negative (oversell guard)",
                    "UPDATE cost_layers SET qty_remaining = -1 WHERE id = ?", (l3,))
    expect_rejected(conn, "qty_remaining cannot exceed qty_received",
                    "UPDATE cost_layers SET qty_remaining = qty_received + 1"
                    " WHERE id = ?", (l3,))
    expect_rejected(conn, "layer unit cost cannot be re-priced",
                    "UPDATE cost_layers SET unit_cost_minor = 1 WHERE id = ?", (l3,))
    expect_rejected(conn, "consumed layer cannot be deleted",
                    "DELETE FROM cost_layers WHERE id = ?", (l1,))

    def probe_allocation(layer_id, qty, unit_cost):
        cur = conn.execute(
            "INSERT INTO issues (item_id, qty_issued, issued_at, reference)"
            " VALUES (?, ?, '2026-04-02', 'ISS-PROBE')", (steel, qty))
        conn.execute(
            "INSERT INTO issue_allocations"
            " (issue_id, cost_layer_id, qty, unit_cost_minor)"
            " VALUES (?, ?, ?, ?)", (cur.lastrowid, layer_id, qty, unit_cost))

    expect_rejected_fn(
        conn, "allocation beyond layer stock is rejected by trigger",
        lambda: probe_allocation(l3, 99, 15_000))
    expect_rejected_fn(
        conn, "allocation at a re-priced cost is rejected",
        lambda: probe_allocation(l3, 1, 1))
    expect_rejected_fn(
        conn, "allocation from another item's layer is rejected",
        lambda: probe_allocation(p2, 1, 3_000))

    def probe_return_allocation():
        cur = conn.execute(
            "INSERT INTO stock_returns"
            " (original_issue_id, qty_returned, returned_at, reference)"
            " VALUES (?, 11, '2026-04-03', 'RET-PROBE')", (issue1,))
        alloc_l1 = conn.execute(
            "SELECT id FROM issue_allocations WHERE issue_id = ?"
            " AND cost_layer_id = ?", (issue1, l1)).fetchone()[0]
        # L1 allocation consumed 10; returning 11 against it creates stock.
        conn.execute(
            "INSERT INTO return_allocations"
            " (return_id, issue_allocation_id, qty) VALUES (?, ?, 11)",
            (cur.lastrowid, alloc_l1))

    expect_rejected_fn(
        conn, "return allocation beyond original allocation is rejected",
        probe_return_allocation)
    expect_rejected(conn, "issue allocations are immutable",
                    "UPDATE issue_allocations SET qty = 1 WHERE issue_id = ?",
                    (issue1,))
    expect_rejected(conn, "issues cannot be deleted, correction is by return",
                    "DELETE FROM issues WHERE id = ?", (issue1,))

    # Probes rolled back: the books still say exactly what the scenario left.
    check("all guard probes rolled back, closing values unchanged",
          inventory(conn, "RM-STEEL-01") == (8, 120_000, 1)
          and inventory(conn, "RM-PAINT-02") == (4, 12_000, 1))

    print(f"\nALL {CHECKS} FIFO CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)

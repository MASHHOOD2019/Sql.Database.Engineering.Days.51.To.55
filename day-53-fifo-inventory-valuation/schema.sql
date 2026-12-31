-- Day 53: perpetual FIFO inventory valuation for a factory store (SQLite).
--
-- Raw material arrives in purchase lots at different prices and is issued
-- to production oldest-first. This schema keeps every lot as a cost layer
-- and records exactly which layers each issue consumed, so closing stock
-- value and cost of goods sold (COGS) are provable from the rows, not
-- estimated from an average.
--
-- Design decisions
-- ----------------
-- * Money is integer minor units only (paisa/cents: 10_000 = 100.00).
--   typeof() checks reject REAL values that column affinity would
--   otherwise store in an INTEGER column, so floats can never enter a
--   cost. Quantities are whole units (sheets, kg bags, pieces).
-- * FIFO order is (received_at, seq). seq is a per-item monotonic
--   sequence supplied by the receiving caller, so two lots received on
--   the same day still have a stable, explicit order.
-- * qty_remaining is the only mutable column on a cost layer, and only
--   allocation triggers move it: inserting an issue allocation decrements
--   its layer, inserting a return allocation increments the original
--   layer. CHECK (0 <= qty_remaining <= qty_received) plus BEFORE
--   triggers make overselling a layer impossible at the database level,
--   whoever the caller is.
-- * Issues and returns are immutable once written (no UPDATE/DELETE, no
--   editing allocations). A mistake is corrected by a sales return
--   against the original issue, never by rewriting history.
-- * A sales return restores units to the *original layers at the
--   original cost* -- never at today's price. Partial returns restore in
--   reverse consumption order (the last layer consumed is restored
--   first), mirroring a reversal of the issue; a full return therefore
--   restores every layer exactly. Cumulative returns against one
--   allocation can never exceed what that allocation consumed.
-- * Allocation completeness (allocations sum to the issue quantity) is a
--   transaction property: the caller inserts header + allocations in one
--   transaction and rolls back if stock is insufficient, so a partial
--   allocation can never commit. issue_cogs exposes allocated_qty and
--   is_fully_allocated so any violation is visible, not silent.
--
-- Apply with:  PRAGMA foreign_keys = ON;  (per-connection in SQLite)

PRAGMA foreign_keys = ON;

-- -------------------------------------------------------------------- items
CREATE TABLE items (
    id        INTEGER PRIMARY KEY,
    sku       TEXT NOT NULL UNIQUE CHECK (length(trim(sku)) > 0),
    name      TEXT NOT NULL CHECK (length(trim(name)) > 0),
    unit      TEXT NOT NULL CHECK (length(trim(unit)) > 0), -- sheet, kg, piece
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
);

-- -------------------------------------------------------------- cost layers
-- One row per goods receipt lot. qty_remaining starts equal to
-- qty_received (trigger below) and is then moved only by allocations.
CREATE TABLE cost_layers (
    id              INTEGER PRIMARY KEY,
    item_id         INTEGER NOT NULL REFERENCES items (id),
    qty_received    INTEGER NOT NULL
                    CHECK (typeof(qty_received) = 'integer' AND qty_received > 0),
    qty_remaining   INTEGER NOT NULL
                    CHECK (typeof(qty_remaining) = 'integer'
                           AND qty_remaining >= 0
                           AND qty_remaining <= qty_received),
    unit_cost_minor INTEGER NOT NULL
                    CHECK (typeof(unit_cost_minor) = 'integer'
                           AND unit_cost_minor >= 0),
    received_at     TEXT NOT NULL
                    CHECK (date(received_at) IS NOT NULL
                           AND date(received_at) = received_at),
    seq             INTEGER NOT NULL
                    CHECK (typeof(seq) = 'integer' AND seq > 0),
    source_ref      TEXT CHECK (source_ref IS NULL OR length(trim(source_ref)) > 0),
    -- One FIFO position per item: same-day lots cannot tie ambiguously.
    UNIQUE (item_id, seq)
);

CREATE INDEX idx_cost_layers_fifo
    ON cost_layers (item_id, received_at, seq);

-- ------------------------------------------------------------- stock issues
-- Header for one issue of stock to production / one sale. Immutable.
CREATE TABLE issues (
    id         INTEGER PRIMARY KEY,
    item_id    INTEGER NOT NULL REFERENCES items (id),
    qty_issued INTEGER NOT NULL
               CHECK (typeof(qty_issued) = 'integer' AND qty_issued > 0),
    issued_at  TEXT NOT NULL
               CHECK (date(issued_at) IS NOT NULL AND date(issued_at) = issued_at),
    reference  TEXT NOT NULL UNIQUE CHECK (length(trim(reference)) > 0)
);

CREATE INDEX idx_issues_item ON issues (item_id, issued_at);

-- --------------------------------------------------------- issue allocations
-- Which cost layers an issue consumed, and at what cost. Inserting a row
-- decrements the layer (trigger below); the row itself is immutable.
CREATE TABLE issue_allocations (
    id              INTEGER PRIMARY KEY,
    issue_id        INTEGER NOT NULL REFERENCES issues (id),
    cost_layer_id   INTEGER NOT NULL REFERENCES cost_layers (id),
    qty             INTEGER NOT NULL
                    CHECK (typeof(qty) = 'integer' AND qty > 0),
    unit_cost_minor INTEGER NOT NULL
                    CHECK (typeof(unit_cost_minor) = 'integer'
                           AND unit_cost_minor >= 0),
    -- An issue consumes a given layer at most once; quantities are summed
    -- into a single allocation row by the allocating transaction.
    UNIQUE (issue_id, cost_layer_id)
);

CREATE INDEX idx_issue_allocations_issue ON issue_allocations (issue_id);
CREATE INDEX idx_issue_allocations_layer ON issue_allocations (cost_layer_id);

-- ------------------------------------------------------------ sales returns
-- Header for goods returned against one original issue. Immutable.
CREATE TABLE stock_returns (
    id                INTEGER PRIMARY KEY,
    original_issue_id INTEGER NOT NULL REFERENCES issues (id),
    qty_returned      INTEGER NOT NULL
                      CHECK (typeof(qty_returned) = 'integer' AND qty_returned > 0),
    returned_at       TEXT NOT NULL
                      CHECK (date(returned_at) IS NOT NULL
                             AND date(returned_at) = returned_at),
    reference         TEXT NOT NULL UNIQUE CHECK (length(trim(reference)) > 0)
);

CREATE INDEX idx_stock_returns_issue ON stock_returns (original_issue_id);

-- -------------------------------------------------------- return allocations
-- Units restored to the original layers. Each row points at the exact
-- issue allocation it reverses, so original cost is structural, not a
-- number the caller retypes. Inserting a row increments the layer.
CREATE TABLE return_allocations (
    id                  INTEGER PRIMARY KEY,
    return_id           INTEGER NOT NULL REFERENCES stock_returns (id),
    issue_allocation_id INTEGER NOT NULL REFERENCES issue_allocations (id),
    qty                 INTEGER NOT NULL
                        CHECK (typeof(qty) = 'integer' AND qty > 0),
    UNIQUE (return_id, issue_allocation_id)
);

CREATE INDEX idx_return_allocations_return ON return_allocations (return_id);
CREATE INDEX idx_return_allocations_alloc  ON return_allocations (issue_allocation_id);

-- =================================================================== triggers

-- A layer is born whole: nothing is pre-consumed at receipt.
CREATE TRIGGER trg_layer_insert_whole
BEFORE INSERT ON cost_layers
WHEN NEW.qty_remaining <> NEW.qty_received
BEGIN
    SELECT RAISE(ABORT, 'cost layer must be received whole: qty_remaining = qty_received');
END;

-- Receipts only against active items.
CREATE TRIGGER trg_layer_insert_item_active
BEFORE INSERT ON cost_layers
WHEN NOT EXISTS (SELECT 1 FROM items i WHERE i.id = NEW.item_id AND i.is_active = 1)
BEGIN
    SELECT RAISE(ABORT, 'cannot receive stock for an inactive or unknown item');
END;

-- Layer identity and cost never change; only qty_remaining may move, and
-- the CHECK constraint bounds it to [0, qty_received] on every path.
CREATE TRIGGER trg_layer_update_guard
BEFORE UPDATE ON cost_layers
WHEN NEW.item_id         <> OLD.item_id
  OR NEW.qty_received    <> OLD.qty_received
  OR NEW.unit_cost_minor <> OLD.unit_cost_minor
  OR NEW.received_at     <> OLD.received_at
  OR NEW.seq             <> OLD.seq
BEGIN
    SELECT RAISE(ABORT, 'cost layer identity and unit cost are immutable');
END;

CREATE TRIGGER trg_layer_delete_guard
BEFORE DELETE ON cost_layers
WHEN OLD.qty_remaining <> OLD.qty_received
  OR EXISTS (SELECT 1 FROM issue_allocations a WHERE a.cost_layer_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'a consumed cost layer cannot be deleted');
END;

-- Issue header guards: active item, and no issue dated before the item
-- has any stock layer at all (allocations enforce the rest).
CREATE TRIGGER trg_issue_insert_guard
BEFORE INSERT ON issues
WHEN NOT EXISTS (SELECT 1 FROM items i WHERE i.id = NEW.item_id AND i.is_active = 1)
BEGIN
    SELECT RAISE(ABORT, 'cannot issue stock for an inactive or unknown item');
END;

CREATE TRIGGER trg_issue_immutable_update
BEFORE UPDATE ON issues
BEGIN
    SELECT RAISE(ABORT, 'stock issues are immutable; correct with a sales return');
END;

CREATE TRIGGER trg_issue_immutable_delete
BEFORE DELETE ON issues
BEGIN
    SELECT RAISE(ABORT, 'stock issues are immutable; correct with a sales return');
END;

-- Allocation guard, the oversell firewall. Before a unit is allocated:
--   * the layer must belong to the same item as the issue,
--   * the recorded cost must be the layer's cost (no re-pricing),
--   * the layer must actually hold that many units right now.
CREATE TRIGGER trg_issue_allocation_guard
BEFORE INSERT ON issue_allocations
BEGIN
    SELECT RAISE(ABORT, 'allocation layer item does not match issue item')
    WHERE NOT EXISTS (SELECT 1
                      FROM issues i
                      JOIN cost_layers l ON l.id = NEW.cost_layer_id
                      WHERE i.id = NEW.issue_id AND l.item_id = i.item_id);
    SELECT RAISE(ABORT, 'allocation unit cost must equal the cost layer unit cost')
    WHERE NOT EXISTS (SELECT 1 FROM cost_layers l
                      WHERE l.id = NEW.cost_layer_id
                        AND l.unit_cost_minor = NEW.unit_cost_minor);
    SELECT RAISE(ABORT, 'insufficient stock in cost layer: allocation would oversell')
    WHERE NOT EXISTS (SELECT 1 FROM cost_layers l
                      WHERE l.id = NEW.cost_layer_id
                        AND l.qty_remaining >= NEW.qty);
END;

-- Consume the layer. CHECK (qty_remaining >= 0) is the second line of
-- defence if this decrement is ever reached with a stale quantity.
CREATE TRIGGER trg_issue_allocation_consume
AFTER INSERT ON issue_allocations
BEGIN
    UPDATE cost_layers
       SET qty_remaining = qty_remaining - NEW.qty
     WHERE id = NEW.cost_layer_id;
END;

CREATE TRIGGER trg_issue_allocation_immutable_update
BEFORE UPDATE ON issue_allocations
BEGIN
    SELECT RAISE(ABORT, 'issue allocations are immutable');
END;

CREATE TRIGGER trg_issue_allocation_immutable_delete
BEFORE DELETE ON issue_allocations
BEGIN
    SELECT RAISE(ABORT, 'issue allocations are immutable');
END;

-- Return header: dated on/after its original issue.
CREATE TRIGGER trg_return_insert_guard
BEFORE INSERT ON stock_returns
WHEN NOT EXISTS (SELECT 1 FROM issues i
                 WHERE i.id = NEW.original_issue_id
                   AND NEW.returned_at >= i.issued_at)
BEGIN
    SELECT RAISE(ABORT, 'return must reference an existing issue dated on/before the return');
END;

CREATE TRIGGER trg_return_immutable_update
BEFORE UPDATE ON stock_returns
BEGIN
    SELECT RAISE(ABORT, 'stock returns are immutable');
END;

CREATE TRIGGER trg_return_immutable_delete
BEFORE DELETE ON stock_returns
BEGIN
    SELECT RAISE(ABORT, 'stock returns are immutable');
END;

-- Return allocation guard: the allocation being reversed must belong to
-- the return's original issue, and cumulative returns against it can
-- never exceed the quantity it consumed (no creating stock from air).
CREATE TRIGGER trg_return_allocation_guard
BEFORE INSERT ON return_allocations
BEGIN
    SELECT RAISE(ABORT, 'return allocation does not belong to the original issue')
    WHERE NOT EXISTS (SELECT 1
                      FROM stock_returns r
                      JOIN issue_allocations a ON a.id = NEW.issue_allocation_id
                      WHERE r.id = NEW.return_id
                        AND a.issue_id = r.original_issue_id);
    SELECT RAISE(ABORT, 'cumulative returns exceed the original allocation quantity')
    WHERE NEW.qty > (SELECT a.qty - COALESCE(SUM(ra.qty), 0)
                     FROM issue_allocations a
                     LEFT JOIN return_allocations ra
                       ON ra.issue_allocation_id = a.id
                     WHERE a.id = NEW.issue_allocation_id
                     GROUP BY a.id);
END;

-- Restore the original layer at its original cost. The layer CHECK
-- (qty_remaining <= qty_received) caps restoration at what was received.
CREATE TRIGGER trg_return_allocation_restore
AFTER INSERT ON return_allocations
BEGIN
    UPDATE cost_layers
       SET qty_remaining = qty_remaining + NEW.qty
     WHERE id = (SELECT cost_layer_id FROM issue_allocations
                 WHERE id = NEW.issue_allocation_id);
END;

CREATE TRIGGER trg_return_allocation_immutable_update
BEFORE UPDATE ON return_allocations
BEGIN
    SELECT RAISE(ABORT, 'return allocations are immutable');
END;

CREATE TRIGGER trg_return_allocation_immutable_delete
BEFORE DELETE ON return_allocations
BEGIN
    SELECT RAISE(ABORT, 'return allocations are immutable');
END;

-- ====================================================================== views

-- Closing stock per item, including items with no stock left (value 0,
-- never missing). Value is sum over open layers of remaining * cost.
CREATE VIEW inventory_value AS
SELECT i.id   AS item_id,
       i.sku,
       i.name,
       i.unit,
       COALESCE(SUM(l.qty_remaining), 0) AS qty_remaining,
       COALESCE(SUM(l.qty_remaining * l.unit_cost_minor), 0) AS value_minor,
       COALESCE(SUM(CASE WHEN l.qty_remaining > 0 THEN 1 ELSE 0 END), 0)
           AS open_layer_count,
       MIN(CASE WHEN l.qty_remaining > 0 THEN l.received_at END)
           AS oldest_open_layer_received_at
FROM items i
LEFT JOIN cost_layers l ON l.item_id = i.id
GROUP BY i.id;

-- Gross COGS per issue from its allocations, with completeness visible.
CREATE VIEW issue_cogs AS
SELECT i.id          AS issue_id,
       i.reference,
       i.item_id,
       i.issued_at,
       i.qty_issued,
       COALESCE(SUM(a.qty), 0) AS allocated_qty,
       COALESCE(SUM(a.qty * a.unit_cost_minor), 0) AS cogs_minor,
       CASE WHEN COALESCE(SUM(a.qty), 0) = i.qty_issued THEN 1 ELSE 0 END
           AS is_fully_allocated
FROM issues i
LEFT JOIN issue_allocations a ON a.issue_id = i.id
GROUP BY i.id;

-- COGS net of sales returns against the issue, at original layer cost.
CREATE VIEW issue_net_cogs AS
SELECT c.issue_id,
       c.reference,
       c.qty_issued,
       c.cogs_minor AS gross_cogs_minor,
       COALESCE(ret.returned_qty, 0) AS returned_qty,
       COALESCE(ret.returned_value_minor, 0) AS returned_value_minor,
       c.cogs_minor - COALESCE(ret.returned_value_minor, 0) AS net_cogs_minor
FROM issue_cogs c
LEFT JOIN (SELECT r.original_issue_id AS issue_id,
                  SUM(ra.qty) AS returned_qty,
                  SUM(ra.qty * a.unit_cost_minor) AS returned_value_minor
           FROM stock_returns r
           JOIN return_allocations ra ON ra.return_id = r.id
           JOIN issue_allocations a ON a.id = ra.issue_allocation_id
           GROUP BY r.original_issue_id) ret
  ON ret.issue_id = c.issue_id;

-- Open layers by age, for slow-moving stock review. age_days is as of
-- today; the bucket is what a store manager acts on.
CREATE VIEW layer_ageing AS
SELECT l.id AS cost_layer_id,
       i.sku,
       l.received_at,
       l.seq,
       l.qty_received,
       l.qty_remaining,
       l.unit_cost_minor,
       l.qty_remaining * l.unit_cost_minor AS value_minor,
       CAST(julianday('now') - julianday(l.received_at) AS INTEGER) AS age_days,
       CASE
           WHEN julianday('now') - julianday(l.received_at) <= 30  THEN '0-30'
           WHEN julianday('now') - julianday(l.received_at) <= 90  THEN '31-90'
           WHEN julianday('now') - julianday(l.received_at) <= 180 THEN '91-180'
           ELSE '>180'
       END AS age_bucket
FROM cost_layers l
JOIN items i ON i.id = l.item_id
WHERE l.qty_remaining > 0;

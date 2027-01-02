-- Day 55: Double-entry ledger (SQLite)
-- Money is stored as integer minor units (for example paisa or cents).
-- An entry starts as a draft, receives its lines, and may move to posted
-- only when total debits equal total credits across at least two lines.
-- Balances are derived from posted lines, never stored as editable totals.

PRAGMA foreign_keys = ON;

CREATE TABLE periods (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    starts_on  TEXT NOT NULL CHECK (date(starts_on) IS NOT NULL),
    ends_on    TEXT NOT NULL CHECK (date(ends_on) IS NOT NULL),
    is_closed  INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0, 1)),
    CHECK (starts_on <= ends_on)
);

CREATE TABLE accounts (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    type        TEXT NOT NULL CHECK (
                    type IN ('asset', 'liability', 'equity', 'revenue', 'expense')
                ),
    normal_side TEXT NOT NULL CHECK (normal_side IN ('debit', 'credit')),
    CHECK (
        (type IN ('asset', 'expense') AND normal_side = 'debit')
        OR (type IN ('liability', 'equity', 'revenue') AND normal_side = 'credit')
    )
);

CREATE TABLE journal_entries (
    id         INTEGER PRIMARY KEY,
    period_id  INTEGER NOT NULL REFERENCES periods(id),
    entry_date TEXT NOT NULL CHECK (date(entry_date) IS NOT NULL),
    memo       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'posted'))
);

CREATE TABLE journal_lines (
    id           INTEGER PRIMARY KEY,
    entry_id     INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
    account_id   INTEGER NOT NULL REFERENCES accounts(id),
    side         TEXT NOT NULL CHECK (side IN ('debit', 'credit')),
    -- No negative or zero postings, and no floating point money.
    amount_minor INTEGER NOT NULL CHECK (
                     typeof(amount_minor) = 'integer' AND amount_minor > 0
                 )
);

CREATE INDEX journal_lines_entry_idx ON journal_lines(entry_id);
CREATE INDEX journal_lines_account_idx ON journal_lines(account_id);
CREATE INDEX journal_entries_period_idx ON journal_entries(period_id, status);

-- Entries cannot be created already posted, in a closed period, or dated
-- outside their period.
CREATE TRIGGER journal_entries_insert_guard
BEFORE INSERT ON journal_entries
BEGIN
    SELECT RAISE(ABORT, 'entry must start as draft')
    WHERE NEW.status <> 'draft';

    SELECT RAISE(ABORT, 'period is closed')
    WHERE EXISTS (
        SELECT 1 FROM periods
        WHERE id = NEW.period_id AND is_closed = 1
    );

    SELECT RAISE(ABORT, 'entry date outside period')
    WHERE EXISTS (
        SELECT 1 FROM periods
        WHERE id = NEW.period_id
          AND (NEW.entry_date < starts_on OR NEW.entry_date > ends_on)
    );
END;

-- The core double-entry rule, enforced by the database at posting time:
-- at least two lines, at least one debit and one credit, debits = credits,
-- and the period must still be open.
CREATE TRIGGER journal_entries_posting_guard
BEFORE UPDATE OF status ON journal_entries
WHEN NEW.status = 'posted' AND OLD.status = 'draft'
BEGIN
    SELECT RAISE(ABORT, 'period is closed')
    WHERE EXISTS (
        SELECT 1 FROM periods
        WHERE id = OLD.period_id AND is_closed = 1
    );

    SELECT RAISE(ABORT, 'unbalanced journal entry')
    WHERE (
        SELECT COUNT(*) FROM journal_lines WHERE entry_id = OLD.id
    ) < 2
    OR (
        SELECT COALESCE(SUM(amount_minor), 0) FROM journal_lines
        WHERE entry_id = OLD.id AND side = 'debit'
    ) <> (
        SELECT COALESCE(SUM(amount_minor), 0) FROM journal_lines
        WHERE entry_id = OLD.id AND side = 'credit'
    )
    OR (
        SELECT COALESCE(SUM(amount_minor), 0) FROM journal_lines
        WHERE entry_id = OLD.id AND side = 'debit'
    ) = 0;
END;

-- Posted entries are immutable. Corrections belong in a new reversing entry.
CREATE TRIGGER journal_entries_posted_no_update
BEFORE UPDATE ON journal_entries
WHEN OLD.status = 'posted'
BEGIN
    SELECT RAISE(ABORT, 'posted entry is immutable');
END;

CREATE TRIGGER journal_entries_posted_no_delete
BEFORE DELETE ON journal_entries
WHEN OLD.status = 'posted'
BEGIN
    SELECT RAISE(ABORT, 'posted entry is immutable');
END;

-- Lines may change only while their entry is a draft in an open period.
CREATE TRIGGER journal_lines_insert_guard
BEFORE INSERT ON journal_lines
BEGIN
    SELECT RAISE(ABORT, 'cannot add line to posted entry or closed period')
    WHERE EXISTS (
        SELECT 1
        FROM journal_entries AS e
        JOIN periods AS p ON p.id = e.period_id
        WHERE e.id = NEW.entry_id
          AND (e.status = 'posted' OR p.is_closed = 1)
    );
END;

CREATE TRIGGER journal_lines_update_guard
BEFORE UPDATE ON journal_lines
BEGIN
    SELECT RAISE(ABORT, 'cannot change line of posted entry or closed period')
    WHERE EXISTS (
        SELECT 1
        FROM journal_entries AS e
        JOIN periods AS p ON p.id = e.period_id
        WHERE e.id = OLD.entry_id
          AND (e.status = 'posted' OR p.is_closed = 1)
    );
END;

CREATE TRIGGER journal_lines_delete_guard
BEFORE DELETE ON journal_lines
BEGIN
    SELECT RAISE(ABORT, 'cannot delete line of posted entry or closed period')
    WHERE EXISTS (
        SELECT 1
        FROM journal_entries AS e
        JOIN periods AS p ON p.id = e.period_id
        WHERE e.id = OLD.entry_id
          AND (e.status = 'posted' OR p.is_closed = 1)
    );
END;

-- Period close lock: a period with draft entries cannot close, and a
-- closed period cannot be reopened.
CREATE TRIGGER periods_close_guard
BEFORE UPDATE OF is_closed ON periods
BEGIN
    SELECT RAISE(ABORT, 'closed period cannot be reopened')
    WHERE OLD.is_closed = 1 AND NEW.is_closed = 0;

    SELECT RAISE(ABORT, 'period has draft entries')
    WHERE OLD.is_closed = 0 AND NEW.is_closed = 1
      AND EXISTS (
          SELECT 1 FROM journal_entries
          WHERE period_id = OLD.id AND status = 'draft'
      );
END;

-- Balance view over posted lines only. balance_minor is signed as
-- debits minus credits; normal_balance_minor flips the sign for
-- credit-normal accounts so revenue and liabilities read positive.
CREATE VIEW account_balances AS
SELECT
    a.id AS account_id,
    a.code,
    a.name,
    a.type,
    a.normal_side,
    COALESCE(SUM(CASE WHEN l.side = 'debit' THEN l.amount_minor END), 0)
        AS debit_total_minor,
    COALESCE(SUM(CASE WHEN l.side = 'credit' THEN l.amount_minor END), 0)
        AS credit_total_minor,
    COALESCE(SUM(CASE WHEN l.side = 'debit' THEN l.amount_minor END), 0)
        - COALESCE(SUM(CASE WHEN l.side = 'credit' THEN l.amount_minor END), 0)
        AS balance_minor,
    CASE
        WHEN a.normal_side = 'debit' THEN
            COALESCE(SUM(CASE WHEN l.side = 'debit' THEN l.amount_minor END), 0)
            - COALESCE(SUM(CASE WHEN l.side = 'credit' THEN l.amount_minor END), 0)
        ELSE
            COALESCE(SUM(CASE WHEN l.side = 'credit' THEN l.amount_minor END), 0)
            - COALESCE(SUM(CASE WHEN l.side = 'debit' THEN l.amount_minor END), 0)
    END AS normal_balance_minor
FROM accounts AS a
LEFT JOIN (
    SELECT l.account_id, l.side, l.amount_minor
    FROM journal_lines AS l
    JOIN journal_entries AS e ON e.id = l.entry_id AND e.status = 'posted'
) AS l ON l.account_id = a.id
GROUP BY a.id, a.code, a.name, a.type, a.normal_side;

-- Trial balance: every account placed in the debit or credit column by the
-- sign of its balance. The two column totals must be equal.
CREATE VIEW trial_balance AS
SELECT
    account_id,
    code,
    name,
    type,
    CASE WHEN balance_minor > 0 THEN balance_minor ELSE 0 END AS debit_minor,
    CASE WHEN balance_minor < 0 THEN -balance_minor ELSE 0 END AS credit_minor
FROM account_balances;

-- Trial balance query (totals row proves debits equal credits):
-- SELECT code, name, debit_minor, credit_minor FROM trial_balance ORDER BY code;
-- SELECT SUM(debit_minor) AS total_debits, SUM(credit_minor) AS total_credits
-- FROM trial_balance;

-- Day 51: double-entry ledger for industrial accounts (SQLite).
--
-- Design rules enforced by the database itself, not by caller discipline:
--   * Money is integer minor units (paisa/cents). REAL amounts are rejected
--     by typeof() checks, so a float can never enter a money column.
--   * Every journal line is exactly one-sided: debit XOR credit, positive.
--   * An entry may only move draft -> posted when it has >= 2 lines and
--     sum(debits) = sum(credits) > 0.
--   * Posted entries and their lines are immutable (no UPDATE/DELETE, no
--     late line inserts). Corrections are reversal entries that mirror the
--     original line-for-line with sides swapped; an entry can be reversed
--     at most once.
--   * Entries dated inside a closed accounting period cannot be created
--     or posted (no backdating into a closed month).
--   * idempotency_key is UNIQUE, so a retried posting cannot double-post.
--   * Lines may only touch active accounts in the entry's currency.
--
-- Apply with:  PRAGMA foreign_keys = ON;  (per-connection in SQLite)

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- accounts
CREATE TABLE accounts (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE
                  CHECK (length(code) BETWEEN 1 AND 32),
    name          TEXT NOT NULL CHECK (length(trim(name)) > 0),
    account_type  TEXT NOT NULL
                  CHECK (account_type IN
                         ('asset', 'liability', 'equity', 'revenue', 'expense')),
    normal_side   TEXT NOT NULL CHECK (normal_side IN ('debit', 'credit')),
    currency_code TEXT NOT NULL
                  CHECK (length(currency_code) = 3
                         AND currency_code = upper(currency_code)),
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    -- Normal side is a property of the account type, not a free choice.
    CHECK ((account_type IN ('asset', 'expense')    AND normal_side = 'debit')
        OR (account_type IN ('liability', 'equity', 'revenue')
            AND normal_side = 'credit'))
);

-- -------------------------------------------------------- accounting periods
CREATE TABLE accounting_periods (
    period_key TEXT PRIMARY KEY
               CHECK (period_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
    starts_on  TEXT NOT NULL
               CHECK (date(starts_on) IS NOT NULL AND date(starts_on) = starts_on),
    ends_on    TEXT NOT NULL
               CHECK (date(ends_on) IS NOT NULL AND date(ends_on) = ends_on),
    is_closed  INTEGER NOT NULL DEFAULT 0 CHECK (is_closed IN (0, 1)),
    CHECK (ends_on >= starts_on),
    CHECK (period_key = substr(starts_on, 1, 7))
);

-- ------------------------------------------------------------ journal entries
CREATE TABLE journal_entries (
    id                    INTEGER PRIMARY KEY,
    -- Caller-supplied key for safe retries; one key, one entry, ever.
    idempotency_key       TEXT NOT NULL UNIQUE
                          CHECK (length(trim(idempotency_key)) > 0),
    entry_date            TEXT NOT NULL
                          CHECK (date(entry_date) IS NOT NULL
                                 AND date(entry_date) = entry_date),
    memo                  TEXT NOT NULL CHECK (length(trim(memo)) > 0),
    currency_code         TEXT NOT NULL
                          CHECK (length(currency_code) = 3
                                 AND currency_code = upper(currency_code)),
    status                TEXT NOT NULL DEFAULT 'draft'
                          CHECK (status IN ('draft', 'posted')),
    -- Set only by the posting UPDATE, together with status = 'posted'.
    posted_at             TEXT,
    -- Non-NULL marks this entry as the reversal of a posted original.
    reversal_of_entry_id  INTEGER REFERENCES journal_entries (id),
    CHECK ((status = 'draft'  AND posted_at IS NULL)
        OR (status = 'posted' AND posted_at IS NOT NULL)),
    CHECK (reversal_of_entry_id IS NULL OR reversal_of_entry_id <> id)
);

-- An original may be reversed at most once.
CREATE UNIQUE INDEX uq_one_reversal_per_entry
    ON journal_entries (reversal_of_entry_id)
    WHERE reversal_of_entry_id IS NOT NULL;

CREATE INDEX idx_journal_entries_date ON journal_entries (entry_date);

-- -------------------------------------------------------------- journal lines
CREATE TABLE journal_lines (
    id           INTEGER PRIMARY KEY,
    entry_id     INTEGER NOT NULL
                 REFERENCES journal_entries (id) ON DELETE CASCADE,
    account_id   INTEGER NOT NULL REFERENCES accounts (id),
    -- Integer minor units only. typeof() defeats column affinity, which
    -- would otherwise happily store 10.5 in an INTEGER column as REAL.
    debit_minor  INTEGER NOT NULL DEFAULT 0
                 CHECK (typeof(debit_minor) = 'integer' AND debit_minor >= 0),
    credit_minor INTEGER NOT NULL DEFAULT 0
                 CHECK (typeof(credit_minor) = 'integer' AND credit_minor >= 0),
    -- Exactly one side positive: no zero lines, no two-sided lines,
    -- and (with the >= 0 checks above) no negative amounts.
    CHECK ((debit_minor > 0 AND credit_minor = 0)
        OR (credit_minor > 0 AND debit_minor = 0))
);

CREATE INDEX idx_journal_lines_entry   ON journal_lines (entry_id);
CREATE INDEX idx_journal_lines_account ON journal_lines (account_id);

-- =================================================================== triggers

-- Entries are born as drafts. Inserting straight into 'posted' would skip
-- the balance check (no lines exist yet), so it is refused outright.
CREATE TRIGGER trg_entry_insert_must_be_draft
BEFORE INSERT ON journal_entries
WHEN NEW.status <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'journal entry must be inserted as draft, then posted');
END;

-- No entry may be created with a date inside a closed period.
CREATE TRIGGER trg_entry_insert_period_open
BEFORE INSERT ON journal_entries
WHEN EXISTS (SELECT 1 FROM accounting_periods p
             WHERE p.is_closed = 1
               AND NEW.entry_date BETWEEN p.starts_on AND p.ends_on)
BEGIN
    SELECT RAISE(ABORT, 'entry_date falls in a closed accounting period');
END;

-- A reversal must point at a posted entry that is not itself a reversal.
CREATE TRIGGER trg_reversal_target_valid
BEFORE INSERT ON journal_entries
WHEN NEW.reversal_of_entry_id IS NOT NULL
 AND NOT EXISTS (SELECT 1 FROM journal_entries o
                 WHERE o.id = NEW.reversal_of_entry_id
                   AND o.status = 'posted'
                   AND o.reversal_of_entry_id IS NULL
                   AND o.currency_code = NEW.currency_code
                   AND NEW.entry_date >= o.entry_date)
BEGIN
    SELECT RAISE(ABORT,
        'reversal target must be a posted non-reversal entry in the same currency, dated on/before the reversal');
END;

-- Lines: parent must still be a draft, account active and same currency.
CREATE TRIGGER trg_line_insert_guard
BEFORE INSERT ON journal_lines
BEGIN
    SELECT RAISE(ABORT, 'cannot add lines to a posted entry')
    WHERE NOT EXISTS (SELECT 1 FROM journal_entries e
                      WHERE e.id = NEW.entry_id AND e.status = 'draft');
    SELECT RAISE(ABORT, 'account is inactive or currency does not match entry')
    WHERE NOT EXISTS (SELECT 1
                      FROM accounts a
                      JOIN journal_entries e ON e.id = NEW.entry_id
                      WHERE a.id = NEW.account_id
                        AND a.is_active = 1
                        AND a.currency_code = e.currency_code);
END;

CREATE TRIGGER trg_line_update_guard
BEFORE UPDATE ON journal_lines
BEGIN
    SELECT RAISE(ABORT, 'lines of a posted entry are immutable')
    WHERE EXISTS (SELECT 1 FROM journal_entries e
                  WHERE e.id IN (OLD.entry_id, NEW.entry_id)
                    AND e.status = 'posted');
    SELECT RAISE(ABORT, 'account is inactive or currency does not match entry')
    WHERE NOT EXISTS (SELECT 1
                      FROM accounts a
                      JOIN journal_entries e ON e.id = NEW.entry_id
                      WHERE a.id = NEW.account_id
                        AND a.is_active = 1
                        AND a.currency_code = e.currency_code);
END;

CREATE TRIGGER trg_line_delete_guard
BEFORE DELETE ON journal_lines
WHEN EXISTS (SELECT 1 FROM journal_entries e
             WHERE e.id = OLD.entry_id AND e.status = 'posted')
BEGIN
    SELECT RAISE(ABORT, 'lines of a posted entry are immutable');
END;

-- Posting gate + immutability, in one place:
--   posted -> anything        : refused (corrections are reversals)
--   draft  -> posted          : period open, >= 2 lines, debits = credits,
--                               and a reversal must mirror its original
--                               per account with sides swapped.
CREATE TRIGGER trg_entry_update_guard
BEFORE UPDATE ON journal_entries
BEGIN
    SELECT RAISE(ABORT, 'posted journal entries are immutable; post a reversal')
    WHERE OLD.status = 'posted';

    SELECT RAISE(ABORT, 'entry_date falls in a closed accounting period')
    WHERE NEW.status = 'posted'
      AND EXISTS (SELECT 1 FROM accounting_periods p
                  WHERE p.is_closed = 1
                    AND NEW.entry_date BETWEEN p.starts_on AND p.ends_on);

    SELECT RAISE(ABORT, 'entry does not balance: sum(debits) must equal sum(credits) over at least 2 lines')
    WHERE NEW.status = 'posted'
      AND NOT EXISTS (SELECT 1 FROM journal_lines l
                      WHERE l.entry_id = NEW.id
                      GROUP BY l.entry_id
                      HAVING COUNT(*) >= 2
                         AND SUM(l.debit_minor) = SUM(l.credit_minor)
                         AND SUM(l.debit_minor) > 0);

    -- Reversal mirror check: grouped per account, this entry's debits must
    -- equal the original's credits and vice versa, with no extra accounts.
    SELECT RAISE(ABORT, 'reversal lines must mirror the original entry with sides swapped')
    WHERE NEW.status = 'posted'
      AND NEW.reversal_of_entry_id IS NOT NULL
      AND EXISTS (
            SELECT 1
            FROM (SELECT account_id,
                         SUM(debit_minor)  AS d,
                         SUM(credit_minor) AS c
                  FROM journal_lines WHERE entry_id = NEW.reversal_of_entry_id
                  GROUP BY account_id) orig
            LEFT JOIN (SELECT account_id,
                              SUM(debit_minor)  AS d,
                              SUM(credit_minor) AS c
                       FROM journal_lines WHERE entry_id = NEW.id
                       GROUP BY account_id) rev
              ON rev.account_id = orig.account_id
            WHERE rev.account_id IS NULL OR rev.d <> orig.c OR rev.c <> orig.d
            UNION ALL
            SELECT 1
            FROM (SELECT account_id FROM journal_lines
                  WHERE entry_id = NEW.id GROUP BY account_id) rev
            LEFT JOIN (SELECT account_id FROM journal_lines
                       WHERE entry_id = NEW.reversal_of_entry_id
                       GROUP BY account_id) orig
              ON orig.account_id = rev.account_id
            WHERE orig.account_id IS NULL);
END;

CREATE TRIGGER trg_entry_delete_guard
BEFORE DELETE ON journal_entries
WHEN OLD.status = 'posted'
BEGIN
    SELECT RAISE(ABORT, 'posted journal entries cannot be deleted; post a reversal');
END;

-- ====================================================================== views

-- Per-entry balance state, for drafts awaiting posting and for audit.
CREATE VIEW entry_balance_check AS
SELECT e.id              AS entry_id,
       e.idempotency_key,
       e.entry_date,
       e.status,
       COUNT(l.id)       AS line_count,
       COALESCE(SUM(l.debit_minor), 0)  AS total_debit_minor,
       COALESCE(SUM(l.credit_minor), 0) AS total_credit_minor,
       CASE WHEN COUNT(l.id) >= 2
             AND SUM(l.debit_minor) = SUM(l.credit_minor)
             AND SUM(l.debit_minor) > 0
            THEN 1 ELSE 0 END AS is_balanced
FROM journal_entries e
LEFT JOIN journal_lines l ON l.entry_id = e.id
GROUP BY e.id;

-- Account balances from POSTED entries only (drafts never move money).
-- balance_minor is debit-positive; normal_balance_minor is signed so that
-- a healthy balance reads positive on the account's normal side.
CREATE VIEW account_balances AS
SELECT a.id            AS account_id,
       a.code,
       a.name,
       a.account_type,
       a.normal_side,
       a.currency_code,
       COALESCE(agg.total_debit_minor, 0)  AS total_debit_minor,
       COALESCE(agg.total_credit_minor, 0) AS total_credit_minor,
       COALESCE(agg.total_debit_minor, 0) - COALESCE(agg.total_credit_minor, 0)
           AS balance_minor,
       CASE WHEN a.normal_side = 'debit'
            THEN COALESCE(agg.total_debit_minor, 0)
                 - COALESCE(agg.total_credit_minor, 0)
            ELSE COALESCE(agg.total_credit_minor, 0)
                 - COALESCE(agg.total_debit_minor, 0)
       END AS normal_balance_minor
FROM accounts a
LEFT JOIN (SELECT l.account_id,
                  SUM(l.debit_minor)  AS total_debit_minor,
                  SUM(l.credit_minor) AS total_credit_minor
           FROM journal_lines l
           JOIN journal_entries e ON e.id = l.entry_id AND e.status = 'posted'
           GROUP BY l.account_id) agg
  ON agg.account_id = a.id;

-- Whole-ledger proof: across posted entries, debits must equal credits.
CREATE VIEW trial_balance AS
SELECT e.currency_code,
       SUM(l.debit_minor)  AS total_debit_minor,
       SUM(l.credit_minor) AS total_credit_minor,
       SUM(l.debit_minor) - SUM(l.credit_minor) AS difference_minor
FROM journal_entries e
JOIN journal_lines l ON l.entry_id = e.id
WHERE e.status = 'posted'
GROUP BY e.currency_code;

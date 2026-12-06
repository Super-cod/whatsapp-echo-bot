-- Reminders retry delivery instead of being lost when a send fails: track consecutive
-- delivery failures and allow a final 'failed' status.
CREATE TABLE reminders_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    due_at TEXT NOT NULL,
    recurrence TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'done', 'cancelled', 'failed')),
    failures INTEGER NOT NULL DEFAULT 0
);
INSERT INTO reminders_new (id, text, due_at, recurrence, status)
    SELECT id, text, due_at, recurrence, status FROM reminders;
DROP TABLE reminders;
ALTER TABLE reminders_new RENAME TO reminders;

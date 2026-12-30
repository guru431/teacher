ALTER TABLE message ADD COLUMN guard_retried INTEGER NOT NULL DEFAULT 0
    CHECK (guard_retried IN (0, 1));

ALTER TABLE message ADD COLUMN is_unchecked_answer INTEGER NOT NULL DEFAULT 0
    CHECK (is_unchecked_answer IN (0, 1));

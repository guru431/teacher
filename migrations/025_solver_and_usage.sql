ALTER TABLE task ADD COLUMN solve_attempts INTEGER NOT NULL DEFAULT 0 CHECK(solve_attempts >= 0);
ALTER TABLE task ADD COLUMN solve_state TEXT NOT NULL DEFAULT 'pending' CHECK(solve_state IN ('pending', 'unavailable', 'unknown', 'done'));
ALTER TABLE task ADD COLUMN solve_at TEXT;
ALTER TABLE task ADD COLUMN solve_retry_after TEXT;

-- Неизвестный расход не равен нулевому: до конца местных суток бюджет закрыт.
CREATE TABLE llm_unaccounted (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX llm_unaccounted_date ON llm_unaccounted(created_at);

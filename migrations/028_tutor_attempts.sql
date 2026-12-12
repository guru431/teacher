ALTER TABLE task ADD COLUMN instance_key TEXT;
UPDATE task SET instance_key = lower(hex(randomblob(16)));
CREATE TRIGGER task_assign_instance AFTER INSERT ON task
WHEN NEW.instance_key IS NULL
BEGIN
    UPDATE task SET instance_key = lower(hex(randomblob(16))) WHERE id = NEW.id;
END;

CREATE TABLE practice_active_day (
    item_id INTEGER NOT NULL REFERENCES practice_item(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    PRIMARY KEY (item_id, day)
);
INSERT INTO practice_active_day (item_id, day)
SELECT id, substr(answered_at, 1, 10) FROM practice_item WHERE answered_at IS NOT NULL;

ALTER TABLE topic ADD COLUMN general INTEGER NOT NULL DEFAULT 0 CHECK (general IN (0, 1));
UPDATE topic SET general = 1
WHERE chapter_id IS NULL AND name = 'Общие задачи'
  AND id IN (
      SELECT min(id) FROM topic WHERE chapter_id IS NULL AND name = 'Общие задачи'
      GROUP BY subject_id HAVING count(*) = 1
  );

UPDATE task SET solve_retry_after = coalesce(solve_at, created_at)
WHERE solve_attempts >= 3 AND solve_retry_after IS NULL;

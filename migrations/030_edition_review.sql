-- Сохраняем прежнее оглавление до окончания сверки нового издания.
-- Глава без связей может исчезнуть, но её номер и страницы нужны для сравнения.
ALTER TABLE chapter ADD COLUMN outline_retired INTEGER NOT NULL DEFAULT 0
    CHECK (outline_retired IN (0, 1));

CREATE TABLE edition_chapter_snapshot (
    id INTEGER PRIMARY KEY,
    textbook_id INTEGER NOT NULL REFERENCES textbook(id) ON DELETE CASCADE,
    chapter_id INTEGER REFERENCES chapter(id) ON DELETE SET NULL,
    number TEXT,
    title TEXT NOT NULL,
    page_from INTEGER,
    page_to INTEGER,
    is_current INTEGER NOT NULL CHECK (is_current IN (0, 1))
);

CREATE INDEX idx_edition_snapshot_book ON edition_chapter_snapshot(textbook_id, id);

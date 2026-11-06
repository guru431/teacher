CREATE TABLE preparation (
    id INTEGER PRIMARY KEY,
    mark_id INTEGER NOT NULL UNIQUE REFERENCES lesson_mark(id) ON DELETE CASCADE,
    subject_id INTEGER NOT NULL REFERENCES subject(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);
CREATE TABLE preparation_chapter (
    preparation_id INTEGER NOT NULL REFERENCES preparation(id) ON DELETE CASCADE,
    chapter_id INTEGER NOT NULL REFERENCES chapter(id) ON DELETE CASCADE,
    reviewed_at TEXT,
    PRIMARY KEY(preparation_id, chapter_id)
);

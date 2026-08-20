CREATE TABLE IF NOT EXISTS child (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,
    grade           INTEGER NOT NULL,
    birth_year      INTEGER,
    motivation_mode TEXT NOT NULL DEFAULT 'calm'
                    CHECK (motivation_mode IN ('calm', 'game')),
    tts_enabled     INTEGER NOT NULL DEFAULT 0
);

-- Учётные записи: у родителя и у каждого ребёнка своя. child_id заполнен
-- только у роли child и определяет, чей контур видит вошедший.
CREATE TABLE IF NOT EXISTS account (
    id            INTEGER PRIMARY KEY,
    login         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('parent', 'child')),
    child_id      INTEGER REFERENCES child(id) ON DELETE CASCADE,
    created_at    TEXT NOT NULL,
    CHECK ((role = 'child') = (child_id IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS teacher (
    id         INTEGER PRIMARY KEY,
    full_name  TEXT NOT NULL,
    short_name TEXT,
    contact    TEXT,
    note       TEXT
);

CREATE TABLE IF NOT EXISTS subject (
    id         INTEGER PRIMARY KEY,
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    year       INTEGER NOT NULL,
    teacher_id INTEGER REFERENCES teacher(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS textbook (
    id           INTEGER PRIMARY KEY,
    subject_id   INTEGER NOT NULL REFERENCES subject(id) ON DELETE CASCADE,
    title        TEXT NOT NULL,
    authors      TEXT,
    edition      TEXT,
    year         INTEGER,
    source       TEXT,
    file_path    TEXT,
    parse_status TEXT NOT NULL DEFAULT 'none'
                 CHECK (parse_status IN ('none', 'pending', 'done', 'failed'))
);

CREATE TABLE IF NOT EXISTS chapter (
    id          INTEGER PRIMARY KEY,
    textbook_id INTEGER NOT NULL REFERENCES textbook(id) ON DELETE CASCADE,
    parent_id   INTEGER REFERENCES chapter(id) ON DELETE CASCADE,
    number      TEXT,
    title       TEXT NOT NULL,
    page_from   INTEGER,
    page_to     INTEGER,
    text        TEXT,
    is_current  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS topic (
    id         INTEGER PRIMARY KEY,
    subject_id INTEGER NOT NULL REFERENCES subject(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    chapter_id INTEGER REFERENCES chapter(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS event (
    id         INTEGER PRIMARY KEY,
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    type       TEXT NOT NULL,
    payload    TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id             INTEGER PRIMARY KEY,
    provider       TEXT NOT NULL,
    model          TEXT NOT NULL,
    tokens_in      INTEGER NOT NULL DEFAULT 0,
    tokens_out     INTEGER NOT NULL DEFAULT 0,
    cost_estimate  REAL NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subject_child ON subject(child_id);
CREATE INDEX IF NOT EXISTS idx_textbook_subject ON textbook(subject_id);
CREATE INDEX IF NOT EXISTS idx_chapter_textbook ON chapter(textbook_id);
CREATE INDEX IF NOT EXISTS idx_event_child_created ON event(child_id, created_at);

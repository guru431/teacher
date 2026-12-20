-- Тьютор, практика и прогресс: то, ради чего затевался сервис.
--
-- Разбор идёт лестницей подсказок с фиксированными ступенями, а не свободной
-- репликой модели, поэтому у сессии есть состояние (`stage`), а у каждой
-- реплики — вердикт стража (`guard_verdict`). Ответ задачи хранится отдельно
-- от диалога (`task.answer`) и в контекст модели не попадает: то, чего в
-- контексте нет, оттуда и не утечёт.

CREATE TABLE IF NOT EXISTS task (
    id         INTEGER PRIMARY KEY,
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    subject_id INTEGER REFERENCES subject(id) ON DELETE SET NULL,
    chapter_id INTEGER REFERENCES chapter(id) ON DELETE SET NULL,
    source     TEXT NOT NULL DEFAULT 'text' CHECK (source IN ('text', 'photo', 'voice')),
    text       TEXT NOT NULL,
    image_path TEXT,
    -- Что считается верным. Заполняет solver или родитель; ребёнку не
    -- показывается никогда, в подсказки не подставляется.
    answer     TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session (
    id         INTEGER PRIMARY KEY,
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    task_id    INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    -- Ступень лестницы: 1 пересказ условия, 2 правило, 3 похожий пример,
    -- 4 выбор первого шага, 5 проверка своего результата.
    stage      INTEGER NOT NULL DEFAULT 1 CHECK (stage BETWEEN 1 AND 5),
    started_at TEXT NOT NULL,
    ended_at   TEXT,
    outcome    TEXT CHECK (outcome IS NULL
                           OR outcome IN ('solved', 'gave_up', 'abandoned')),
    -- Ребёнок нажал «непонятно» — родителю видно, где буксует.
    confusions INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS message (
    id            INTEGER PRIMARY KEY,
    session_id    INTEGER NOT NULL REFERENCES session(id) ON DELETE CASCADE,
    role          TEXT NOT NULL CHECK (role IN ('child', 'helper', 'system')),
    content       TEXT NOT NULL,
    -- `clean` — страж пропустил, `redacted` — реплика заменена, `error` — модель
    -- не ответила. Нужен родителю: доля утечек считается по этому полю.
    guard_verdict TEXT NOT NULL DEFAULT 'clean'
                  CHECK (guard_verdict IN ('clean', 'redacted', 'error')),
    stage         INTEGER,
    model         TEXT,
    tokens        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);

-- Похожие задания на закрепление: те же правила, другие числа.
CREATE TABLE IF NOT EXISTS practice_item (
    id         INTEGER PRIMARY KEY,
    task_id    INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    statement  TEXT NOT NULL,
    answer     TEXT NOT NULL,
    difficulty INTEGER NOT NULL DEFAULT 1 CHECK (difficulty BETWEEN 1 AND 3),
    given      TEXT,
    correct    INTEGER,
    created_at TEXT NOT NULL
);

-- Тема живёт в `topic`, а мастерство — здесь. Одна строка на пару, поэтому
-- первичный ключ составной: две записи «шатко» и «понято» разом бессмысленны.
CREATE TABLE IF NOT EXISTS mastery (
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    topic_id   INTEGER NOT NULL REFERENCES topic(id) ON DELETE CASCADE,
    level      TEXT NOT NULL DEFAULT 'unknown'
               CHECK (level IN ('unknown', 'shaky', 'known')),
    -- Когда показать снова. Интервальное повторение: ошибка приближает дату,
    -- успех отодвигает; обнуления прогресса нет.
    due_date   TEXT,
    streak     INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (child_id, topic_id)
);

CREATE TABLE IF NOT EXISTS quiz (
    id         INTEGER PRIMARY KEY,
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    subject_id INTEGER REFERENCES subject(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS quiz_item (
    id        INTEGER PRIMARY KEY,
    quiz_id   INTEGER NOT NULL REFERENCES quiz(id) ON DELETE CASCADE,
    topic_id  INTEGER REFERENCES topic(id) ON DELETE SET NULL,
    statement TEXT NOT NULL,
    answer    TEXT NOT NULL,
    given     TEXT,
    correct   INTEGER
);

-- Домашние задания: раздел 8 спецификации. Ссылка на разбор появляется, когда
-- ребёнок открывает по заданию диалог с помощником.
CREATE TABLE IF NOT EXISTS homework (
    id         INTEGER PRIMARY KEY,
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    subject_id INTEGER NOT NULL REFERENCES subject(id) ON DELETE CASCADE,
    due_date   TEXT NOT NULL,
    text       TEXT NOT NULL,
    image_path TEXT,
    status     TEXT NOT NULL DEFAULT 'open'
               CHECK (status IN ('open', 'done')),
    task_id    INTEGER REFERENCES task(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    CHECK (due_date LIKE '____-__-__')
);

CREATE INDEX IF NOT EXISTS idx_task_child ON task(child_id, created_at);
CREATE INDEX IF NOT EXISTS idx_session_child ON session(child_id, started_at);
CREATE INDEX IF NOT EXISTS idx_message_session ON message(session_id, id);
CREATE INDEX IF NOT EXISTS idx_practice_task ON practice_item(task_id);
CREATE INDEX IF NOT EXISTS idx_mastery_due ON mastery(child_id, due_date);
CREATE INDEX IF NOT EXISTS idx_homework_child ON homework(child_id, due_date, status);
CREATE INDEX IF NOT EXISTS idx_quiz_child ON quiz(child_id, created_at);

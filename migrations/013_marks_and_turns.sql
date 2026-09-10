-- Метки на уроке, реплика родителя в разборе и счётчик попыток в практике.
--
-- Три мелких изменения одной миграцией: каждое само по себе — одна колонка или
-- одна таблица, а отдельный файл на строку делает историю схемы нечитаемой.

-- 1. Попытки по похожему заданию. Сверка ответа мгновенная и бесплатная, и без
--    счётчика очки за практику набирались перебором, а не решением.
ALTER TABLE practice_item ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;

-- 2. Реплика родителя в разборе. «Я совсем застрял — позвать взрослого» до сих
--    пор было тупиком с надписью: разбор закрывался, продолжить его не мог
--    никто. Теперь взрослый пишет в тот же разбор от своего имени, и разбор
--    открывается снова — «застрял» становится приостановкой, а не концом.
--
--    CHECK к существующей колонке SQLite добавить не умеет, поэтому таблица
--    пересобирается. На `message` не ссылается никто, так что порядок обычный:
--    новая таблица, перенос строк, снос старой, переименование.
CREATE TABLE message_new (
    id            INTEGER PRIMARY KEY,
    session_id    INTEGER NOT NULL REFERENCES session(id) ON DELETE CASCADE,
    role          TEXT NOT NULL CHECK (role IN ('child', 'helper', 'system', 'parent')),
    content       TEXT NOT NULL,
    guard_verdict TEXT NOT NULL DEFAULT 'clean'
                  CHECK (guard_verdict IN ('clean', 'redacted', 'error')),
    stage         INTEGER,
    model         TEXT,
    tokens        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);

INSERT INTO message_new (id, session_id, role, content, guard_verdict, stage, model,
                         tokens, created_at)
    SELECT id, session_id, role, content, guard_verdict, stage, model, tokens, created_at
    FROM message;

DROP TABLE message;
ALTER TABLE message_new RENAME TO message;
CREATE INDEX IF NOT EXISTS idx_message_session ON message(session_id, id);

-- 3. Разовая метка на уроке: «контрольная», «принести альбом».
--    `schedule_slot.note` висит на всех неделях сразу, а `schedule_override`
--    умеет только отменить, перенести и добавить — разовое «в этот день
--    контрольная» не выражалось ничем, кроме отмены с заметкой, что неправда.
--    Отдельная таблица, а не четвёртое действие замены: меток на одном уроке
--    может быть больше одной, а замена на урок ровно одна (уникальный индекс).
CREATE TABLE IF NOT EXISTS lesson_mark (
    id         INTEGER PRIMARY KEY,
    child_id   INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    date       TEXT NOT NULL,
    -- Метка без урока — про весь день: «принести форму», «медосмотр».
    slot_id    INTEGER REFERENCES schedule_slot(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('test', 'bring', 'note')),
    text       TEXT,
    created_at TEXT NOT NULL,
    CHECK (date LIKE '____-__-__')
);

CREATE INDEX IF NOT EXISTS idx_lesson_mark_day ON lesson_mark(child_id, date);

-- Расписание уроков: период действия, сетка «день × урок», разовые замены.
--
-- Почему периодами, а не одной сеткой на год: у переноса нет ни нового дня, ни
-- времени, если хранить только «дата + действие», а постоянное расписание без
-- срока действия нельзя заменить новым полугодием, не потеряв старое.
-- Обоснование целиком — раздел 7 спецификации.

CREATE TABLE IF NOT EXISTS schedule_period (
    id                 INTEGER PRIMARY KEY,
    child_id           INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    name               TEXT NOT NULL,
    date_from          TEXT NOT NULL,
    date_to            TEXT NOT NULL,
    -- Понедельник недели, которая считается нечётной. Школьная «первая неделя»
    -- не обязана совпадать с ISO-неделей, поэтому у чётности своя точка отсчёта.
    parity_anchor_date TEXT NOT NULL,
    CHECK (date_from <= date_to),
    -- Формат дат держит Python (`clean_date`), здесь — грубая отсечка мусора:
    -- функции date() в CHECK нет, она недетерминированная.
    CHECK (date_from LIKE '____-__-__'),
    CHECK (date_to LIKE '____-__-__'),
    CHECK (parity_anchor_date LIKE '____-__-__')
);

CREATE TABLE IF NOT EXISTS schedule_slot (
    id          INTEGER PRIMARY KEY,
    period_id   INTEGER NOT NULL REFERENCES schedule_period(id) ON DELETE CASCADE,
    -- 1 — понедельник, как isoweekday(): порядок дней не должен зависеть от
    -- того, где считается неделя, а 0-based день путается с номером урока.
    weekday     INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
    -- Нулевой урок существует, двенадцатого не бывает даже с факультативами.
    lesson_no   INTEGER NOT NULL CHECK (lesson_no BETWEEN 0 AND 12),
    -- NOT NULL: строка расписания без предмета не связывается ни с учебником,
    -- ни с домашним заданием — это просто подпись. Внешкольное занятие
    -- заводится предметом, оно занимает время ребёнка ровно так же.
    subject_id  INTEGER NOT NULL REFERENCES subject(id) ON DELETE CASCADE,
    -- Учитель слота перекрывает учителя предмета: деление класса на группы.
    teacher_id  INTEGER REFERENCES teacher(id) ON DELETE SET NULL,
    time_from   TEXT,
    time_to     TEXT,
    week_parity TEXT NOT NULL DEFAULT 'every'
                CHECK (week_parity IN ('every', 'odd', 'even')),
    room        TEXT,
    note        TEXT,
    CHECK (time_from IS NULL OR time_from LIKE '__:__'),
    CHECK (time_to IS NULL OR time_to LIKE '__:__')
);

-- Одна клетка сетки — один урок. Пару «every против odd» этот индекс не ловит
-- (значения разные), её проверяет store: выразить «пересекается по чётности»
-- уникальным индексом нечем.
CREATE UNIQUE INDEX IF NOT EXISTS idx_slot_cell
    ON schedule_slot(period_id, weekday, lesson_no, week_parity);

CREATE TABLE IF NOT EXISTS schedule_override (
    id             INTEGER PRIMARY KEY,
    child_id       INTEGER NOT NULL REFERENCES child(id) ON DELETE CASCADE,
    -- День, В КОТОРОМ урок отменён, перенесён или добавлен. Куда перенесли —
    -- это new_date; одно поле `date` на оба смысла было двусмысленным.
    date           TEXT NOT NULL,
    slot_id        INTEGER REFERENCES schedule_slot(id) ON DELETE CASCADE,
    action         TEXT NOT NULL CHECK (action IN ('cancelled', 'moved', 'added')),
    new_date       TEXT,
    new_lesson_no  INTEGER CHECK (new_lesson_no IS NULL OR new_lesson_no BETWEEN 0 AND 12),
    new_time_from  TEXT,
    new_time_to    TEXT,
    new_subject_id INTEGER REFERENCES subject(id) ON DELETE CASCADE,
    new_teacher_id INTEGER REFERENCES teacher(id) ON DELETE SET NULL,
    new_room       TEXT,
    note           TEXT,
    -- Добавленного урока в сетке нет — ссылаться не на что; у отмены и
    -- переноса ссылка на исходный слот обязательна, иначе непонятно, что
    -- именно отменили.
    CHECK ((action = 'added') = (slot_id IS NULL)),
    CHECK (action <> 'added'
           OR (new_subject_id IS NOT NULL AND new_lesson_no IS NOT NULL)),
    CHECK (date LIKE '____-__-__'),
    CHECK (new_date IS NULL OR new_date LIKE '____-__-__')
);

-- Один слот в один день правится один раз: две отмены одного урока — это
-- ошибка ввода, а не два события.
CREATE UNIQUE INDEX IF NOT EXISTS idx_override_slot_date
    ON schedule_override(slot_id, date) WHERE slot_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_period_child ON schedule_period(child_id, date_from);
CREATE INDEX IF NOT EXISTS idx_slot_period ON schedule_slot(period_id, weekday);
CREATE INDEX IF NOT EXISTS idx_override_child_date ON schedule_override(child_id, date);
CREATE INDEX IF NOT EXISTS idx_override_new_date ON schedule_override(child_id, new_date);

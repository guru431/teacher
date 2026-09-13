-- Разбор находок аудита 2026-09-13: состояния, которых схеме не хватало.
--
-- Несколько колонок описаны CHECK'ом с закрытым списком значений, и добавить в
-- него значение обычным ALTER нельзя. Рушить и пересобирать таблицу тоже
-- нельзя: `DROP TABLE textbook` при включённых внешних ключах каскадом унесёт
-- все главы. Поэтому приём другой — новая колонка с нужным списком, перенос
-- значений, `DROP COLUMN` старой (её CHECK уходит вместе с ней) и
-- переименование. Обе операции есть в SQLite с 3.35, на хосте 3.50.

-- 1. Разбор книги бывает частичным. Прежде `recognise` ставил `done` даже
--    тогда, когда ни одна страница не прочиталась: пустая глава «Весь учебник»
--    объявлялась готовой книгой. Теперь состояний пять, а покрытие хранится
--    числом — «прочитано 40 страниц из 170» проверяемо, а «готово» нет.
ALTER TABLE textbook ADD COLUMN parse_state TEXT NOT NULL DEFAULT 'none'
    CHECK (parse_state IN ('none', 'pending', 'done', 'partial', 'failed'));
UPDATE textbook SET parse_state = parse_status;
ALTER TABLE textbook DROP COLUMN parse_status;
ALTER TABLE textbook RENAME COLUMN parse_state TO parse_status;
ALTER TABLE textbook ADD COLUMN pages_read INTEGER;

-- 2. Отменённое учителем задание — не «выполнено» и не «висит»: третий исход.
--    Индекс по `status` снимается на время подмены: SQLite отказывается
--    удалять колонку, на которую ссылается индекс, и проверяет это уже после
--    удаления — сообщением про несуществующую колонку.
DROP INDEX IF EXISTS idx_homework_child;
ALTER TABLE homework ADD COLUMN state TEXT NOT NULL DEFAULT 'open'
    CHECK (state IN ('open', 'done', 'cancelled'));
UPDATE homework SET state = status;
ALTER TABLE homework DROP COLUMN status;
ALTER TABLE homework RENAME COLUMN state TO status;
CREATE INDEX idx_homework_child ON homework(child_id, due_date, status);

-- 3. Откуда взялся исход разбора. «Я решил сам» и проверенный ответ писались
--    одним и тем же `outcome = 'solved'` и одинаково попадали в очки, серию и
--    семейную цель: самоотчёт выдавался за измеренное обучение.
ALTER TABLE session ADD COLUMN outcome_source TEXT
    CHECK (outcome_source IS NULL
           OR outcome_source IN ('checked', 'self_report', 'parent'));
UPDATE session SET outcome_source = 'self_report' WHERE outcome IS NOT NULL;

-- 4. Ответ взрослого в разборе: когда написан и когда ребёнок его увидел.
--    Без этого ответ, написанный после того как ребёнок закрыл вкладку,
--    обнаруживался только случайным открытием истории.
ALTER TABLE session ADD COLUMN parent_reply_at TEXT;
ALTER TABLE session ADD COLUMN parent_reply_seen_at TEXT;

-- 5. Когда ответили на задание и на вопрос теста. Серия учебных дней считалась
--    по датам НАЧАЛА разборов: пустой открытый разбор давал день активности, а
--    вечер, проведённый за тестами, не давал.
ALTER TABLE practice_item ADD COLUMN answered_at TEXT;
ALTER TABLE quiz_item ADD COLUMN answered_at TEXT;

-- 5a. Разбор конкретного похожего задания. Экран предлагал «разбери это
--     задание с помощником», но перехода не было: открытый диалог относится к
--     исходной задаче, а ребёнок застрял на другом примере — и перепечатывать
--     его условие значило терять связь с практикой и добавлять ошибки ввода.
ALTER TABLE practice_item ADD COLUMN discussion_task_id INTEGER
    REFERENCES task(id) ON DELETE SET NULL;

-- 6. Тест составляется по одной главе, а не по строке из склеенных названий:
--    результаты второй главы записывались в первую.
ALTER TABLE quiz ADD COLUMN chapter_id INTEGER REFERENCES chapter(id) ON DELETE SET NULL;

-- 7. Задача до подтверждения условия — черновик. Состояние явное по двум
--    причинам: закрытая вкладка после распознавания больше не теряет работу
--    модели, а два одновременных «начать» превращаются в один разбор —
--    переход draft → ready атомарен.
ALTER TABLE task ADD COLUMN status TEXT NOT NULL DEFAULT 'ready'
    CHECK (status IN ('draft', 'ready'));

-- 8. Каникулы — это заявленный период, а не отсутствие данных. Прежде день без
--    периода прямо назывался каникулами, и при первичной настройке или забытом
--    новом полугодии ребёнок читал «Каникулы» в обычный учебный день. Различить
--    две ситуации было нечем: в модели они выглядели одинаково.
ALTER TABLE schedule_period ADD COLUMN kind TEXT NOT NULL DEFAULT 'study'
    CHECK (kind IN ('study', 'holiday'));

-- 9. Файлы, которые не удалось стереть вместе с записью. Строки удаляются
--    транзакцией, файлы — после неё, и `OSError` (права, отвалившаяся шара)
--    прежде только писался в журнал: строк, из которых путь можно узнать
--    снова, уже не было, и файл оставался на шаре навсегда. Задание пишется в
--    той же транзакции, что удаляет данные, и снимается только после успеха.
CREATE TABLE IF NOT EXISTS pending_file_delete (
    id         INTEGER PRIMARY KEY,
    path       TEXT NOT NULL UNIQUE,
    attempts   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_try_at TEXT
);

-- Инварианты, которые обещает продукт, но не закрепляла схема.
-- 001 не редактируется: она уже применена на живой базе.

-- «У каждого свой логин»: одному ребёнку — ровно одна учётная запись.
-- Частичный индекс, потому что у родителя child_id пуст, а NULL в SQLite
-- не равен NULL, и обычный UNIQUE родителей бы не тронул, зато скрыл бы намерение.
CREATE UNIQUE INDEX IF NOT EXISTS uq_account_child
    ON account(child_id) WHERE child_id IS NOT NULL;

-- Одна текущая глава на учебник. Раньше это держалось только на порядке
-- операторов внутри set_current_chapter().
CREATE UNIQUE INDEX IF NOT EXISTS uq_chapter_current
    ON chapter(textbook_id) WHERE is_current = 1;

-- Флаги — только 0 или 1. CHECK в существующую таблицу SQLite добавить не
-- умеет: пришлось бы пересобирать таблицу с самоссылающимся внешним ключом и
-- ссылками из topic. Триггер даёт то же ограничение той же ценой ошибки
-- (IntegrityError), но не трогает данные.
CREATE TRIGGER IF NOT EXISTS chapter_is_current_boolean_insert
BEFORE INSERT ON chapter WHEN NEW.is_current NOT IN (0, 1)
BEGIN SELECT RAISE(ABORT, 'chapter.is_current: допустимы только 0 и 1'); END;

CREATE TRIGGER IF NOT EXISTS chapter_is_current_boolean_update
BEFORE UPDATE OF is_current ON chapter WHEN NEW.is_current NOT IN (0, 1)
BEGIN SELECT RAISE(ABORT, 'chapter.is_current: допустимы только 0 и 1'); END;

CREATE TRIGGER IF NOT EXISTS child_tts_boolean_insert
BEFORE INSERT ON child WHEN NEW.tts_enabled NOT IN (0, 1)
BEGIN SELECT RAISE(ABORT, 'child.tts_enabled: допустимы только 0 и 1'); END;

CREATE TRIGGER IF NOT EXISTS child_tts_boolean_update
BEFORE UPDATE OF tts_enabled ON child WHEN NEW.tts_enabled NOT IN (0, 1)
BEGIN SELECT RAISE(ABORT, 'child.tts_enabled: допустимы только 0 и 1'); END;

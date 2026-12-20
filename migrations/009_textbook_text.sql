-- Полнотекстовый поиск по учебникам и хранение исходного файла.
--
-- FTS5 вместо эмбеддингов: ребёнок работает в отмеченной главе, её текст
-- кладётся в контекст целиком, а поиск «где это объясняется» закрывает
-- полнотекстовый индекс — без отдельного сервиса и без векторной базы
-- (раздел 3 спецификации).

ALTER TABLE textbook ADD COLUMN isbn TEXT;
ALTER TABLE textbook ADD COLUMN page_count INTEGER;

-- Внешнее содержимое: индекс не хранит текст второй раз, а ссылается на
-- `chapter.text` по rowid. Без этого база с девятью учебниками распухла бы
-- вдвое на ровном месте.
CREATE VIRTUAL TABLE IF NOT EXISTS chapter_fts USING fts5(
    title,
    text,
    content='chapter',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

-- Индекс живёт триггерами: пересобирать его руками означало бы, что после
-- любой правки главы поиск отвечает про вчерашний текст.
CREATE TRIGGER IF NOT EXISTS chapter_fts_insert AFTER INSERT ON chapter BEGIN
    INSERT INTO chapter_fts (rowid, title, text) VALUES (new.id, new.title, new.text);
END;

CREATE TRIGGER IF NOT EXISTS chapter_fts_delete AFTER DELETE ON chapter BEGIN
    INSERT INTO chapter_fts (chapter_fts, rowid, title, text)
    VALUES ('delete', old.id, old.title, old.text);
END;

CREATE TRIGGER IF NOT EXISTS chapter_fts_update AFTER UPDATE ON chapter BEGIN
    INSERT INTO chapter_fts (chapter_fts, rowid, title, text)
    VALUES ('delete', old.id, old.title, old.text);
    INSERT INTO chapter_fts (rowid, title, text) VALUES (new.id, new.title, new.text);
END;

-- Уже заведённые главы в индекс не попали бы: триггеры срабатывают только на
-- новые строки.
INSERT INTO chapter_fts (rowid, title, text) SELECT id, title, text FROM chapter;

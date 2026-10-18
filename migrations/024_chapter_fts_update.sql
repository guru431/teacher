-- Индекс главы переписывается только при правке того, что в нём лежит.
--
-- Триггер из 009 срабатывал на UPDATE любой колонки `chapter`. Самая частая
-- правка главы — `is_current` (`set_current_chapter` снимает отметку со всего
-- учебника и ставит одной главе), и каждое открытие главы удаляло и заново
-- вставляло в FTS текст всех глав книги, хотя ни названия, ни текста никто не
-- трогал.

DROP TRIGGER IF EXISTS chapter_fts_update;

CREATE TRIGGER chapter_fts_update AFTER UPDATE OF title, text ON chapter BEGIN
    INSERT INTO chapter_fts (chapter_fts, rowid, title, text)
    VALUES ('delete', old.id, old.title, old.text);
    INSERT INTO chapter_fts (rowid, title, text) VALUES (new.id, new.title, new.text);
END;

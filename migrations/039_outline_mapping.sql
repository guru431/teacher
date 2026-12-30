-- Ссылка на выбранную главу меняется до подтверждения. Снимок прежней главы
-- остаётся источником закладки, текущей отметки, планов и тем.
ALTER TABLE edition_chapter_snapshot ADD COLUMN mapped_chapter_id INTEGER
    REFERENCES chapter(id) ON DELETE SET NULL;

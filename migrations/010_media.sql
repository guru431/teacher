-- Фотографии и голос: сроки хранения и следы оригиналов.
--
-- Мультимодальный ввод включается ТОЛЬКО в локальном режиме: снимок уходит в
-- Ollama на файловый сервер, запись — в Whisper там же, то есть остаётся в домашней
-- сети. Чек-лист docs/data-lifecycle.md называется «до первой фотографии в
-- облако»; облачный путь по-прежнему закрыт, и включать его без согласия
-- родителя и проверки политики провайдера нельзя.

-- Одна строка на семью: срок хранения — настройка родителя, а не намерение.
CREATE TABLE IF NOT EXISTS retention (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    media_days     INTEGER NOT NULL DEFAULT 90 CHECK (media_days BETWEEN 1 AND 3650),
    -- По умолчанию оригинал снимка удаляется сразу после распознавания.
    -- Хранить дольше — отдельный осознанный выбор.
    keep_originals INTEGER NOT NULL DEFAULT 0 CHECK (keep_originals IN (0, 1)),
    updated_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT OR IGNORE INTO retention (id) VALUES (1);

-- Признак «оригинал оставлен намеренно»: без него уборка не отличает снимок,
-- который родитель попросил сохранить, от того, что просто не успели удалить.
ALTER TABLE task ADD COLUMN original_kept INTEGER NOT NULL DEFAULT 0;

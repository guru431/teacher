-- Вложения задачи: несколько файлов разом и разных видов.
--
-- Раньше у задачи был один `image_path` — ровно один снимок. Но задача
-- приходит и страницей учебника, и фотографией тетради, и присланным в чате
-- PDF, и всё это про одну задачу: одно поле заставляло выбирать, что из
-- этого «настоящее».
--
-- Текст каждого вложения распознаётся при загрузке и хранится здесь: сам файл
-- по умолчанию удаляется сразу (docs/data-lifecycle.md), а разбор идёт по
-- тексту, и он должен пережить удаление оригинала.

CREATE TABLE IF NOT EXISTS attachment (
    id         INTEGER PRIMARY KEY,
    task_id    INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('image', 'audio', 'document')),
    -- Имя, которое видел ребёнок. Показывается на экране; в путь не идёт —
    -- путь строится из случайного имени, потому что присланное приходит от
    -- браузера и может содержать «../».
    filename   TEXT NOT NULL,
    path       TEXT,
    text       TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attachment_task ON attachment(task_id);

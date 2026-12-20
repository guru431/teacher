-- Сборник тестов — третий вид книги: `kind = 'tests'`.
--
-- Владелец: «надо добавить также тесты ко всем предметам», с примером —
-- «Тесты по математике. 5 класс. К учебнику Виленкина Н.Я. - Рудницкая В.Н.».
-- Это не тетрадь: тетрадь ведут по ходу темы, сборник тестов проверяет её в
-- конце, и на экране их надо различать. Всё остальное у них общее с учебником
-- — файл, разбор, поиск, каскады, выгрузка, — поэтому снова колонка, а не
-- своя таблица.
--
-- `CHECK (kind IN (...))` менять нечем: SQLite не умеет ни добавлять, ни
-- ослаблять ограничение существующей колонки, поэтому таблица пересобирается
-- по официальному рецепту. Ключевое в нём — выключить внешние ключи, и
-- выключить их МОЖНО ТОЛЬКО ВНЕ ТРАНЗАКЦИИ: внутри `PRAGMA foreign_keys`
-- молча ничего не делает. Отсюда первый `COMMIT` — он закрывает транзакцию,
-- которую открывает `migrate()`, а последний `BEGIN` открывает новую, чтобы
-- дописанная им запись в `schema_migrations` и его `COMMIT` встали на место.
--
-- Без этого DROP TABLE выполнил бы неявный DELETE по старой таблице и увёл
-- бы за собой каскады: проверено на модели — все главы книг исчезают, а
-- `task.book_id` обнуляется. Копия базы перед миграцией делается сама.

COMMIT;
PRAGMA foreign_keys = OFF;
BEGIN;

CREATE TABLE textbook_new (
    id           INTEGER PRIMARY KEY,
    subject_id   INTEGER NOT NULL REFERENCES subject(id) ON DELETE CASCADE,
    title        TEXT NOT NULL,
    authors      TEXT,
    edition      TEXT,
    year         INTEGER,
    source       TEXT,
    file_path    TEXT,
    isbn         TEXT,
    page_count   INTEGER,
    kind         TEXT NOT NULL DEFAULT 'textbook'
                 CHECK (kind IN ('textbook', 'workbook', 'tests')),
    parse_status TEXT NOT NULL DEFAULT 'none'
                 CHECK (parse_status IN ('none', 'pending', 'done', 'partial', 'failed')),
    pages_read   INTEGER
);

INSERT INTO textbook_new (
    id, subject_id, title, authors, edition, year, source, file_path,
    isbn, page_count, kind, parse_status, pages_read
)
SELECT id, subject_id, title, authors, edition, year, source, file_path,
       isbn, page_count, kind, parse_status, pages_read
FROM textbook;

DROP TABLE textbook;
ALTER TABLE textbook_new RENAME TO textbook;

-- Индекс жил на старой таблице и ушёл вместе с ней.
CREATE INDEX IF NOT EXISTS idx_textbook_subject ON textbook(subject_id);

COMMIT;
PRAGMA foreign_keys = ON;
BEGIN;

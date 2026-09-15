-- Рабочие тетради: пометка задачи книгой и местом, страницы распознанной книги.
--
-- `book_id` и `place` стоят и у задачи, и у домашки: «тетрадь, с. 14 № 5»
-- записывают и там и там, и это одно и то же сведение.
--
-- ON DELETE SET NULL, как у `task.subject_id`: удалённая книга не должна
-- уносить разборы ребёнка — история важнее пометки.

ALTER TABLE task ADD COLUMN book_id INTEGER REFERENCES textbook(id) ON DELETE SET NULL;
ALTER TABLE task ADD COLUMN place TEXT;
ALTER TABLE homework ADD COLUMN book_id INTEGER REFERENCES textbook(id) ON DELETE SET NULL;
ALTER TABLE homework ADD COLUMN place TEXT;

-- Страницы распознанной книги. Одна строка на страницу, запись сразу после
-- распознавания: прежде `recognise` копил всё в памяти и сохранял в конце, и
-- остановка теряла сорок минут работы целиком.
--
-- Отсюда же берётся текст страницы по её номеру: «тетрадь, с. 14» подставляет
-- в контекст именно страницу 14, а не главу целиком.
--
-- `text` допускает NULL и пустую строку: пустая — «страница прочитана, текста
-- на ней нет», а отсутствие строки — «страница не читалась», и в следующий
-- прогон она попадёт снова.
CREATE TABLE IF NOT EXISTS book_page (
    textbook_id INTEGER NOT NULL REFERENCES textbook(id) ON DELETE CASCADE,
    number      INTEGER NOT NULL,
    text        TEXT,
    read_at     TEXT NOT NULL,
    PRIMARY KEY (textbook_id, number)
);

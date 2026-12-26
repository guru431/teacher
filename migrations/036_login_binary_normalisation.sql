-- В 004 колонка с NOCASE сравнивалась с нормализованным логином без
-- учёта регистра. Уже обновлённые базы могли сохранить «Masha» как есть.
UPDATE account
   SET login = normalise_login(login)
 WHERE login COLLATE BINARY <> normalise_login(login);

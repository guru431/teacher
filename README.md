# teacher

Семейный помощник по урокам: карточки детей с предметами, учителями, учебниками и текущей
главой; родительский раздел; у родителя и у каждого ребёнка свой логин и пароль.

Адрес: `https://example.com/teacher/`. Анонимного доступа нет — корень отвечает 403 до входа.

## Запуск локально

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip
cp .env.example .env                      # задать TEACHER_SESSION_SECRET,
                                          # TEACHER_BASE_PATH= и TEACHER_SECURE_COOKIES=0
.venv/bin/python -m pytest                # быстрый набор, бюджет 60 секунд
```

Тесты прогонять из `.venv`, а не из глобального Python: в глобальном лежат чужие
пакеты, которых на сервере не будет, и проверка перестаёт быть воспроизводимой.

Первая учётная запись заводится командой (окружение подгружается вручную — `.env` читает
systemd, а не CLI):

```bash
set -a && . ./.env && set +a
python -m app.accounts --add-parent <логин>
```

Учётные записи детей родитель заводит уже из интерфейса.

## Устройство

FastAPI на unix-сокете за Apache, SQLite без ORM, Jinja2 без сборки фронтенда. Подробности,
грабли и правила — [CLAUDE.md](CLAUDE.md); установка на сервер — [deploy/install.md](deploy/install.md);
спецификация и планы — [docs/superpowers/](docs/superpowers/).

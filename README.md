# teacher

Семейный помощник по урокам: карточки детей с предметами, учителями, учебниками и текущей
главой; родительский раздел; у родителя и у каждого ребёнка свой логин и пароль.

Адрес: `https://teacher.example.com` (прежний `https://example.com/teacher/` ведёт туда редиректом).
Анонимного доступа нет: без действительной сессии
браузер уводится на форму входа (303 на `/login`), а curl и монитор получают 403.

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

FastAPI на unix-сокете за Apache, SQLite без ORM, Jinja2 без сборки фронтенда. Правила и
грабли — [CLAUDE.md](CLAUDE.md), почему устроено так — [docs/architecture.md](docs/architecture.md);
установка на сервер — [deploy/install.md](deploy/install.md).

Что уже работает и чего ещё нет — [TZ.md](TZ.md), это единственный перечень состояний.
Спецификации и планы в [docs/superpowers/](docs/superpowers/) — исторические: они
объясняют, почему решено так, и описывают замысел на свою дату.

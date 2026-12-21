# Установка на Debian

Пример использует Python 3.13+, Apache с HTTPS и systemd. Apache подключается к FastAPI через Unix-сокет. В примере `teacher.example.com` нужно заменить своим доменом, а пути к сертификату указать для этого домена.

## Код и настройки

Поместите копию репозитория в `/opt/teacher`. Создайте системного пользователя и каталоги данных. Храните SQLite на локальном диске. Для резервных копий используйте отдельный диск или доступное сервису внешнее хранилище. В `TEACHER_BACKUP_DIR` сохраняются также копии перед миграциями. При необходимости задайте `TEACHER_BACKUP_MAX_COPIES`, чтобы ограничить число копий в дополнение к сроку хранения.

```sh
sudo adduser --system --group --no-create-home teacher
sudo install -d -m 0750 -o teacher -g www-data /var/lib/teacher /var/lib/teacher/files /var/backups/teacher
sudo install -d -m 0750 /etc/teacher
sudo install -m 0600 /opt/teacher/.env.example /etc/teacher/teacher.env
python3 -m venv /opt/teacher/.venv
/opt/teacher/.venv/bin/python -m pip install -e /opt/teacher -c /opt/teacher/deploy/constraints.txt
```

Создайте случайный постоянный `TEACHER_SESSION_SECRET` по команде из примера. В `/etc/teacher/teacher.env` задайте адрес и ключ своего шлюза, оставьте `TEACHER_BASE_PATH=` и `TEACHER_SECURE_COOKIES=1`. Проверьте маршруты локального распознавания по [описанию обработки данных](../docs/data-lifecycle.md). При повторной установке сохраните существующий файл настроек.

## Службы и первый вход

```sh
sudo install -m 0644 /opt/teacher/deploy/teacher-web.service /opt/teacher/deploy/teacher-backup.service /opt/teacher/deploy/teacher-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now teacher-web.service teacher-backup.timer
```

При старте веб-служба применяет миграции. После запуска создайте первого взрослого. Оболочка с правами root читает файл настроек и передаёт переменные процессу учётной записи сервиса.

```sh
sudo sh -c 'set -a; . /etc/teacher/teacher.env; set +a; exec runuser -u teacher -g www-data -- /opt/teacher/.venv/bin/python -m app.accounts --add-parent parent'
sudo systemctl start teacher-backup.service
```

Скопируйте `deploy/apache-vhost.conf` в `/etc/apache2/sites-available/teacher.conf`, отредактируйте домен и пути TLS. После настройки DNS и выпуска сертификата подключите сайт.

```sh
sudo a2enmod ssl proxy proxy_http headers
sudo a2ensite teacher
sudo apachectl configtest
sudo systemctl reload apache2
curl --fail https://teacher.example.com/ready
```

Откройте `https://teacher.example.com/login` со своим доменом, войдите как `parent` и создайте учётные записи учеников. Если `/ready` отвечает 503, проверьте перечисленные в ответе компоненты и журналы `teacher-web.service` и `teacher-backup.service`.

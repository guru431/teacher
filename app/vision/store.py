"""Фото и голос → текст. Всё распознаётся дома, в облако ничего не уходит.

`docs/data-lifecycle.md` запрещает мультимодальный ввод, пока не выполнены
пункты «до первой фотографии **в облако**». Здесь облака нет вовсе: снимок
читает роль `local-vision` шлюза, запись — служба диктовки; сервисы стоят на `model-host`,
все машины в домашней сети. Поэтому применимы не все
пункты чек-листа, а те, что применимы, выполнены: оригинал удаляется сразу
после распознавания, срок хранения — настройка родителя, распознанный текст
показывается до разбора, и есть экран «что хранится» с выгрузкой и удалением.

Правило, которое нельзя ослаблять молча: если однажды понадобится облачная
модель (качество, скорость), сначала выполняется остальная часть чек-листа —
согласие родителя, обрезка снимка, проверка политики провайдера. Молча оно
уже ослаблялось: с 2026-09-18 по 2026-09-29 фото шли в облачный `vision`
вместе со сканами учебника, потому что обе операции звали одну роль.
"""

import json
import logging
import mimetypes
import os
import shutil
import sqlite3
import urllib.request
import uuid
from base64 import b64encode
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from app.deletion import DeletionChanged, confirmation_stamp, record_identity
from app.errors import Invalid
from app.llm import KEY_ENV, GatewayConfigurationError, LLMUnavailable, ask, gateway_base_url

log = logging.getLogger("teacher.vision")

# Сквозной маршрут шлюза к службе диктовки на model-host (GigaAM v3 на процессоре, с
# 2026-10-13), запись из домашней сети не уходит. До этого голос шёл в Whisper (слот
# asr, `/speech/transcriptions`), но с раскладки карты v2 Whisper и gemma4 (роль
# `local-vision` — фото) на карте вместе не живут: пакет «фото + голос» ждал бы дольше
# своего бюджета. Служба диктовки карту не занимает и слот не ждёт; только русская речь.
# Право на маршрут выдано ключу teacher (the gateway access policy).
# Хост — тот же, что у ролей (`LLM_GATEWAY_URL`), а не свой литерал: шлюз один,
# и при его переезде адрес из окружения менял бы модели, а голос оставался бы
# на прежней машине.
WHISPER_TIMEOUT = 180
# Контракт OpenAI-совместимый: поле `model` шлём, служба диктовки его принимает и не читает.
WHISPER_MODEL = "whisper-1"
# Снимок с телефона — 3–8 МБ; 20 даёт запас на планшетную камеру и отсекает
# видео, случайно выбранное вместо фотографии.
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024
# HEIC здесь нет: модель его не читает, и снимок уходил к ней под видом JPEG —
# ребёнок получал «текста не видно» на исправной фотографии. Браузер с
# `accept="image/*"` (кнопка 📷) сам присылает JPEG; HEIC приходит готовым
# файлом через скрепку, и ему нужен понятный отказ, а не «файл не подходит».
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
UNREADABLE_PHOTO_SUFFIXES = {".heic", ".heif"}
AUDIO_SUFFIXES = {".ogg", ".oga", ".mp3", ".m4a", ".wav", ".webm", ".mp4", ".aac"}
DOCUMENT_SUFFIXES = {".pdf", ".txt", ".md", ".csv"}
# Столько текста берётся из документа: условие задачи — это абзац, а не
# методичка на сорок страниц, и весь файл в контекст модели класть незачем.
DOCUMENT_TEXT_MAX = 4000
# Куда что кладётся — и во временном каталоге рядом с базой, и на шаре.
_FOLDERS = {"image": "photos", "audio": "voice", "document": "docs"}
# Запрос ограничен бюджетом значительно меньше часа. Если его процесс исчез,
# ночная уборка подберёт зарегистрированный путь после этого срока.
_STAGING_LEASE = timedelta(hours=1)

READ_TASK = (
    "На фотографии — школьное задание. Перепиши текст задачи дословно, как он"
    " написан. Не решай её, не объясняй и ничего не добавляй от себя."
    " Если на снимке несколько задач, перепиши только первую."
)
# Локальная модель тратит потолок ответа и на размышления: при 400 токенах
# условие из шести строк обрывалось на середине, а ребёнок получал на
# черновике половину задачи. Замер на живом шлюзе 2026-09-29 — ~700 токенов на
# такую задачу и ~40 токенов в секунду, так что 2000 укладываются в
# `TIMEOUT_SECONDS` и для условия втрое длиннее.
PHOTO_MAX_TOKENS = 2000


@dataclass(frozen=True)
class Retention:
    media_days: int
    keep_originals: bool


def retention_of(conn: sqlite3.Connection) -> Retention:
    row = conn.execute(
        "SELECT media_days, keep_originals FROM retention WHERE id = 1"
    ).fetchone()
    if row is None:  # pragma: no cover — строку заводит миграция
        return Retention(media_days=90, keep_originals=False)
    return Retention(media_days=row["media_days"], keep_originals=bool(row["keep_originals"]))


def set_retention(
    conn: sqlite3.Connection, *, media_days: int, keep_originals: bool, moment: datetime
) -> None:
    if not 1 <= media_days <= 3650:
        raise Invalid("Срок хранения — от 1 дня до 10 лет.")
    conn.execute(
        "UPDATE retention SET media_days = ?, keep_originals = ?, updated_at = ?"
        " WHERE id = 1",
        (media_days, int(keep_originals), moment.isoformat()),
    )
    conn.commit()


def _checked_suffix(filename: str, allowed: set[str], what: str) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix not in allowed:
        raise Invalid(f"Не похоже на {what}: нужен файл {', '.join(sorted(allowed))}.")
    return suffix


def store_upload(
    data: bytes, filename: str, files_root: Path, *, kind: str,
    conn: sqlite3.Connection | None = None, moment: datetime | None = None,
) -> Path:
    """Положить присланный файл в свой каталог под собственным именем.

    Имя берётся случайное, а не присланное: браузер шлёт что угодно, включая
    `../`, а на шаре это уже выход за пределы каталога. Расширение проверяется
    по списку — оно определяет, чем файл распознавать.
    """
    allowed = {
        "image": IMAGE_SUFFIXES, "audio": AUDIO_SUFFIXES, "document": DOCUMENT_SUFFIXES
    }[kind]
    limit = {
        "image": MAX_IMAGE_BYTES, "audio": MAX_AUDIO_BYTES, "document": MAX_DOCUMENT_BYTES
    }[kind]
    what = {
        "image": "фотографию", "audio": "запись голоса", "document": "документ"
    }[kind]
    suffix = _checked_suffix(filename, allowed, what)
    if not data:
        raise Invalid(f"Пустой файл — {what} не получена.")
    if len(data) > limit:
        raise Invalid(f"Файл больше {limit // (1024 * 1024)} МБ.")

    target_dir = files_root / _FOLDERS[kind]
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{uuid.uuid4().hex}{suffix}"
    if conn is not None and moment is not None:
        _register_original(conn, target, moment)
    try:
        target.write_bytes(data)
    except OSError:
        drop_original(target, conn=conn, moment=moment)
        raise
    return target


def _register_original(conn: sqlite3.Connection, path: Path, moment: datetime) -> None:
    with conn:
        conn.execute(
            "INSERT INTO pending_file_delete (path, created_at, available_at) VALUES (?, ?, ?)",
            (str(path), moment.isoformat(), (moment + _STAGING_LEASE).isoformat()),
        )


def publish_original(conn: sqlite3.Connection, path: str | Path) -> None:
    """Снять временную регистрацию в транзакции, которая прикрепляет файл."""
    conn.execute(
        "DELETE FROM pending_file_delete WHERE path = ? AND available_at IS NOT NULL",
        (str(path),),
    )


def keep_original(
    conn: sqlite3.Connection, staged: Path, files_root: Path, kind: str, moment: datetime
) -> str | None:
    """Перенести оригинал со временного места на шару. `None` — не получилось.

    Присланный файл сначала ложится на локальный диск рядом с базой и там же
    распознаётся: при `keep_originals = 0` (по умолчанию) он живёт секунды, и
    писать его на CIFS только затем, чтобы через мгновение удалить, — это две
    сетевые операции впустую в запросном пути ребёнка.

    Перенос идёт через `with_deadline`: недоступная шара умеет висеть
    бесконечно, а это запросный путь, а не ночная уборка. Не успели — оригинал
    считается неудержанным, вложение остаётся с распознанным текстом.

    Дедлайн прекращает ОЖИДАНИЕ, но не работу потока, и в этом была дыра: поток,
    уже начавший копирование, заканчивал его позже и оставлял на шаре файл, чей
    путь не попадал ни во вложение, ни в очередь стирания, — уборка ходит по
    строкам и такого файла не видит никогда. Поэтому целевой путь назначается
    ДО переноса, а на просроченном ожидании обе точки, где файл может оказаться,
    уходят в очередь.

    Одной записи в очередь мало: первая же уборка не находила ещё не созданный
    файл, считала задание выполненным и снимала его, после чего поток спокойно
    дописывал оригинал. Поэтому отсутствие файла закрывает задание не сразу —
    см. `FILE_MAY_APPEAR` в `app/deletion.py`.
    """
    from app.deletion import _remember_to_erase, erase_pending
    from app.health import with_deadline

    target_dir = files_root / _FOLDERS[kind]
    target = target_dir / staged.name
    _register_original(conn, target, moment)

    def move() -> str:
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged), target)
        return str(target)

    kept = with_deadline("keep-original", move, None)
    if kept is None:
        log.warning("оригинал не удалось перенести на шару, файл ставится в очередь")
        with conn:
            _remember_to_erase(conn, [str(target), str(staged)], moment)
        erase_pending(conn, moment)
    else:
        with conn:
            publish_original(conn, staged)
    return kept


def read_task_from_photo(
    conn: sqlite3.Connection, path: Path, *, timeout: float | None = None
) -> str:
    """Текст задачи со снимка. Модель локальная — снимок не покидает дом.

    Роль `photo`, а не `vision`: за `vision` стоит облако, которым читаются
    сканы изданных учебников, — см. `ROLES` в app/llm.py.

    `timeout` — остаток бюджета пакета вложений: несколько снимков подряд
    ждали каждый своё, и сумма выходила за время, отпущенное запросу.
    """
    encoded = b64encode(path.read_bytes()).decode()
    try:
        reply = ask(
            conn,
            "photo",
            [{"role": "user", "content": READ_TASK}],
            images=[encoded],
            temperature=0.1,
            max_tokens=PHOTO_MAX_TOKENS,
            timeout=timeout,
        )
    except LLMUnavailable as error:
        raise Invalid(
            "Не получилось прочитать фотографию — попробуйте снять ближе или"
            " напечатать задачу текстом."
        ) from error

    text = reply.text.strip()
    if len(text) < 5:
        raise Invalid("На фотографии не видно текста задачи. Попробуйте снять ближе.")
    return text


def transcribe(path: Path, *, timeout: float | None = None) -> str:
    """Голос → текст через службу диктовки на model-host. Наружу запись не уходит.

    Ответ читается как JSON: у whisper-совместимого API поле `text`. Сетевые
    ошибки переводятся в понятную фразу — «модель не ответила» ребёнку ничего
    не объясняет.

    `timeout` — остаток бюджета пакета вложений; свой предел он только
    опускает. Две записи по 179 секунд укладывались в проверку «осталось ли
    время» и давали 358 — больше, чем держит Apache.
    """
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        log.error("служба диктовки: %s не задан", KEY_ENV)
        raise Invalid("Служба диктовки не настроена. Пока напечатайте задачу текстом.")
    try:
        gateway = urlsplit(gateway_base_url())
    except GatewayConfigurationError as error:
        log.error("служба диктовки: %s", error)
        raise Invalid("Служба диктовки не настроена. Пока напечатайте задачу текстом.") from error
    url = gateway._replace(path="/speech/lite/transcriptions").geturl()
    boundary = uuid.uuid4().hex
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    parts = [
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'.encode(),
        f"Content-Type: {mime}\r\n\r\n".encode(),
        path.read_bytes(),
        b"\r\n",
    ]
    # `model` обязательно, иначе сервис отвечает 422 и запрос выглядит как
    # сетевая ошибка (проверено на живом 2026-09-07). `language` подсказывает
    # русский: без него на короткой фразе распознавание уходит в другой язык.
    for name, value in (("model", WHISPER_MODEL), ("language", "ru")):
        parts += [
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode(),
        ]
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {key}",
        },
    )
    waiting = WHISPER_TIMEOUT if timeout is None else min(WHISPER_TIMEOUT, timeout)
    unreadable = (
        "Не получилось разобрать запись — попробуйте ещё раз или напечатайте"
        " задачу текстом."
    )
    try:
        with urllib.request.urlopen(request, timeout=waiting) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, HTTPException, ValueError) as error:
        log.warning("служба диктовки не ответила (%s)", type(error).__name__)
        raise Invalid(unreadable) from error

    # Валидный JSON — ещё не ответ службы: заглушка прокси или сменившийся
    # контракт дают массив или строку, и `payload.get` падал мимо перехвата —
    # ребёнок видел 500 вместо этой фразы.
    if not isinstance(payload, dict) or not isinstance(payload.get("text") or "", str):
        log.warning("служба диктовки ответила не текстом (%s)", type(payload).__name__)
        raise Invalid(unreadable)

    text = (payload.get("text") or "").strip()
    if not text:
        raise Invalid("В записи не слышно речи. Попробуйте продиктовать ещё раз.")
    return text


def kind_of(filename: str) -> str:
    """К какому виду отнести присланный файл — по расширению.

    Вид определяет, чем распознавать: снимок читает модель, запись —
    службы диктовки, документ разбирается без модели.
    """
    suffix = Path(filename or "").suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in AUDIO_SUFFIXES:
        return "audio"
    if suffix in DOCUMENT_SUFFIXES:
        return "document"
    if suffix in UNREADABLE_PHOTO_SUFFIXES:
        raise Invalid(
            f"Снимок «{filename}» в формате HEIC помощник прочитать не может."
            " Пришлите его как JPEG или PNG — или сфотографируйте задачу кнопкой 📷:"
            " она сохраняет снимок в JPEG."
        )
    raise Invalid(
        f"Файл «{filename}» не подходит. Можно фотографию, запись голоса,"
        " PDF или текстовый файл."
    )


def read_document(path: Path) -> str:
    """Текст из PDF или текстового файла. Без модели: она тут не нужна.

    PDF без текстового слоя — скан; распознавать его постранично моделью
    дорого и в этой подсистеме не делается, поэтому такой файл честно
    отвергается, а не превращается в пустое вложение.
    """
    if path.suffix.lower() == ".pdf":
        from app.textbooks.pdf import read_pages

        try:
            text = "\n".join(read_pages(path)).strip()
        except Exception as error:
            # Присланный файл может быть чем угодно, включая обрезанный на
            # половине PDF: разборщик роняет своё исключение, а ребёнку это
            # выглядело бы пятисоткой вместо «файл не читается».
            log.warning("не разобрался файл %s (%s)", path.suffix, type(error).__name__)
            raise Invalid(
                f"Файл «{path.name}» не читается — попробуйте другой или"
                " сфотографируйте нужную страницу."
            ) from None
        if len(text) < 20:
            raise Invalid(
                f"В файле «{path.name}» нет текста — похоже, это скан."
                " Сфотографируйте нужную страницу, её я прочитаю."
            )
    else:
        # Кодировка присланного файла неизвестна: «сломанные» байты заменяются,
        # а не роняют разбор целиком.
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            raise Invalid(f"Файл «{path.name}» пустой.")
    return text[:DOCUMENT_TEXT_MAX]


def drop_original(
    path: Path, *, conn: sqlite3.Connection | None = None, moment: datetime | None = None
) -> None:
    """Оригинал удаляется сразу после распознавания — так обещано родителю."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        if conn is None or moment is None:
            raise
        from app.deletion import _remember_to_erase
        with conn:
            _remember_to_erase(conn, [str(path)], moment)
        log.warning("временный оригинал поставлен в очередь на стирание")
    else:
        if conn is not None:
            with conn:
                publish_original(conn, path)


def attachments_of(conn: sqlite3.Connection, task_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM attachment WHERE task_id = ? ORDER BY id", (task_id,)
        )
    )


def add_attachment(
    conn: sqlite3.Connection,
    task_id: int,
    *,
    kind: str,
    filename: str,
    text: str,
    path: str | None,
    moment: datetime,
) -> int:
    """Добавить вложение в транзакцию вызывающего кода, не фиксируя пакет."""
    cursor = conn.execute(
        "INSERT INTO attachment (task_id, kind, filename, path, text, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (task_id, kind, filename[:200], path, text, moment.isoformat()),
    )
    return int(cursor.lastrowid)


def stored_media(conn: sqlite3.Connection, child_id: int) -> list[sqlite3.Row]:
    """Всё, что пришло не текстом: вложения задач и снимки старого образца.

    Считается по `attachment`, а не по `task.image_path`. После миграции 011
    снимки лежат во вложениях, `image_path` не заполняет никто, и экран «Что
    хранится» показывал «снимков: 0» всегда, задачу «текст + фото» не показывал
    вовсе (у неё `source = 'text'`), а колонку «Оригинал» всегда объявлял
    удалённой — даже когда файл лежал на шаре. Строки до 011 добираются вторым
    запросом, если этот файл ещё не представлен во вложениях.
    """
    return list(
        conn.execute(
            "SELECT a.created_at AS created_at, a.kind AS kind,"
            " COALESCE(a.text, '') AS text, (a.path IS NOT NULL) AS kept,"
            " a.task_id AS task_id"
            " FROM attachment a JOIN task t ON t.id = a.task_id WHERE t.child_id = ?"
            " UNION ALL"
            " SELECT t.created_at, CASE t.source WHEN 'voice' THEN 'audio' ELSE 'image' END,"
            " t.text, (t.image_path IS NOT NULL), t.id"
            " FROM task t WHERE t.child_id = ? AND t.image_path IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM attachment a"
            " WHERE a.task_id = t.id AND a.path = t.image_path)"
            " ORDER BY created_at DESC, task_id DESC",
            (child_id, child_id),
        )
    )


def media_count(conn: sqlite3.Connection, child_id: int) -> int:
    """Сколько нетекстовых вложений хранится о ребёнке — цифра для экрана."""
    return conn.execute(
        "SELECT (SELECT COUNT(*) FROM attachment a JOIN task t ON t.id = a.task_id"
        "  WHERE t.child_id = ?)"
        " + (SELECT COUNT(*) FROM task t WHERE t.child_id = ? AND t.image_path IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM attachment a"
        " WHERE a.task_id = t.id AND a.path = t.image_path))",
        (child_id, child_id),
    ).fetchone()[0]


def purge_media(conn: sqlite3.Connection, today: date, moment: datetime) -> int:
    """Удалить снимки старше срока. Возвращает число удалённых файлов.

    Удаляется файл, а строка задачи остаётся: разбор без снимка осмыслен, а
    без задачи — нет. `secure_delete` перезаписывает страницы в базе, но не в
    журнале, поэтому после массового удаления вызывается checkpoint и `VACUUM`
    (см. чек-лист в docs/data-lifecycle.md).

    Ссылки обнуляются и файлы ставятся в очередь ОДНОЙ транзакцией — той же
    надёжностью, что и `delete_record`. Прежде это были две записи подряд:
    остановка процесса или ошибка базы между ними оставляла файл на диске,
    `attachment.path = NULL` и пустую очередь — путь, по которому его можно
    найти, не хранился уже нигде. Само стирание идёт после транзакции:
    удалённый файл при откате не вернуть, а строку вернуть можно.

    Срок действует на ВСЕ оригиналы, включая сохранённые. Прежде уборка брала
    только `original_kept = 0`, то есть ровно то, что и так удалялось сразу
    после распознавания: при выключенном сохранении оригинал стирался тут же, а
    при включённом лежал вечно — обещанные родителю 90 дней не участвовали в
    новом пути загрузки вовсе. «Сохранить оригинал» означает «оставить после
    распознавания», а не «хранить бессрочно».
    """
    from app.deletion import _remember_to_erase, erase_pending

    edge = (today - timedelta(days=retention_of(conn).media_days)).isoformat()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = list(
            conn.execute(
                "SELECT id, image_path AS path FROM task"
                " WHERE image_path IS NOT NULL AND created_at < ?",
                (edge,),
            )
        )
        # Вложения живут по тому же сроку: текст остаётся, файл уходит.
        kept = list(
            conn.execute(
                "SELECT a.id, a.path FROM attachment a JOIN task t ON t.id = a.task_id"
                " WHERE a.path IS NOT NULL AND a.created_at < ?",
                (edge,),
            )
        )
        for row in rows:
            conn.execute(
                "UPDATE task SET image_path = NULL, original_kept = 0 WHERE id = ?",
                (row["id"],),
            )
        for row in kept:
            conn.execute("UPDATE attachment SET path = NULL WHERE id = ?", (row["id"],))
        _remember_to_erase(conn, [row["path"] for row in rows + kept], moment)

    erased = rows + kept
    if erased:
        erase_pending(conn, moment)
        compact(conn)
    return len(erased)


def compact(conn: sqlite3.Connection) -> None:
    """Дожать удаление до файла базы: WAL и свободные страницы.

    `PRAGMA secure_delete` перезаписывает страницы в основном файле, но
    удалённые строки живут в журнале до checkpoint. Без этих двух шагов
    обещание «удаление действительно удаляет» верно только на словах.
    """
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    # VACUUM не идёт внутри транзакции — соединение должно быть в autocommit.
    conn.commit()
    conn.execute("VACUUM")


def _child_media_paths(conn: sqlite3.Connection, child_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT id, 'снимки старого образца' AS kind, image_path AS path FROM task"
        " WHERE child_id = ? AND image_path IS NOT NULL"
        " UNION ALL"
        " SELECT a.id, a.kind, a.path FROM attachment a JOIN task t ON t.id = a.task_id"
        " WHERE t.child_id = ? AND a.path IS NOT NULL ORDER BY kind, id",
        (child_id, child_id),
    ))


def _media_stamp(conn: sqlite3.Connection, child_id: int, rows: list[sqlite3.Row]) -> str:
    return confirmation_stamp(record_identity(conn, "child", child_id), [list(row) for row in rows])


def media_deletion_preview(conn: sqlite3.Connection, child_id: int) -> tuple[dict[str, int], str]:
    rows = _child_media_paths(conn, child_id)
    return dict(Counter(row["kind"] for row in rows)), _media_stamp(conn, child_id, rows)


def forget_child_media(
    conn: sqlite3.Connection, child_id: int, moment: datetime, *, stamp: str | None = None
) -> int:
    """Удалить все снимки ребёнка сейчас, не дожидаясь срока.

    Ссылки и очередь — одной транзакцией, по той же причине, что и в
    `purge_media`: между двумя записями подряд помещается отказ, после которого
    файл есть, а пути к нему не осталось нигде.
    """
    from app.deletion import _remember_to_erase, erase_pending

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = _child_media_paths(conn, child_id)
        if stamp is not None and stamp != _media_stamp(conn, child_id, rows):
            raise DeletionChanged("Список файлов изменился. Проверьте его перед удалением.")
        conn.execute(
            "UPDATE task SET image_path = NULL, original_kept = 0 WHERE child_id = ?",
            (child_id,),
        )
        conn.execute(
            "UPDATE attachment SET path = NULL WHERE task_id IN"
            " (SELECT id FROM task WHERE child_id = ?)",
            (child_id,),
        )
        _remember_to_erase(conn, [row["path"] for row in rows], moment)

    if rows:
        erase_pending(conn, moment)
        compact(conn)
    return len(rows)


def export_child_data(conn: sqlite3.Connection, child_id: int) -> dict:
    """Все текстовые данные о ребёнке одним файлом — право родителя из документа.

    Именно текстовые: сами файлы (снимки, PDF учебников) в JSON не влезают и
    заменены путями — так и написано на экране и в ключе `файлы`. Отдельно
    файл книги родитель забирает ссылкой с её экрана.

    Справочники, на которые ссылаются выгруженные строки, идут вместе с ними:
    главы, темы и учителя. Без них половина файла была числовыми ссылками в
    пустоту — `chapter_id` у задачи, `topic_id` у мастерства, `teacher_id` у
    предмета, — и «выгрузить всё» на деле означало «выгрузить то, что лежит в
    таблицах с колонкой child_id».
    """
    def rows(query: str) -> list[dict]:
        return [dict(row) for row in conn.execute(query, (child_id,))]

    child = conn.execute("SELECT * FROM child WHERE id = ?", (child_id,)).fetchone()
    return {
        "ребёнок": dict(child) if child else None,
        "предметы": rows("SELECT * FROM subject WHERE child_id = ?"),
        "учителя": rows(
            "SELECT DISTINCT t.* FROM teacher t"
            " LEFT JOIN subject s ON s.teacher_id = t.id"
            " LEFT JOIN schedule_slot sl ON sl.teacher_id = t.id"
            " LEFT JOIN schedule_period p ON p.id = sl.period_id"
            " LEFT JOIN schedule_override o ON o.new_teacher_id = t.id"
            " WHERE s.child_id = ?1 OR p.child_id = ?1 OR o.child_id = ?1",
        ),
        "учебники": rows(
            "SELECT b.* FROM textbook b JOIN subject s ON s.id = b.subject_id"
            " WHERE s.child_id = ?"
        ),
        # Главы — это и оглавление книги, и распознанный текст: на них
        # ссылаются и задачи, и темы, и тесты.
        "главы": rows(
            "SELECT ch.* FROM chapter ch JOIN textbook b ON b.id = ch.textbook_id"
            " JOIN subject s ON s.id = b.subject_id WHERE s.child_id = ?"
        ),
        # Постраничный текст книги — тоже данные о ребёнке: по нему помощник
        # подставляет задание из тетради, и в выгрузке его не было вовсе,
        # включая страницы прерванного распознавания, ещё не собранные в главы.
        "страницы_книг": rows(
            "SELECT p.* FROM book_page p JOIN textbook b ON b.id = p.textbook_id"
            " JOIN subject s ON s.id = b.subject_id WHERE s.child_id = ?"
        ),
        "темы": rows(
            "SELECT t.* FROM topic t JOIN subject s ON s.id = t.subject_id"
            " WHERE s.child_id = ?"
        ),
        "задачи": rows("SELECT * FROM task WHERE child_id = ?"),
        "вложения": rows(
            "SELECT a.* FROM attachment a JOIN task t ON t.id = a.task_id"
            " WHERE t.child_id = ?"
        ),
        "разборы": rows("SELECT * FROM session WHERE child_id = ?"),
        "реплики": rows(
            "SELECT m.* FROM message m JOIN session s ON s.id = m.session_id"
            " WHERE s.child_id = ?"
        ),
        "домашние_задания": rows("SELECT * FROM homework WHERE child_id = ?"),
        "тесты": rows("SELECT * FROM quiz WHERE child_id = ?"),
        # Ответы ребёнка на задания и на вопросы теста — это его работа, и без
        # них «выгрузить всё» было неправдой: в файле лежали сами задания, но
        # не то, что ребёнок на них ответил.
        "ответы_на_задания": rows(
            "SELECT p.* FROM practice_item p JOIN task t ON t.id = p.task_id"
            " WHERE t.child_id = ?"
        ),
        "дни_практики": rows(
            "SELECT d.* FROM practice_active_day d JOIN practice_item p ON p.id = d.item_id"
            " JOIN task t ON t.id = p.task_id WHERE t.child_id = ?"
        ),
        "ответы_на_тесты": rows(
            "SELECT qi.* FROM quiz_item qi JOIN quiz q ON q.id = qi.quiz_id"
            " WHERE q.child_id = ?"
        ),
        "мастерство": rows("SELECT * FROM mastery WHERE child_id = ?"),
        "периоды_расписания": rows("SELECT * FROM schedule_period WHERE child_id = ?"),
        "расписание": rows(
            "SELECT sl.* FROM schedule_slot sl JOIN schedule_period p"
            " ON p.id = sl.period_id WHERE p.child_id = ?"
        ),
        "замены_в_расписании": rows("SELECT * FROM schedule_override WHERE child_id = ?"),
        "метки_на_уроках": rows("SELECT * FROM lesson_mark WHERE child_id = ?"),
        "подготовка_к_контрольным": rows(
            "SELECT p.* FROM preparation p JOIN lesson_mark m ON m.id = p.mark_id"
            " WHERE m.child_id = ?"
        ),
        "главы_в_подготовке": rows(
            "SELECT c.* FROM preparation_chapter c JOIN preparation p ON p.id = c.preparation_id"
            " JOIN lesson_mark m ON m.id = p.mark_id WHERE m.child_id = ?"
        ),
        "события": rows("SELECT * FROM event WHERE child_id = ?"),
        # Пароль в выгрузку не идёт: это не данные о ребёнке, а ключ от них.
        "вход": rows("SELECT id, login, role, created_at FROM account WHERE child_id = ?"),
        "файлы": {
            "пояснение": (
                "Сами снимки, записи и PDF учебников в этот файл не входят — в"
                " JSON они не помещаются. Здесь их пути на сервере; книгу можно"
                " скачать с её экрана, а снимки удаляются по сроку хранения."
            ),
            "пути": [
                row["path"]
                for row in conn.execute(
                    "SELECT a.path AS path FROM attachment a JOIN task t ON t.id = a.task_id"
                    " WHERE t.child_id = ? AND a.path IS NOT NULL"
                    " UNION ALL"
                    " SELECT image_path FROM task"
                    " WHERE child_id = ? AND image_path IS NOT NULL"
                    " UNION ALL"
                    " SELECT b.file_path FROM textbook b JOIN subject s ON s.id = b.subject_id"
                    " WHERE s.child_id = ? AND b.file_path IS NOT NULL",
                    (child_id, child_id, child_id),
                )
            ],
        },
    }

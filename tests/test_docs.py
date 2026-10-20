"""Документы врут дороже кода: по ним повторяют уже пережитый инцидент.

Проверки нарочно узкие — не «документация актуальна», а «в бумагах не осталось
того, что один раз уже уронило сервис».
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APACHE_CONF = ROOT / "deploy" / "apache-vhost.conf"
# FINDINGS/IDEAS и их архивы не проверяются: это записи о том, что было сказано
# и решено тогда, а не инструкции, по которым сегодня что-то делают.
DOCS = [
    path
    for path in [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md"), *(ROOT / "deploy").glob("*.md")]
    if not path.name.startswith(("FINDINGS", "IDEAS"))
]


def test_no_document_offers_the_worker_name_that_broke_the_service():
    """`http://localhost/teacher/` попадал под корневой воркер соседнего /other-app/.

    Снаружи это выглядело как 303 на чужой сервис, а в журнале teacher-web
    запросов не было вовсе. Опасна строка, которую можно скопировать в конфиг,
    поэтому проверяется именно директива, а не упоминание в разборе инцидента.
    Воркеры mod_proxy общие на весь Apache, так что своим vhost от этого не
    отгородиться: `web.sock|http://localhost/` без префикса опасен так же.
    """
    offenders = [
        f"{path.relative_to(ROOT)}:{number}"
        for path in DOCS
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "ProxyPass" in line and ("localhost/teacher" in line or "web.sock|http://localhost" in line)
    ]

    assert not offenders, "снова предлагается воркер, уводивший трафик в чужой сокет: " + ", ".join(offenders)


def test_install_guide_matches_the_shipped_apache_config():
    """Инструкция подключает именно тот файл, который лежит в репозитории."""
    guide = (ROOT / "deploy" / "install.md").read_text(encoding="utf-8")

    assert "IncludeOptional /opt/teacher/deploy/apache-vhost.conf" in guide
    assert APACHE_CONF.exists()


def test_login_has_its_own_body_limit_in_apache():
    """Форма входа — анонимная и дорогая: 12 МиБ ей не нужны."""
    conf = APACHE_CONF.read_text(encoding="utf-8")

    assert "<Location /login>" in conf
    assert conf.count("LimitRequestBody") >= 2


def test_vhost_redirect_and_deploy_agree_on_the_address():
    """Адрес один: имя vhost, цель редиректа с прежнего example.com/teacher/ и то,
    что ждёт выкладка. Разойдись они — `sync.sh` ждал бы `/ready` не там, а
    значок «Умники» на планшете уводил бы редиректом в чужой vhost.
    """
    import re

    vhost = APACHE_CONF.read_text(encoding="utf-8")
    redirect = (ROOT / "deploy" / "apache-location.conf").read_text(encoding="utf-8")
    sync = (ROOT / "deploy" / "sync.sh").read_text(encoding="utf-8")

    assert set(re.findall(r"^\s*ServerName (\S+)", vhost, re.M)) == {"teacher.example.com"}
    assert re.search(r"^Redirect 301 /teacher https://teacher\.example\.com$", redirect, re.M)
    assert 'URL="https://teacher.example.com"' in sync
    # Приложение отвечает от корня: префикса в ProxyPass нет.
    assert re.search(
        r"^\s*ProxyPass\s+/ unix:/run/teacher/web\.sock\|http://teacher-backend/ ", vhost, re.M
    )


def test_docs_do_not_hardcode_the_number_of_tests():
    """Число тестов устаревает в тот же день; проверять его должен pytest."""
    import re

    pattern = re.compile(r"\d+\s+тест(ах|ов|а)?\b")
    offenders = [
        f"{path.relative_to(ROOT)}:{number}"
        for path in DOCS
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]

    assert not offenders, "в документе зашито число тестов: " + ", ".join(offenders)


def test_shrinking_text_always_declares_min_width():
    """Обрезка длинной строки без `min-width: 0` не работает и ломает вёрстку.

    Flex-элемент не сжимается меньше своего содержимого, пока ему явно не
    разрешить: `text-overflow: ellipsis` не срабатывает, а карточка вылезает
    за пределы секции — ровно это и случилось со списком разборов
    (поймано на скриншоте 2026-09-07).
    """
    import re
    from pathlib import Path

    css = (Path(__file__).resolve().parent.parent / "app" / "web" / "static" / "app.css").read_text(
        encoding="utf-8"
    )
    offenders = []
    for rule in re.findall(r"([^{}]+)\{([^}]*)\}", css):
        selector, body = rule[0].strip(), rule[1]
        if "ellipsis" not in body or "flex" not in body:
            continue
        if "min-width" not in body:
            offenders.append(selector.splitlines()[-1].strip())

    assert not offenders, (
        "у сжимающегося текста нет min-width — многоточие не сработает: "
        + ", ".join(offenders)
    )

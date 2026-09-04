"""Тормоз на подбор пароля. Сервис доступен из интернета, сюда придут сканеры."""

from concurrent.futures import ThreadPoolExecutor

from app.web.auth import GLOBAL_REFILL_SECONDS, MAX_FAILS, Throttle


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


def test_bucket_refills_so_family_is_never_locked_out_for_long():
    """Прежняя блокировка позволяла постороннему выключить вход всей семье."""
    clock = FakeClock()
    throttle = Throttle(capacity=5, refill_seconds=60, monotonic=clock)

    assert all(throttle.take("mama") for _ in range(5))
    assert not throttle.take("mama"), "пятёрка попыток ничем не ограничена"

    clock.value += 60
    assert throttle.take("mama"), "жетон не восстанавливается — вход выключен насовсем"


def test_bucket_dictionary_does_not_grow_without_limit():
    """Ключ — присланный логин: перебор с новым логином выращивал словарь."""
    clock = FakeClock()
    throttle = Throttle(capacity=1, refill_seconds=1, max_keys=10, monotonic=clock)

    for number in range(200):
        throttle.take(f"login-{number}")
    clock.value += 5  # все вёдра дозаправились и больше ничего не помнят
    throttle.take("ещё один")

    assert len(throttle._buckets) <= 11


def test_token_is_taken_before_password_check(client, accounts):
    """Одновременные запросы не должны проскакивать мимо счётчика.

    Счётчик увеличивался ПОСЛЕ scrypt, поэтому пачка параллельных запросов
    успевала пройти проверку блокировки раньше, чем хоть один досчитал.
    """
    attempts = MAX_FAILS + 3

    with ThreadPoolExecutor(max_workers=attempts) as pool:
        codes = [
            future.result().status_code
            for future in [
                pool.submit(client.post, "/login", data={"login": "mama", "password": "не тот"})
                for _ in range(attempts)
            ]
        ]

    assert codes.count(429) == attempts - MAX_FAILS
    assert codes.count(403) == MAX_FAILS


def test_rotating_logins_hit_the_shared_limit(client, accounts, monkeypatch):
    """Счёт только по логину не мешал перебирать, меняя логин каждый раз.

    Общее ведро подменяется маленьким и без дозаправки: настоящее рассчитано на
    семью и исчерпывается за десятки секунд реального scrypt. Дозаправка здесь
    выключена нарочно — иначе исход теста зависел бы от загрузки машины.
    """
    monkeypatch.setattr("app.web.auth._GLOBAL_THROTTLE", Throttle(3, refill_seconds=3600))

    codes = [
        client.post("/login", data={"login": f"чужой-{number}", "password": "x" * 8}).status_code
        for number in range(4)
    ]

    assert codes[-1] == 429, "перебор с новым логином на каждом запросе ничем не ограничен"


def test_client_address_is_the_element_apache_appended():
    """Начало `X-Forwarded-For` пишет клиент; последний элемент — наш прокси.

    Довод «заголовок управляется клиентом, поэтому считаем только по логину»
    для этой выкладки неверен: до сокета доходит один Apache, а `mod_proxy_http`
    дописывает настоящий адрес соединения в конец.
    """
    from starlette.requests import Request

    from app.web.auth import client_address

    forged = Request(
        {
            "type": "http",
            "headers": [(b"x-forwarded-for", b"203.0.113.1, 198.51.100.9")],
            "client": ("127.0.0.1", 1),
        }
    )
    # У клиента unix-сокета адреса нет вовсе: тогда ведро по адресу
    # пропускается, а не складывает всю семью в одно ведро «неизвестный».
    nameless = Request({"type": "http", "headers": [], "client": None})

    assert client_address(forged) == "198.51.100.9"
    assert client_address(nameless) is None


def test_a_stranger_at_another_address_does_not_lock_out_the_family(
    client, accounts, monkeypatch
):
    """Общее ведро возвращало приём «чужой выключает вход всей семье».

    Бот с двумя запросами в секунду держал его на нуле, и 429 получали все.
    Адресное ведро стоит первым: исчерпав своё, чужой адрес перестаёт тратить
    жетоны общего.
    """
    monkeypatch.setattr("app.web.auth._ADDRESS_THROTTLE", Throttle(2, refill_seconds=3600))
    stranger = {"x-forwarded-for": "203.0.113.7"}

    codes = [
        client.post(
            "/login", data={"login": f"перебор-{number}", "password": "x" * 8}, headers=stranger
        ).status_code
        for number in range(3)
    ]
    ours = client.post(
        "/login",
        data={"login": "mama", "password": "секрет-родителя"},
        headers={"x-forwarded-for": "198.51.100.50"},
    )

    assert codes[-1] == 429, "перебор с одного адреса ничем не ограничен"
    assert ours.status_code == 200, "чужой перебор выключил вход семье"


def test_overlong_credentials_are_refused_before_hashing(client, accounts):
    """scrypt от длинной строки стоит столько же CPU, сколько от настоящей."""
    huge = client.post("/login", data={"login": "mama", "password": "п" * 300})

    assert huge.status_code == 400
    assert client.post(
        "/login", data={"login": "mama", "password": "секрет-родителя"}
    ).status_code == 200, "проверка длины сожгла жетоны настоящей семьи"


def test_login_body_is_capped(client, accounts):
    """Apache пускает в /teacher/ до 12 МиБ — форме входа столько не нужно."""
    response = client.post(
        "/login",
        content=b"login=mama&password=" + b"x" * 9000,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413


def test_successful_login_returns_the_tokens(client, accounts):
    """Верный пароль возвращает ведро в исходное состояние."""
    for _ in range(MAX_FAILS - 1):
        client.post("/login", data={"login": "mama", "password": "не тот"})

    assert client.post("/login", data={"login": "mama", "password": "секрет-родителя"}).status_code == 200

    # Шестая попытка подряд: без возврата жетонов здесь был бы 429.
    assert client.post("/login", data={"login": "mama", "password": "не тот"}).status_code == 403

import uvicorn

from app.config import get_settings
from app.llm import gateway_base_url


def main() -> None:
    settings = get_settings()
    gateway_base_url()
    uvicorn.run(
        "app.main:app",
        uds=settings.socket_path,
        log_level="info",
        # Apache ставит X-Forwarded-Proto: https; без proxy_headers приложение
        # считает себя работающим по http и строит http-ссылки на https-странице.
        proxy_headers=True,
        # У клиента unix-сокета нет IP-адреса, поэтому список доверенных
        # адресов бессмысленно ограничивать: до сокета доходит только Apache,
        # права на сокет это и обеспечивают (0750 teacher:www-data).
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()

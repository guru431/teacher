"""Граница между приложением и прокси: допустимый пакет должен пройти Apache."""

import re
from pathlib import Path

from app.web.routes_tutor import MAX_ATTACHMENTS_BYTES


def test_proxy_has_room_for_the_whole_packet_and_multipart_fields():
    config = (Path(__file__).resolve().parents[1] / "deploy/apache-vhost.conf").read_text(encoding="utf-8")
    upload = re.search(r'<LocationMatch "\^/child/\[0-9\]\+/ask\$">\s*LimitRequestBody (\d+)', config)
    assert upload is not None
    assert int(upload[1]) >= MAX_ATTACHMENTS_BYTES + 1024 * 1024
    login = re.search(r'<Location /login>\s*LimitRequestBody (\d+)', config)
    assert login and int(login[1]) == 4096

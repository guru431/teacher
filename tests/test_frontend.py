"""Проверки поведения обычного JavaScript без сети и сборки фронтенда."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_attachment_removal():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Для проверки JavaScript нужен Node.js")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("attachments.cjs"))],
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr

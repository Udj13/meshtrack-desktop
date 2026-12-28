"""Тесты единого источника версии приложения."""

from pathlib import Path

import meshtrack


def test_version_is_read_from_version_file():
    version_file = Path(meshtrack.__file__).resolve().with_name("VERSION")
    assert meshtrack.__version__ == version_file.read_text(encoding="utf-8").strip()


def test_version_has_numeric_components():
    parts = meshtrack.__version__.split(".")
    assert 1 <= len(parts) <= 4
    assert all(part.isdigit() for part in parts)

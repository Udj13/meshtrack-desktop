"""Тесты meshtrack/mapscheme.py (headless, только парсинг URL)."""
from meshtrack.mapscheme import TRANSPARENT_PNG, parse_map_url


def test_parse_map_url_ok():
    parsed = parse_map_url("map://lyambir_airfield/10/512/256.png")
    assert parsed == ("lyambir_airfield", 10, 512, 256)


def test_parse_map_url_image_extensions_and_no_ext():
    for ext in ("jpg", "jpeg", "webp", "JPG", ""):
        suffix = f".{ext}" if ext else ""
        parsed = parse_map_url(f"map://region/10/512/256{suffix}")
        assert parsed == ("region", 10, 512, 256), ext


def test_tile_mime_by_signature():
    from meshtrack.mapstore import PNG_MAGIC, tile_mime

    assert tile_mime(PNG_MAGIC + b"\x00") == "image/png"
    assert tile_mime(b"\xff\xd8\xff\xe0" + b"\x00") == "image/jpeg"
    assert tile_mime(b"RIFF\x00\x00\x00\x00WEBP" + b"\x00") == "image/webp"
    assert tile_mime(b"<html>") == "image/png"


def test_parse_map_url_invalid():
    assert parse_map_url("https://example.com/tile.png") is None
    assert parse_map_url("map://region/10/512.png") is None
    assert parse_map_url("map://region/a/b/c.png") is None


def test_transparent_png_is_valid_png():
    assert TRANSPARENT_PNG[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(TRANSPARENT_PNG) > 0

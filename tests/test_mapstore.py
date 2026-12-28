"""Тесты meshtrack/mapstore.py (headless, без Qt)."""

from pathlib import Path

import pytest

from meshtrack.mapstore import (
    JPEG_MAGIC,
    PNG_MAGIC,
    MapStore,
    is_valid_tile_blob,
    tile_content_type,
)


@pytest.fixture
def store(tmp_path: Path) -> MapStore:
    return MapStore(tmp_path / "test.mbtiles")


def test_creates_file(store: MapStore, tmp_path: Path):
    assert (tmp_path / "test.mbtiles").exists()


def test_insert_and_get(store: MapStore):
    data = b"\x89PNG\r\n\x1a\nfake"
    store.insert(10, 512, 256, data)
    assert store.get(10, 512, 256) == data


def test_xyz_tms_conversion(store: MapStore):
    # MBTiles хранит tile_row в TMS. Для z=1, y_xyz=0 -> row=1.
    store.insert(1, 0, 0, b"top")
    store.insert(1, 0, 1, b"bottom")
    assert store.get(1, 0, 0) == b"top"
    assert store.get(1, 0, 1) == b"bottom"


def test_insert_many(store: MapStore):
    tiles = [(5, x, y, bytes([x, y])) for x in range(4) for y in range(4)]
    count = store.insert_many(tiles)
    assert count == 16
    assert store.count() == 16


def test_get_missing_returns_none(store: MapStore):
    assert store.get(0, 0, 0) is None


def test_metadata(store: MapStore):
    store.set_metadata("name", "test")
    store.set_metadata("format", "png")
    assert store.get_metadata("name") == "test"
    assert store.get_metadata("format") == "png"
    assert store.get_metadata("missing") is None


def test_verify_ok(store: MapStore):
    store.insert(10, 1, 1, PNG_MAGIC + b"\x00" * 64)
    report = store.verify()
    assert report["ok"] is True
    assert report["tile_count"] == 1
    assert report["errors"] == []


def test_verify_invalid_file(tmp_path: Path):
    bad = tmp_path / "bad.mbtiles"
    bad.write_bytes(b"not sqlite")
    store = MapStore(bad)
    report = store.verify()
    assert report["ok"] is False
    assert report["errors"]


def test_list_tiles_xyz(store: MapStore):
    store.insert(2, 1, 2, b"a")
    store.insert(2, 3, 1, b"b")
    tiles = store.list_tiles(2)
    assert (2, 1, 2) in tiles
    assert (2, 3, 1) in tiles


def test_minmax_zoom_from_metadata(store: MapStore):
    store.set_minmax_zoom(10, 14)
    assert store.get_minmax_zoom() == (10, 14)


def test_minmax_zoom_fallback_to_tiles(store: MapStore):
    store.insert(10, 1, 1, b"a")
    store.insert(12, 1, 1, b"b")
    assert store.get_minmax_zoom() == (10, 12)


def test_minmax_zoom_default_when_empty(store: MapStore):
    assert store.get_minmax_zoom(default_zmin=5, default_zmax=20) == (5, 20)


def test_is_valid_tile_blob():
    assert is_valid_tile_blob(PNG_MAGIC + b"data") is True
    assert is_valid_tile_blob(JPEG_MAGIC + b"\xd8\xff\xe0fake") is True
    assert is_valid_tile_blob(b"\xff\xd8\xff\xe0data") is True
    assert is_valid_tile_blob(b"RIFF\x00\x00\x00\x00WEBPdata") is True
    assert is_valid_tile_blob(b"<!DOCTYPE html><html></html>") is False
    assert is_valid_tile_blob(b"") is False
    assert is_valid_tile_blob(None) is False
    assert is_valid_tile_blob(b"\x89PNG") is False  # неполная сигнатура


def test_tile_content_type():
    assert tile_content_type(PNG_MAGIC + b"data") == b"image/png"
    assert tile_content_type(JPEG_MAGIC + b"\xe0fake") == b"image/jpeg"


def test_verify_accepts_jpeg(store: MapStore):
    store.insert(10, 1, 1, JPEG_MAGIC + b"\xe0" + b"\x00" * 64)
    report = store.verify()
    assert report["ok"] is True
    assert report["errors"] == []


def test_has_needs_valid_png(store: MapStore):
    store.insert(10, 1, 1, b"<!DOCTYPE html>")  # «битый» тайл
    assert store.has(10, 1, 1) is False
    store.insert(10, 1, 1, PNG_MAGIC + b"\x00" * 32)
    assert store.has(10, 1, 1) is True


def test_verify_reports_invalid_tiles(store: MapStore):
    store.insert(10, 1, 1, PNG_MAGIC + b"\x00" * 32)  # валидный
    store.insert(10, 1, 2, b"<!DOCTYPE html>")  # битый
    report = store.verify()
    assert report["ok"] is False
    assert any("non-tile" in e for e in report["errors"])
    assert any("non-image" in e for e in report["errors"])


def test_verify_reports_formats_jpeg_webp(store: MapStore):
    store.insert(10, 1, 1, PNG_MAGIC + b"\x00" * 32)
    store.insert(10, 1, 2, b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    store.insert(10, 1, 3, b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 32)
    report = store.verify()
    assert report["ok"] is True
    assert report["formats"] == {"png": 1, "jpg": 1, "webp": 1}
    assert store.dominant_format() in ("png", "jpg", "webp")


def test_reads_without_metadata_table(tmp_path: Path):
    import sqlite3

    path = tmp_path / "nometa.mbtiles"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, "
        "tile_row INTEGER, tile_data BLOB)"
    )
    conn.execute(
        "INSERT INTO tiles VALUES (1, 0, 1, ?)", (PNG_MAGIC + b"\x00" * 16,)
    )
    conn.commit()
    conn.close()
    store = MapStore(path, read_only=True)
    report = store.verify()
    assert report["ok"] is True
    assert report["tile_count"] == 1
    assert store.get(1, 0, 0) is not None
    assert store.get_metadata("name") is None
    assert store.get_minmax_zoom() == (1, 1)


def test_scheme_xyz_respected(tmp_path: Path):
    import sqlite3

    path = tmp_path / "xyz.mbtiles"
    store = MapStore(path)
    store.set_metadata("scheme", "xyz")
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO tiles VALUES (1, 0, 0, ?)", (PNG_MAGIC + b"xyz",)
    )
    conn.commit()
    conn.close()
    reader = MapStore(path, read_only=True)
    assert reader.get(1, 0, 0) is not None
    assert reader.get(1, 0, 1) is None


def test_bbox_from_tiles(store: MapStore):
    store.insert(1, 0, 0, PNG_MAGIC + b"\x00" * 16)
    bbox = store.get_bbox_from_tiles()
    assert bbox is not None
    south, north, west, east = bbox
    assert south == pytest.approx(0.0, abs=1e-6)
    assert north == pytest.approx(85.051129, abs=1e-4)
    assert west == pytest.approx(-180.0, abs=1e-6)
    assert east == pytest.approx(0.0, abs=1e-6)

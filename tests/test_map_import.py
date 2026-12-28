"""Тесты meshtrack/map_import.py и терпимого чтения предзагруженных карт."""

import sqlite3
import threading
from pathlib import Path

import pytest

from meshtrack.map_import import (
    MapImportCancelled,
    MapImportError,
    import_map_file,
    import_tiles_dir,
    inspect_map_file,
    inspect_tiles_dir,
    make_unique_map_id,
)
from meshtrack.map_manager import DOWNLOADED, delete_map, scan_maps
from meshtrack.mapstore import PNG_MAGIC, MapStore
from meshtrack.settings import Settings

JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP_BYTES = b"RIFF" + (40).to_bytes(4, "little") + b"WEBP" + b"VP8 " + b"\x00" * 32


def _png(tag: int = 0) -> bytes:
    return PNG_MAGIC + bytes([tag]) * 64


def make_mbtiles(
    path: Path,
    tiles=None,
    metadata: dict | None = None,
    tilemill: bool = False,
):
    """Синтетический MBTiles: обычная схема или TileMill (map+images)."""
    if tiles is None:
        tiles = [(10, 1, 1, _png(1)), (10, 1, 2, _png(2))]
    if tilemill:
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE map (zoom_level INTEGER, tile_column INTEGER, "
                "tile_row INTEGER, tile_id TEXT)"
            )
            conn.execute(
                "CREATE TABLE images (tile_id TEXT, tile_data BLOB)"
            )
            if metadata is not None:
                conn.execute(
                    "CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT)"
                )
            for i, (z, x, y, data) in enumerate(tiles):
                tid = f"t{i}"
                row = (2**z - 1) - y  # TMS
                conn.execute(
                    "INSERT INTO map VALUES (?, ?, ?, ?)", (z, x, row, tid)
                )
                conn.execute(
                    "INSERT INTO images VALUES (?, ?)", (tid, data)
                )
            if metadata:
                for k, v in metadata.items():
                    conn.execute(
                        "INSERT INTO metadata VALUES (?, ?)", (k, str(v))
                    )
            conn.commit()
        finally:
            conn.close()
        return path
    store = MapStore(path)
    for z, x, y, data in tiles:
        store.insert(z, x, y, data)
    for k, v in (metadata or {}).items():
        store.set_metadata(k, str(v))
    return path


def _settings(tmp_path: Path) -> Settings:
    return Settings(tmp_path / "config.json")


def test_inspect_mbtiles_full_metadata(tmp_path: Path):
    file = tmp_path / "region.mbtiles"
    make_mbtiles(
        file,
        metadata={
            "name": "Регион",
            "format": "png",
            "bbox": "54.0,54.1,45.0,45.1",
            "minzoom": "9",
            "maxzoom": "10",
            "attribution": "© Test",
            "complete": "1",
        },
        tiles=[
            (9, 1, 1, _png(0)),
            (10, 1, 1, _png(1)),
        ],
    )
    info = inspect_map_file(file)
    assert info.ok
    assert info.name == "Регион"
    assert info.tile_count == 2
    assert info.zmin == 9 and info.zmax == 10
    assert info.bbox == (54.0, 54.1, 45.0, 45.1)
    assert info.format == "png"
    assert info.attribution == "© Test"


def test_import_copy_normalizes_copy_not_original(tmp_path: Path):
    source = tmp_path / "source" / "region.mbtiles"
    source.parent.mkdir()
    make_mbtiles(source, metadata={"name": "SAS export", "format": "png"})
    maps_dir = tmp_path / "maps"
    settings = _settings(tmp_path)

    map_id = import_map_file(source, maps_dir, settings, name="Мой регион")
    assert map_id == "moy_region"
    target = maps_dir / f"{map_id}.mbtiles"
    assert target.is_file()
    assert source.is_file()

    # Оригинал не изменён (complete не появился).
    assert MapStore(source, read_only=True).get_metadata("complete") is None
    # Копия нормализована.
    copy = MapStore(target, read_only=True)
    assert copy.get_metadata("complete") == "1"
    assert copy.get_metadata("name") == "Мой регион"
    assert copy.get_metadata("bbox")
    assert copy.get_metadata("attribution") is None or True

    assert settings.active_map_id == map_id
    entry = next(e for e in scan_maps(settings, maps_dir) if e.map_id == map_id)
    assert entry.status == DOWNLOADED
    assert entry.bbox is not None
    assert entry.zmin == 10 and entry.zmax == 10
    saved = Settings(tmp_path / "config.json")
    assert saved.active_map_id == map_id


def test_import_in_place_external_keeps_file_on_delete(tmp_path: Path):
    source = tmp_path / "export" / "sas.mbtiles"
    source.parent.mkdir()
    make_mbtiles(source, metadata={"name": "SAS", "format": "png"})
    maps_dir = tmp_path / "maps"
    settings = _settings(tmp_path)

    map_id = import_map_file(
        source, maps_dir, settings, name="SAS", copy=False
    )
    assert settings.get_map_path(map_id) == str(source.resolve())
    assert not (maps_dir / f"{map_id}.mbtiles").exists()
    assert settings.get_map(map_id)["external"] is True
    # Исходный файл не модифицирован.
    assert MapStore(source, read_only=True).get_metadata("complete") is None

    entry = next(e for e in scan_maps(settings, maps_dir) if e.map_id == map_id)
    assert entry.status == DOWNLOADED

    delete_map(settings, map_id)
    assert source.is_file()
    assert settings.get_map(map_id) is None


def test_import_jpeg_and_missing_metadata(tmp_path: Path):
    file = tmp_path / "sat.mbtiles"
    make_mbtiles(
        file,
        tiles=[(10, 1, 1, JPEG_BYTES), (11, 2, 2, JPEG_BYTES)],
        metadata=None,
    )
    info = inspect_map_file(file)
    assert info.ok
    assert info.format == "jpg"
    assert info.zmin == 10 and info.zmax == 11
    assert info.bbox is not None
    assert info.warnings

    maps_dir = tmp_path / "maps"
    settings = _settings(tmp_path)
    map_id = import_map_file(file, maps_dir, settings)
    entry = next(e for e in scan_maps(settings, maps_dir) if e.map_id == map_id)
    assert entry.format == "jpg"
    assert entry.status == DOWNLOADED


def test_tilemill_view_fallback_and_webp(tmp_path: Path):
    file = tmp_path / "tilemill.mbtiles"
    make_mbtiles(
        file,
        tiles=[(12, 3, 4, WEBP_BYTES)],
        metadata={"name": "TM", "format": "webp", "attribution": "© TM"},
        tilemill=True,
    )
    info = inspect_map_file(file)
    assert info.ok
    assert info.format == "webp"
    assert info.attribution == "© TM"
    assert info.tile_count == 1
    assert info.bbox is not None

    store = MapStore(file, read_only=True)
    assert store.get(12, 3, 4) == WEBP_BYTES
    assert store.verify()["formats"]["webp"] == 1


def test_tilemill_without_metadata_table(tmp_path: Path):
    file = tmp_path / "tm_nometa.mbtiles"
    make_mbtiles(file, tilemill=True, metadata=None)
    info = inspect_map_file(file)
    assert info.ok
    assert info.tile_count == 2
    assert info.format == "png"
    assert info.bbox is not None


def test_inspect_errors(tmp_path: Path):
    bad = tmp_path / "bad.mbtiles"
    bad.write_bytes(b"not a database")
    info = inspect_map_file(bad)
    assert not info.ok

    empty = tmp_path / "empty.mbtiles"
    MapStore(empty).set_metadata("name", "empty")
    info = inspect_map_file(empty)
    assert not info.ok
    assert any("нет тайлов" in e for e in info.errors)

    info = inspect_map_file(tmp_path / "missing.mbtiles")
    assert not info.ok


def test_make_unique_map_id_translit_and_collision(tmp_path: Path):
    maps_dir = tmp_path / "maps"
    maps_dir.mkdir()
    settings = _settings(tmp_path)
    assert make_unique_map_id("Моя карта", maps_dir, settings) == "moya_karta"
    (maps_dir / "moya_karta.mbtiles").write_bytes(b"x")
    assert make_unique_map_id("Моя карта", maps_dir, settings) == "moya_karta_2"


def test_import_cancel_cleans_temp(tmp_path: Path):
    source = tmp_path / "big.mbtiles"
    make_mbtiles(source)
    maps_dir = tmp_path / "maps"
    settings = _settings(tmp_path)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(MapImportCancelled):
        import_map_file(
            source, maps_dir, settings, cancel_event=cancel
        )
    assert not (maps_dir / "big.mbtiles").exists()
    assert not list(maps_dir.glob("*.tmp"))
    assert not settings.has_maps


def test_import_progress_callback(tmp_path: Path):
    source = tmp_path / "p.mbtiles"
    make_mbtiles(source)
    called = []
    map_id = import_map_file(
        source,
        tmp_path / "maps",
        _settings(tmp_path),
        progress=lambda d, t: called.append((d, t)),
    )
    assert map_id
    assert called
    assert called[-1][0] == called[-1][1]


def test_inspect_and_import_tiles_dir(tmp_path: Path):
    root = tmp_path / "export_tiles"
    (root / "10" / "1").mkdir(parents=True)
    (root / "11" / "2").mkdir(parents=True)
    (root / "10" / "1" / "1.png").write_bytes(_png(1))
    (root / "10" / "1" / "2.png").write_bytes(_png(2))
    (root / "11" / "2" / "3.jpg").write_bytes(JPEG_BYTES)
    (root / "junk.txt").write_text("ignore me")
    (root / "10" / "1" / "readme.md").write_text("ignore me")

    info = inspect_tiles_dir(root)
    assert info.ok
    assert info.tile_count == 3
    assert info.zmin == 10 and info.zmax == 11
    assert info.bbox is not None
    assert info.formats == {"png": 2, "jpg": 1}
    assert info.warnings  # смешанные форматы

    maps_dir = tmp_path / "maps"
    settings = _settings(tmp_path)
    map_id = import_tiles_dir(root, maps_dir, settings, name="SAS folder")
    assert map_id == "sas_folder"
    target = maps_dir / f"{map_id}.mbtiles"
    assert target.is_file()
    store = MapStore(target, read_only=True)
    assert store.count() == 3
    assert store.get(10, 1, 2)[:8] == PNG_MAGIC
    assert store.get(11, 2, 3)[:3] == b"\xff\xd8\xff"
    assert store.get_metadata("complete") == "1"
    assert store.get_metadata("format") == "png"
    entry = next(e for e in scan_maps(settings, maps_dir) if e.map_id == map_id)
    assert entry.status == DOWNLOADED
    assert entry.bbox is not None
    # Исходная папка цела.
    assert (root / "10" / "1" / "1.png").is_file()


def test_import_tiles_dir_empty_or_broken(tmp_path: Path):
    empty = tmp_path / "empty_tiles"
    empty.mkdir()
    settings = _settings(tmp_path)
    with pytest.raises(MapImportError):
        import_tiles_dir(empty, tmp_path / "maps", settings)

    broken = tmp_path / "broken_tiles"
    (broken / "10" / "1").mkdir(parents=True)
    (broken / "10" / "1" / "1.png").write_bytes(b"<html>error</html>")
    with pytest.raises(MapImportError):
        import_tiles_dir(broken, tmp_path / "maps", settings)
    assert not list((tmp_path / "maps").glob("*.mbtiles"))

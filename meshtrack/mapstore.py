"""Работа с MBTiles — SQLite-контейнером растровых тайлов.

Спецификация Mapbox MBTiles 1.3:
- metadata(name TEXT PRIMARY KEY, value TEXT)
- tiles(zoom_level, tile_column, tile_row, tile_data BLOB,
        PRIMARY KEY(zoom_level, tile_column, tile_row))

Tile_row в MBTiles использует схему TMS (y отсчитывается снизу), тогда как
веб-карты используют XYZ (y сверху). Методы insert/get делают преобразование
автоматически, получая/отдавая координаты в формате XYZ. Если в метаданных
явно указано scheme=xyz, чтение использует XYZ-строки как есть (экспорт
некоторых сторонних инструментов).

Поддерживаются тайлы PNG, JPEG и WebP (определяются по сигнатуре, а не по
расширению), а также «терпимое» чтение: отсутствие metadata, схемы TileMill
(map + images) и неполные метаданные не считаются повреждением.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable

# Сигнатуры форматов тайлов.
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
RIFF_MAGIC = b"RIFF"
WEBP_MAGIC = b"WEBP"

# Расширение -> (расширение для URL, MIME).
_FORMATS_BY_EXT = {
    "png": ("png", "image/png"),
    "jpg": ("jpg", "image/jpeg"),
    "jpeg": ("jpg", "image/jpeg"),
    "webp": ("webp", "image/webp"),
}
_MIME_BY_EXT = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
}

# SQL-предикаты валидных сигнатур (для быстрых запросов по всей таблице).
_PNG_SQL = "substr(tile_data,1,8) = X'89504E470D0A1A0A'"
_JPG_SQL = "substr(tile_data,1,3) = X'FFD8FF'"
_WEBP_SQL = (
    "substr(tile_data,1,4) = X'52494646' "
    "AND substr(tile_data,9,4) = X'57454250'"
)


def tile_format(data: bytes | bytearray | None) -> tuple[str, str] | None:
    """Возвращает (ext, mime) по сигнатуре тайла или None для не-картинки."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    raw = bytes(data[:12])
    if len(raw) >= 8 and raw[:8] == PNG_MAGIC:
        return "png", "image/png"
    if len(raw) >= 3 and raw[:3] == JPEG_MAGIC:
        return "jpg", "image/jpeg"
    if (
        len(raw) >= 12
        and raw[:4] == RIFF_MAGIC
        and raw[8:12] == WEBP_MAGIC
    ):
        return "webp", "image/webp"
    return None


def tile_mime(data: bytes | bytearray | None) -> str:
    """MIME тайла по сигнатуре; для не-картинки — image/png (заглушка)."""
    fmt = tile_format(data)
    return fmt[1] if fmt else "image/png"


def normalize_tile_ext(ext: str | None) -> str | None:
    """Нормализует расширение файла тайла: 'jpeg' -> 'jpg'."""
    if not ext:
        return None
    ext = ext.lower().lstrip(".")
    if ext in _FORMATS_BY_EXT:
        return _FORMATS_BY_EXT[ext][0]
    return None


def mime_for_ext(ext: str | None) -> str:
    norm = normalize_tile_ext(ext)
    return _MIME_BY_EXT.get(norm or "", "image/png")


def tile_content_type(data: bytes | bytearray) -> bytes:
    """Формат тайла по сигнатуре как HTTP Content-Type: bytes."""
    fmt = tile_format(data)
    mime = fmt[1] if fmt else "image/jpeg"
    return mime.encode("ascii")


def is_valid_tile_blob(data: bytes | bytearray | None) -> bool:
    """True, если blob — валидный тайл PNG/JPEG/WebP.

    Отделяет настоящие тайлы от «битых»: html-страниц ошибок (429/200 waf),
    пустых ответов и т.п., которые иногда приходят от тайл-серверов и не
    должны попадать в MBTiles. JPEG принимается, потому что часть топо-схем
    (например, Esri World Topo) отдаёт тайлы в JPEG.
    """
    return tile_format(data) is not None


class MapStore:
    """Хранилище тайлов в формате MBTiles.

    Аргументы:
        path: путь к файлу .mbtiles. Родительская директория создаётся
            только в режиме записи (read_only=False).
        read_only: открывать существующий файл только для чтения (не создаёт
            схему и не переводит БД в WAL — важно для чужих файлов).
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS metadata (
        name TEXT PRIMARY KEY,
        value TEXT
    );
    CREATE TABLE IF NOT EXISTS tiles (
        zoom_level INTEGER,
        tile_column INTEGER,
        tile_row INTEGER,
        tile_data BLOB,
        PRIMARY KEY (zoom_level, tile_column, tile_row)
    );
    """

    def __init__(self, path: str | Path, read_only: bool = False):
        self.path = Path(path)
        self._read_only = bool(read_only)
        self._invalid = False
        if self._read_only:
            if not self.path.is_file():
                self._invalid = True
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Не трогаем существующий файл (в т.ч. чужой экспорт) в __init__:
        # схема создаётся только для нового/пустого файла.
        try:
            empty = not self.path.exists() or self.path.stat().st_size == 0
            if empty:
                self._ensure_schema()
        except OSError:
            self._invalid = True
        except sqlite3.Error:
            self._invalid = True

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        if not self._read_only:
            conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def _session(self):
        """Соединение с коммитом и гарантированным закрытием (checkpoint WAL)."""
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._session() as conn:
            conn.executescript(self.SCHEMA)

    @staticmethod
    def _xyz_to_tms_row(z: int, y: int) -> int:
        """Преобразует XYZ y в TMS row для данного zoom."""
        return (2**z - 1) - y

    @staticmethod
    def _tms_to_xyz_row(z: int, row: int) -> int:
        """Преобразует TMS row в XYZ y."""
        return (2**z - 1) - row

    @staticmethod
    def _tile_source(conn: sqlite3.Connection) -> str | None:
        """Возвращает SQL-источник тайлов с колонками zoom/tile_row/tile_data.

        Поддерживает обычную таблицу/представление `tiles` и схему TileMill
        (`map` + `images`), если view `tiles` отсутствует.
        """
        objs = {
            (row[0], row[1])
            for row in conn.execute(
                "SELECT name, type FROM sqlite_master "
                "WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        names = {name for name, _type in objs}
        if "tiles" in names:
            return "tiles"
        if "map" in names and "images" in names:
            return (
                "(SELECT map.zoom_level AS zoom_level, "
                "map.tile_column AS tile_column, "
                "map.tile_row AS tile_row, "
                "images.tile_data AS tile_data "
                "FROM map JOIN images ON images.tile_id = map.tile_id)"
            )
        return None

    @staticmethod
    def _uses_xyz(conn: sqlite3.Connection) -> bool:
        try:
            row = conn.execute(
                "SELECT value FROM metadata WHERE name = 'scheme'"
            ).fetchone()
        except sqlite3.Error:
            return False
        return bool(row and str(row[0]).strip().lower() == "xyz")

    def set_metadata(self, name: str, value: str) -> None:
        with self._session() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO metadata(name, value) VALUES (?, ?)",
                (name, value),
            )

    def get_metadata(self, name: str) -> str | None:
        try:
            with self._session() as conn:
                row = conn.execute(
                    "SELECT value FROM metadata WHERE name = ?", (name,)
                ).fetchone()
                return row[0] if row else None
        except sqlite3.Error:
            return None

    def insert(self, z: int, x: int, y: int, data: bytes) -> None:
        """Вставляет один тайл (x,y в XYZ)."""
        row = self._xyz_to_tms_row(z, y)
        with self._session() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO tiles
                   (zoom_level, tile_column, tile_row, tile_data)
                   VALUES (?, ?, ?, ?)""",
                (z, x, row, data),
            )

    def insert_many(self, items: Iterable[tuple[int, int, int, bytes]]) -> int:
        """Batch-вставка тайлов. Каждый элемент: (z, x, y, data) в XYZ."""
        rows = []
        count = 0
        for z, x, y, data in items:
            rows.append((z, x, self._xyz_to_tms_row(z, y), data))
            count += 1
        if not rows:
            return 0
        with self._session() as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO tiles
                   (zoom_level, tile_column, tile_row, tile_data)
                   VALUES (?, ?, ?, ?)""",
                rows,
            )
        return count

    def set_minmax_zoom(self, zmin: int, zmax: int) -> None:
        """Сохраняет min/max zoom в metadata (стандарт MBTiles)."""
        self.set_metadata("minzoom", str(int(zmin)))
        self.set_metadata("maxzoom", str(int(zmax)))

    def get_minmax_zoom(
        self, default_zmin: int = 9, default_zmax: int = 15
    ) -> tuple[int, int]:
        """Возвращает (minzoom, maxzoom) из metadata или вычисляет из tiles."""
        zmin_str = self.get_metadata("minzoom")
        zmax_str = self.get_metadata("maxzoom")
        try:
            if zmin_str is not None and zmax_str is not None:
                return int(zmin_str), int(zmax_str)
        except ValueError:
            pass
        # Fallback: вычислить из таблицы tiles.
        try:
            with self._session() as conn:
                src = self._tile_source(conn)
                if src is None:
                    return default_zmin, default_zmax
                row = conn.execute(
                    f"SELECT MIN(zoom_level), MAX(zoom_level) FROM {src}"
                ).fetchone()
                if row and row[0] is not None:
                    return int(row[0]), int(row[1])
        except sqlite3.Error:
            pass
        return default_zmin, default_zmax

    def get(self, z: int, x: int, y: int) -> bytes | None:
        """Возвращает BLOB тайла (x,y в XYZ) или None если отсутствует."""
        try:
            with self._session() as conn:
                src = self._tile_source(conn)
                if src is None:
                    return None
                row = y if self._uses_xyz(conn) else self._xyz_to_tms_row(z, y)
                cur = conn.execute(
                    f"""SELECT tile_data FROM {src}
                       WHERE zoom_level = ? AND tile_column = ?
                         AND tile_row = ?""",
                    (z, x, row),
                )
                r = cur.fetchone()
                return r[0] if r else None
        except sqlite3.Error:
            return None

    def has(self, z: int, x: int, y: int) -> bool:
        """True, если по адресу лежит валидный тайл (PNG/JPEG/WebP).

        Для resume загрузки: тайлы с некорректным содержимым (например,
        HTML-страницы ошибок) считаются отсутствующими и перекачиваются.
        """
        data = self.get(z, x, y)
        return data is not None and is_valid_tile_blob(data)

    def count(self) -> int:
        try:
            with self._session() as conn:
                src = self._tile_source(conn)
                if src is None:
                    return 0
                row = conn.execute(f"SELECT COUNT(*) FROM {src}").fetchone()
                return row[0] if row else 0
        except sqlite3.Error:
            return 0

    def verify(self) -> dict:
        """Проверяет целостность хранилища.

        Возвращает dict:
            ok: bool
            tile_count: int
            metadata: dict с парами name->value
            formats: {"png": int, "jpg": int, "webp": int}
            errors: список строк с ошибками
        """
        errors: list[str] = []
        formats = {"png": 0, "jpg": 0, "webp": 0}
        if self._invalid:
            errors.append("file is not a valid database")
            return {
                "ok": False,
                "tile_count": 0,
                "metadata": {},
                "formats": formats,
                "errors": errors,
            }
        try:
            with self._session() as conn:
                names = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type IN ('table', 'view')"
                    ).fetchall()
                }
                src = self._tile_source(conn)
                if src is None:
                    errors.append("missing required tables")
                    return {
                        "ok": False,
                        "tile_count": 0,
                        "metadata": {},
                        "formats": formats,
                        "errors": errors,
                    }

                meta = {}
                if "metadata" in names:
                    meta = {
                        name: value
                        for name, value in conn.execute(
                            "SELECT name, value FROM metadata"
                        ).fetchall()
                    }
                row = conn.execute(
                    f"""SELECT COUNT(*),
                        COALESCE(SUM(CASE WHEN {_PNG_SQL} THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN {_JPG_SQL} THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN {_WEBP_SQL} THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN tile_data IS NULL THEN 1 ELSE 0 END), 0)
                        FROM {src}"""
                ).fetchone()
                count = int(row[0] or 0)
                formats = {
                    "png": int(row[1] or 0),
                    "jpg": int(row[2] or 0),
                    "webp": int(row[3] or 0),
                }
                nulls = int(row[4] or 0)
                valid = formats["png"] + formats["jpg"] + formats["webp"]
                invalid = max(0, count - nulls - valid)
                if nulls:
                    errors.append(f"{nulls} tiles with NULL tile_data")
                if invalid:
                    errors.append(
                        f"{invalid} tiles with non-tile data "
                        "(non-image: HTML/ошибка сервера) — перекачайте карту"
                    )
                return {
                    "ok": len(errors) == 0,
                    "tile_count": count,
                    "metadata": meta,
                    "formats": formats,
                    "errors": errors,
                }
        except sqlite3.Error as exc:
            errors.append(f"sqlite error: {exc}")
            return {
                "ok": False,
                "tile_count": 0,
                "metadata": {},
                "formats": formats,
                "errors": errors,
            }

    def dominant_format(self) -> str | None:
        """Наиболее частый формат тайлов ('png'|'jpg'|'webp') или None."""
        report = self.verify()
        if not report.get("ok"):
            return None
        formats = report.get("formats") or {}
        best = None
        best_n = 0
        for ext in ("png", "jpg", "webp"):
            n = int(formats.get(ext, 0))
            if n > best_n:
                best, best_n = ext, n
        return best

    def get_bbox_from_tiles(self) -> tuple[float, float, float, float] | None:
        """Приблизительный bbox (south, north, west, east) по тайлам.

        Объединение покрытия всех зумов; координаты Web Mercator.
        None, если тайлов нет или файл не читается.
        """
        try:
            with self._session() as conn:
                src = self._tile_source(conn)
                if src is None:
                    return None
                xyz = self._uses_xyz(conn)
                rows = conn.execute(
                    f"""SELECT zoom_level,
                          MIN(tile_column), MAX(tile_column),
                          MIN(tile_row), MAX(tile_row)
                        FROM {src}
                        GROUP BY zoom_level"""
                ).fetchall()
        except sqlite3.Error:
            return None
        if not rows:
            return None
        south = 90.0
        north = -90.0
        west = 180.0
        east = -180.0
        for z, xmin, xmax, rmin, rmax in rows:
            if z is None or xmin is None:
                continue
            z = int(z)
            n = 2**z
            xmin, xmax = int(xmin), int(xmax)
            rmin, rmax = int(rmin), int(rmax)
            if xyz:
                ymin_xyz, ymax_xyz = rmin, rmax
            else:
                ymin_xyz = self._tms_to_xyz_row(z, rmax)
                ymax_xyz = self._tms_to_xyz_row(z, rmin)
            w = xmin / n * 360.0 - 180.0
            e = (xmax + 1) / n * 360.0 - 180.0
            n_lat = self._y_to_lat(ymin_xyz, n)
            s_lat = self._y_to_lat(ymax_xyz + 1, n)
            south = min(south, s_lat)
            north = max(north, n_lat)
            west = min(west, w)
            east = max(east, e)
        if south > north or west > east:
            return None
        return (
            round(max(-85.051129, south), 6),
            round(min(85.051129, north), 6),
            round(max(-180.0, west), 6),
            round(min(180.0, east), 6),
        )

    @staticmethod
    def _y_to_lat(y: float, n: int) -> float:
        lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n)))
        return math.degrees(lat_rad)

    def list_tiles(self, z: int | None = None) -> list[tuple[int, int, int]]:
        """Возвращает список тайлов в формате (z, x, y_xyz)."""
        try:
            with self._session() as conn:
                src = self._tile_source(conn)
                if src is None:
                    return []
                xyz = self._uses_xyz(conn)
                sql = f"SELECT zoom_level, tile_column, tile_row FROM {src}"
                params: tuple = ()
                if z is not None:
                    sql += " WHERE zoom_level = ?"
                    params = (z,)
                sql += " ORDER BY zoom_level, tile_column, tile_row"
                return [
                    (
                        z_,
                        x,
                        row if xyz else self._tms_to_xyz_row(z_, row),
                    )
                    for z_, x, row in conn.execute(sql, params).fetchall()
                ]
        except sqlite3.Error:
            return []

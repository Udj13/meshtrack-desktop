"""Импорт заранее загруженных карт (чистый модуль, без Qt).

Поддерживаются:
- MBTiles (в т.ч. экспорт SASPlanet / QGIS / Global Mapper) с тайлами
  PNG/JPEG/WebP, неполными метаданными и схемой TileMill;
- папка тайлов XYZ `{z}/{x}/{y}.{png|jpg|jpeg|webp}` (упаковывается в MBTiles).

Исходный MBTiles не изменяется: по умолчанию он копируется в хранилище
приложения, либо подключается по месту (external, без копирования).
"""

from __future__ import annotations

import math
import os
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .i18n import tr as _
from .mapstore import (
    MapStore,
    normalize_tile_ext,
    tile_format,
)
from .settings import Settings

ProgressCallback = Callable[[int, int], None]

# Транслитерация для ASCII-безопасного map_id (используется в map:// URL).
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e",
    "ё": "e", "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya",
}


class MapImportError(Exception):
    """Ошибка импорта карты (сообщение пригодно для показа пользователю)."""


class MapImportCancelled(Exception):
    """Импорт отменён пользователем."""


@dataclass
class MapImportInfo:
    path: str
    kind: str  # "mbtiles" | "tiles_dir"
    name: str
    tile_count: int = 0
    zmin: int | None = None
    zmax: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    format: str | None = None
    formats: dict[str, int] = field(default_factory=dict)
    attribution: str | None = None
    size_bytes: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _parse_bbox(value: str | None) -> tuple[float, float, float, float] | None:
    if not value:
        return None
    parts = [p.strip() for p in str(value).split(",")]
    if len(parts) != 4:
        return None
    try:
        south, north, west, east = (float(p) for p in parts)
    except ValueError:
        return None
    if south >= north or west >= east:
        return None
    return south, north, west, east


def _dominant_format(formats: dict[str, int]) -> str | None:
    best, best_n = None, 0
    for ext in ("png", "jpg", "webp"):
        n = int(formats.get(ext, 0))
        if n > best_n:
            best, best_n = ext, n
    return best


def inspect_map_file(path: str | Path) -> MapImportInfo:
    """Проверяет MBTiles и возвращает сводку для импорта/UI."""
    p = Path(path)
    info = MapImportInfo(path=str(p), kind="mbtiles", name=p.stem)
    if not p.is_file():
        info.errors.append(_("Файл не найден"))
        return info
    try:
        info.size_bytes = p.stat().st_size
    except OSError:
        info.size_bytes = 0
    try:
        store = MapStore(p, read_only=True)
        report = store.verify()
        if not report.get("ok"):
            info.errors.extend(report.get("errors") or [_("Файл не является корректной картой")])
            info.tile_count = int(report.get("tile_count", 0))
            return info
        info.tile_count = int(report["tile_count"])
        if info.tile_count <= 0:
            info.errors.append(_("В карте нет тайлов"))
        m = report.get("metadata") or {}
        info.zmin, info.zmax = store.get_minmax_zoom()
        info.bbox = _parse_bbox(m.get("bbox"))
        if info.bbox is None:
            info.bbox = store.get_bbox_from_tiles()
            if info.bbox is not None:
                info.warnings.append(_("Границы карты вычислены по тайлам (bbox отсутствовал в метаданных)"))
        if info.bbox is None:
            info.warnings.append(_("Не удалось определить границы карты (bbox)"))
        info.formats = dict(report.get("formats") or {})
        fmt = normalize_tile_ext(m.get("format")) or _dominant_format(info.formats)
        info.format = fmt
        if fmt is None and info.tile_count > 0:
            info.errors.append(_("Не удалось определить формат тайлов"))
        info.attribution = (m.get("attribution") or "").strip() or None
        if (m.get("name") or "").strip():
            info.name = str(m["name"]).strip()
        if not m:
            info.warnings.append(_("Метаданные карты отсутствуют — используются вычисленные значения"))
    except Exception as exc:  # noqa: BLE001 - защита UI от любых ошибок чтения
        info.errors.append(_("Не удалось прочитать карту: {exc}").format(exc=exc))
    return info


def _iter_xyz_dir(root: Path):
    """Генерирует (z, x, y, path, ext) для папки тайлов XYZ.

    Структура: {z}/{x}/{y}.{png|jpg|jpeg|webp}. Посторонние файлы/папки
    игнорируются.
    """
    try:
        z_entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return
    for ze in z_entries:
        if not ze.is_dir() or not ze.name.isdigit():
            continue
        z = int(ze.name)
        if z > 30:
            continue
        try:
            x_entries = sorted(os.scandir(ze.path), key=lambda e: e.name)
        except OSError:
            continue
        for xe in x_entries:
            if not xe.is_dir() or not xe.name.isdigit():
                continue
            x = int(xe.name)
            if x >= 2**z:
                continue
            try:
                y_entries = sorted(os.scandir(xe.path), key=lambda e: e.name)
            except OSError:
                continue
            for ye in y_entries:
                if not ye.is_file():
                    continue
                stem, dot, ext = ye.name.partition(".")
                if not dot or not stem.isdigit():
                    continue
                y = int(stem)
                if y >= 2**z:
                    continue
                norm = normalize_tile_ext(ext)
                if norm is None:
                    continue
                yield z, x, y, Path(ye.path), norm


def _y_to_lat(y: float, n: int) -> float:
    lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n)))
    return math.degrees(lat_rad)


def inspect_tiles_dir(path: str | Path) -> MapImportInfo:
    """Проверяет папку тайлов XYZ и возвращает сводку для импорта."""
    root = Path(path)
    info = MapImportInfo(path=str(root), kind="tiles_dir", name=root.name or "map")
    if not root.is_dir():
        info.errors.append(_("Папка не найдена"))
        return info
    zoom_bounds: dict[int, list[int]] = {}
    formats: dict[str, int] = {}
    size_bytes = 0
    first_ext_checked: set[str] = set()
    bad_first: set[str] = set()
    for z, x, y, file_path, ext in _iter_xyz_dir(root):
        info.tile_count += 1
        formats[ext] = formats.get(ext, 0) + 1
        try:
            size_bytes += file_path.stat().st_size
        except OSError:
            pass
        if ext not in first_ext_checked:
            first_ext_checked.add(ext)
            try:
                head = file_path.read_bytes()[:12]
            except OSError:
                head = b""
            fmt = tile_format(head)
            if fmt is None or fmt[0] != ext:
                bad_first.add(ext)
        b = zoom_bounds.setdefault(z, [x, x, y, y])
        if x < b[0]:
            b[0] = x
        if x > b[1]:
            b[1] = x
        if y < b[2]:
            b[2] = y
        if y > b[3]:
            b[3] = y
    info.size_bytes = size_bytes
    info.formats = formats
    info.format = _dominant_format(formats)
    if info.tile_count <= 0:
        info.errors.append(_("В папке не найдено тайлов {z}/{x}/{y}"))
        return info
    if bad_first:
        info.warnings.append(
            _("Часть файлов не похожа на изображения: {exts}").format(
                exts=", ".join(sorted(bad_first))
            )
        )
    if len(formats) > 1:
        info.warnings.append(
            _("В папке смешаны форматы тайлов: {fmts}").format(
                fmts=", ".join(f"{k}×{v}" for k, v in sorted(formats.items()))
            )
        )
    info.zmin = min(zoom_bounds)
    info.zmax = max(zoom_bounds)
    south, north, west, east = 90.0, -90.0, 180.0, -180.0
    for z, (xmin, xmax, ymin, ymax) in zoom_bounds.items():
        n = 2**z
        south = min(south, _y_to_lat(ymax + 1, n))
        north = max(north, _y_to_lat(ymin, n))
        west = min(west, xmin / n * 360.0 - 180.0)
        east = max(east, (xmax + 1) / n * 360.0 - 180.0)
    info.bbox = (
        round(max(-85.051129, south), 6),
        round(min(85.051129, north), 6),
        round(max(-180.0, west), 6),
        round(min(180.0, east), 6),
    )
    return info


def inspect_map_path(path: str | Path) -> MapImportInfo:
    """Автоопределение: файл MBTiles или папка тайлов XYZ."""
    p = Path(path)
    if p.is_dir():
        return inspect_tiles_dir(p)
    return inspect_map_file(p)


def make_unique_map_id(name: str, maps_dir: str | Path, settings: Settings) -> str:
    """ASCII-безопасный уникальный id карты из имени/файла."""
    raw = (name or "").strip().lower()
    chars: list[str] = []
    for ch in raw:
        if ch in _TRANSLIT:
            chars.append(_TRANSLIT[ch])
        elif ch.isascii() and (ch.isalnum() or ch in "-_"):
            chars.append(ch)
        else:
            chars.append("_")
    base = "_".join(part for part in "".join(chars).split("_") if part)
    if not base:
        base = "map"
    base = base[:48].strip("_") or "map"

    maps_dir = Path(maps_dir)
    used = {str(m.get("id")) for m in settings.maps}
    if maps_dir.is_dir():
        used.update(p.stem for p in maps_dir.glob("*.mbtiles"))
    candidate = base
    i = 2
    while candidate in used or (maps_dir / f"{candidate}.mbtiles").exists():
        candidate = f"{base}_{i}"
        i += 1
    return candidate


def _copy_with_progress(
    source: Path,
    target: Path,
    progress: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> None:
    total = 0
    try:
        total = source.stat().st_size
    except OSError:
        total = 0
    tmp = target.with_name(f".{target.name}.tmp")
    copied = 0
    try:
        with source.open("rb") as src, tmp.open("wb") as dst:
            if progress is not None:
                progress(0, total)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise MapImportCancelled()
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
                copied += len(chunk)
                if progress is not None:
                    progress(copied, total)
        if cancel_event is not None and cancel_event.is_set():
            raise MapImportCancelled()
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _copy_with_backup(
    source: Path,
    target: Path,
    progress: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> None:
    """Консистентная копия SQLite (включая несохранённый WAL) через backup API."""
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        src = sqlite3.connect(source)
        try:
            dst = sqlite3.connect(tmp)
            try:
                def on_progress(status, remaining, total):
                    if cancel_event is not None and cancel_event.is_set():
                        raise MapImportCancelled()
                    if progress is not None and total:
                        progress(int(total - remaining), int(total))

                src.backup(dst, pages=256, progress=on_progress)
            finally:
                dst.close()
        finally:
            src.close()
        if cancel_event is not None and cancel_event.is_set():
            raise MapImportCancelled()
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _copy_mbtiles_consistent(
    source: Path,
    target: Path,
    progress: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> None:
    """Копирует MBTiles: обычным копированием или через SQLite backup при WAL."""
    wal = Path(f"{source}-wal")
    try:
        has_wal = wal.is_file() and wal.stat().st_size > 0
    except OSError:
        has_wal = False
    if has_wal:
        _copy_with_backup(source, target, progress, cancel_event)
    else:
        _copy_with_progress(source, target, progress, cancel_event)


def _normalize_copied_metadata(store: MapStore, display_name: str, info: MapImportInfo) -> None:
    """Дополняет метаданные копии (оригинал пользователя не меняется)."""
    store.set_metadata("name", display_name)
    if info.format:
        store.set_metadata("format", info.format)
    if info.attribution:
        store.set_metadata("attribution", info.attribution)
    if info.zmin is not None and info.zmax is not None:
        store.set_minmax_zoom(info.zmin, info.zmax)
    if info.bbox is not None:
        south, north, west, east = info.bbox
        store.set_metadata("bbox", f"{south},{north},{west},{east}")
    store.set_metadata("complete", "1")


def import_map_file(
    path: str | Path,
    maps_dir: str | Path,
    settings: Settings,
    name: str | None = None,
    copy: bool = True,
    activate: bool = True,
    progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Импортирует MBTiles. Возвращает id карты.

    copy=True — копирует файл в maps_dir (атомарно) и дополняет метаданные
    копии; copy=False — подключает файл по месту (external, исходник не
    изменяется). Ошибки -> MapImportError, отмена -> MapImportCancelled.
    """
    source = Path(path).expanduser().resolve()
    info = inspect_map_file(source)
    if info.errors:
        raise MapImportError("\n".join(info.errors))

    maps_dir = Path(maps_dir)
    maps_dir.mkdir(parents=True, exist_ok=True)
    display_name = (name or info.name or source.stem).strip() or source.stem
    map_id = make_unique_map_id(display_name, maps_dir, settings)

    extra: dict = {
        "format": info.format,
        "attribution": info.attribution,
        "imported": True,
    }
    if info.bbox is not None:
        extra.update(
            south=info.bbox[0],
            north=info.bbox[1],
            west=info.bbox[2],
            east=info.bbox[3],
        )
    if info.zmin is not None:
        extra["zmin"] = info.zmin
    if info.zmax is not None:
        extra["zmax"] = info.zmax

    if copy:
        target = maps_dir / f"{map_id}.mbtiles"
        _copy_mbtiles_consistent(source, target, progress, cancel_event)
        try:
            store = MapStore(target)
            _normalize_copied_metadata(store, display_name, info)
        except Exception:
            try:
                target.unlink()
            except OSError:
                pass
            raise
        file_path = target
    else:
        file_path = source
        extra["external"] = True

    settings.add_map(map_id, display_name, str(file_path), **extra)
    if activate:
        settings.active_map_id = map_id
    settings.save()
    return map_id


def import_tiles_dir(
    path: str | Path,
    maps_dir: str | Path,
    settings: Settings,
    name: str | None = None,
    activate: bool = True,
    progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Упаковывает папку тайлов XYZ в MBTiles в maps_dir и регистрирует карту."""
    source = Path(path).expanduser().resolve()
    info = inspect_tiles_dir(source)
    if info.errors:
        raise MapImportError("\n".join(info.errors))

    maps_dir = Path(maps_dir)
    maps_dir.mkdir(parents=True, exist_ok=True)
    display_name = (name or info.name or source.name).strip() or source.name
    map_id = make_unique_map_id(display_name, maps_dir, settings)
    target = maps_dir / f"{map_id}.mbtiles"

    store = MapStore(target)
    store.set_metadata("name", display_name)
    store.set_metadata("format", info.format or "png")
    store.set_metadata("version", "1.1")
    if info.zmin is not None and info.zmax is not None:
        store.set_minmax_zoom(info.zmin, info.zmax)
    if info.bbox is not None:
        south, north, west, east = info.bbox
        store.set_metadata("bbox", f"{south},{north},{west},{east}")
    if info.attribution:
        store.set_metadata("attribution", info.attribution)

    total = info.tile_count
    done = 0
    stored = 0
    batch: list[tuple[int, int, int, bytes]] = []
    try:
        if progress is not None:
            progress(0, total)
        for z, x, y, file_path, _ext in _iter_xyz_dir(source):
            if cancel_event is not None and cancel_event.is_set():
                raise MapImportCancelled()
            done += 1
            try:
                data = file_path.read_bytes()
            except OSError:
                data = b""
            if tile_format(data) is not None:
                batch.append((z, x, y, data))
            if len(batch) >= 500:
                stored += store.insert_many(batch)
                batch = []
            if progress is not None:
                progress(done, total)
        if batch:
            stored += store.insert_many(batch)
        if stored <= 0:
            raise MapImportError(_("В папке нет корректных тайлов"))
        store.set_metadata("complete", "1")
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise

    extra: dict = {
        "format": info.format,
        "attribution": info.attribution,
        "imported": True,
    }
    if info.bbox is not None:
        extra.update(
            south=info.bbox[0],
            north=info.bbox[1],
            west=info.bbox[2],
            east=info.bbox[3],
        )
    if info.zmin is not None:
        extra["zmin"] = info.zmin
    if info.zmax is not None:
        extra["zmax"] = info.zmax
    settings.add_map(map_id, display_name, str(target), **extra)
    if activate:
        settings.active_map_id = map_id
    settings.save()
    return map_id


def format_size(num_bytes: int | float | None) -> str:
    """Человекочитаемый размер (без зависимости от Qt/downloader)."""
    if not num_bytes or num_bytes <= 0:
        return "0 B"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"

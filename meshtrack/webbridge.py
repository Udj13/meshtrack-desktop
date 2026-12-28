"""Мост Python ↔ JS через QWebChannel.

Python-сторона принимает позицию и испускает сигнал `positionReceived`,
который транслируется в JS через `pushPosition`. В Фазе 3 добавлены:
- запрос треков `getTrack` из JS;
- сигнал/метод `historyCleared` для очистки истории.
"""

import json
import math
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot


class WebBridge(QObject):
    """Мост Python↔JS (QWebChannel).

    pushPosition — приём/выдача позиции; trackShown — сигнал о смене
    видимости трека (вызывается из JS).
    """

    positionReceived = Signal(dict)
    historyCleared = Signal()
    activeMapChanged = Signal(str)
    activeMapViewRequested = Signal()
    trackShown = Signal(str, bool)
    viewChanged = Signal(float, float, int)

    def __init__(self, repo=None, settings=None, parent=None):
        super().__init__(parent)
        self._repo = repo
        self._settings = settings
        # Текущая карта на стороне JS: активную карту переключаем/центрируем
        # только при реальной смене id, а не при каждом открытии менеджера.
        self._current_map_id = self._resolve_active_map_id()
        # Последние известные позиции (восстановленные из истории при старте).
        # MainWindow заполняет их до загрузки страницы; JS забирает списком.
        self.restored_positions: list[dict] = []

    @Slot(dict)
    def pushPosition(self, position: dict):
        """JS может вызывать bridge.pushPosition(pos) — пробрасываем дальше."""
        self.positionReceived.emit(position)

    @Slot(str, bool)
    def setTrackShown(self, tracker_id: str, shown: bool):
        """JS сообщает о переключении видимости трека (для индикатора)."""
        self.trackShown.emit(tracker_id, shown)

    @Slot(str, float, float, result=str)
    def getTrack(self, tracker_id: str, ts_from: float, ts_to: float) -> str:
        """Возвращает трек как JSON {"points": [...]}."""
        if self._repo is None:
            return json.dumps({"points": []})
        try:
            pts = self._repo.points(
                tracker_id,
                ts_from=ts_from if ts_from >= 0 else None,
                ts_to=ts_to if ts_to >= 0 else None,
            )
            return json.dumps({"points": pts})
        except Exception:
            return json.dumps({"points": [], "error": "query failed"})

    @Slot(result=str)
    def getColorMode(self) -> str:
        """Текущий режим раскраски треков."""
        if self._settings is None:
            return "palette"
        return self._settings.track_color_mode

    def _resolve_active_map_id(self) -> str:
        """Id активной карты (active_map_id или первая карта по умолчанию)."""
        if self._settings is None:
            return ""
        active = self._settings.active_map_id
        if active is None:
            active = self._settings.default_map_id()
        return active or ""

    @Slot(result=str)
    def getActiveMapId(self) -> str:
        """Id активной карты для URL map://{id}/{z}/{x}/{y}.png.

        Пустая строка означает «активной карты нет» (слой очищается).
        """
        return self._resolve_active_map_id()

    @Slot(result=str)
    def getActiveMapAttribution(self) -> str:
        """Строка атрибуции активной карты (из конфига или метаданных MBTiles)."""
        map_id = self._resolve_active_map_id()
        if not map_id:
            return ""
        record = self._settings.get_map(map_id) or {}
        attr = record.get("attribution")
        if attr:
            return str(attr)
        path = self._settings.get_map_path(map_id)
        if not path:
            return ""
        try:
            from .mapstore import MapStore

            store = MapStore(path, read_only=True)
            return store.get_metadata("attribution") or ""
        except Exception:
            return ""

    @staticmethod
    def _parse_bbox(value) -> tuple[float, float, float, float] | None:
        """Разбирает bbox MBTiles ('south,north,west,east') в кортеж."""
        if not value:
            return None
        parts = [p.strip() for p in str(value).split(",")]
        if len(parts) != 4:
            return None
        try:
            south, north, west, east = (float(p) for p in parts)
        except ValueError:
            return None
        if not all(math.isfinite(v) for v in (south, north, west, east)):
            return None
        if south >= north or west >= east:
            return None
        if south < -90.0 or north > 90.0 or west < -180.0 or east > 180.0:
            return None
        return south, north, west, east

    def _active_map_bbox(self) -> tuple[float, float, float, float] | None:
        """bbox активной карты: из MBTiles (или по тайлам), затем из конфига."""
        map_id = self._resolve_active_map_id()
        if not map_id:
            return None
        record = {}
        get_map = getattr(self._settings, "get_map", None)
        if callable(get_map):
            try:
                record = get_map(map_id) or {}
            except Exception:
                record = {}
        path = self._settings.get_map_path(map_id)
        if path and Path(path).is_file():
            try:
                from .mapstore import MapStore

                store = MapStore(path, read_only=True)
                if not store._invalid:
                    bbox = self._parse_bbox(store.get_metadata("bbox"))
                    if bbox is None:
                        bbox = store.get_bbox_from_tiles()
                    if bbox is not None:
                        return bbox
            except Exception:
                pass
        if record:
            try:
                south = float(record["south"])
                north = float(record["north"])
                west = float(record["west"])
                east = float(record["east"])
                return self._parse_bbox(f"{south},{north},{west},{east}")
            except (KeyError, TypeError, ValueError):
                return None
        return None

    @Slot(result=str)
    def getActiveMapBounds(self) -> str:
        """bbox активной карты как JSON [[south, west], [north, east]].

        Пустая строка — границ нет (JS оставляет текущий вид).
        """
        bbox = self._active_map_bbox()
        if bbox is None:
            return ""
        south, north, west, east = bbox
        return json.dumps([[south, west], [north, east]])

    @Slot(result=str)
    def getRestoredPositions(self) -> str:
        """Возвращает восстановленные из истории позиции трекеров (JSON).

        JS вызывает после подключения QWebChannel, чтобы сразу показать
        известные маркеры до прихода живых пакетов.
        """
        return json.dumps(self.restored_positions)

    @Slot(str)
    def setActiveMapId(self, map_id: str):
        """Устанавливает активную карту и уведомляет JS при её смене."""
        map_id = map_id or ""
        if self._settings is not None:
            self._settings.active_map_id = map_id
        previous = self._current_map_id
        self._current_map_id = map_id
        if map_id != previous:
            self.activeMapChanged.emit(map_id)

    @Slot()
    def showActiveMap(self):
        """Просит JS перейти к области (bbox) активной карты."""
        self.activeMapViewRequested.emit()

    @Slot(float, float, int)
    def reportView(self, lat: float, lon: float, zoom: int):
        """Leaflet сообщает центр и зум карты после moveend/load.

        MainWindow сверяет их с bbox/z-диапазоном активной карты и при
        несовпадении показывает подсказку в статус-баре.
        """
        self.viewChanged.emit(lat, lon, int(zoom))

    @Slot(result=int)
    def getMinZoom(self) -> int:
        """Минимальный zoom активной карты."""
        return self._map_zoom_range()[0]

    @Slot(result=int)
    def getMaxZoom(self) -> int:
        """Максимальный zoom активной карты."""
        return self._map_zoom_range()[1]

    def _map_zoom_range(self) -> tuple[int, int]:
        map_id = self._resolve_active_map_id()
        if not map_id:
            return 9, 15
        path = self._settings.get_map_path(map_id)
        if not path:
            return 9, 15
        try:
            from .mapstore import MapStore

            store = MapStore(path, read_only=True)
            return store.get_minmax_zoom()
        except Exception:
            return 9, 15

    @Slot()
    def clearHistory(self):
        """Очищает все позиции в БД и сигнализирует JS."""
        if self._repo is not None:
            self._repo.clear_all_positions()
        self.historyCleared.emit()

    @Slot(str, result=str)
    def echo(self, value: str) -> str:
        """Простая тестовая точка для проверки канала."""
        return value

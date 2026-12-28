"""UI импорта заранее загруженных карт (Qt): подтверждение, прогресс, ошибки."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from .i18n import tr as _
from .map_import import (
    MapImportCancelled,
    MapImportError,
    MapImportInfo,
    format_size,
    import_map_file,
    import_tiles_dir,
    inspect_map_file,
    inspect_tiles_dir,
)
from .settings import Settings

logger = logging.getLogger(__name__)


class ImportThread(QThread):
    """Фоновый импорт/копирование карты."""

    progress = Signal(int, int)
    finished_ok = Signal(str)
    error = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        info: MapImportInfo,
        settings: Settings,
        maps_dir: Path,
        name: str,
        copy: bool,
        parent=None,
    ):
        super().__init__(parent)
        self.info = info
        self.settings = settings
        self.maps_dir = Path(maps_dir)
        self.map_name = name
        self.copy = copy
        self.cancel_event = threading.Event()

    def run(self):
        def on_progress(done: int, total: int):
            self.progress.emit(done, total)

        try:
            if self.info.kind == "tiles_dir":
                map_id = import_tiles_dir(
                    self.info.path,
                    self.maps_dir,
                    self.settings,
                    name=self.map_name,
                    activate=True,
                    progress=on_progress,
                    cancel_event=self.cancel_event,
                )
            else:
                map_id = import_map_file(
                    self.info.path,
                    self.maps_dir,
                    self.settings,
                    name=self.map_name,
                    copy=self.copy,
                    activate=True,
                    progress=on_progress,
                    cancel_event=self.cancel_event,
                )
            self.finished_ok.emit(map_id)
        except MapImportCancelled:
            self.cancelled.emit()
        except MapImportError as exc:
            self.error.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Импорт карты упал")
            self.error.emit(_("Ошибка импорта: {exc}").format(exc=exc))

    def cancel(self):
        self.cancel_event.set()


class MapImportDialog(QDialog):
    """Подтверждение импорта: имя карты, параметры, режим копирования."""

    def __init__(self, info: MapImportInfo, parent=None):
        super().__init__(parent)
        self._info = info
        self.setWindowTitle(_("Импорт карты"))
        self.resize(520, 360)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._name_edit = QLineEdit(info.name)
        form.addRow(_("Название:"), self._name_edit)
        layout.addLayout(form)

        bbox_txt = "—"
        if info.bbox is not None:
            s, n, w, e = info.bbox
            bbox_txt = f"{s:.4f}, {n:.4f} / {w:.4f}, {e:.4f}"
        zoom_txt = (
            f"{info.zmin}–{info.zmax}"
            if info.zmin is not None and info.zmax is not None
            else "—"
        )
        details = [
            _("Файл: {path}").format(path=info.path),
            _("Размер: {size}").format(size=format_size(info.size_bytes)),
            _("Тайлов: {n}").format(n=info.tile_count),
            _("Формат: {fmt}").format(fmt=(info.format or "—").upper()),
            _("Зум: {z}").format(z=zoom_txt),
            _("Область: {bbox}").format(bbox=bbox_txt),
        ]
        if info.attribution:
            details.append(_("Атрибуция: {attr}").format(attr=info.attribution))
        if info.warnings:
            details.append("")
            details.extend(f"⚠ {w}" for w in info.warnings)
        self._details_label = QLabel("\n".join(details))
        self._details_label.setWordWrap(True)
        self._details_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self._details_label)

        self._in_place_check = QCheckBox(_("Оставить файл на месте (не копировать)"))
        self._in_place_check.setToolTip(
            _("Файл останется по текущему пути; удаление карты из приложения не удалит файл.")
        )
        if info.kind == "tiles_dir":
            self._in_place_check.setChecked(False)
            self._in_place_check.setEnabled(False)
            self._in_place_check.setToolTip(_("Папка тайлов будет упакована в MBTiles в хранилище приложения."))
        else:
            self._in_place_check.setChecked(False)
        layout.addWidget(self._in_place_check)
        layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(_("Импортировать"))
        buttons.button(QDialogButtonBox.Cancel).setText(_("Отмена"))
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_accept(self):
        if not self._name_edit.text().strip():
            QMessageBox.warning(self, _("Импорт карты"), _("Введите название карты"))
            return
        self.accept()

    def map_name(self) -> str:
        return self._name_edit.text().strip()

    def copy_file(self) -> bool:
        if self._info.kind == "tiles_dir":
            return True
        return not self._in_place_check.isChecked()


class ImportProgressDialog(QDialog):
    """Прогресс импорта с отменой; закрывается только по завершении потока."""

    def __init__(self, thread: ImportThread, parent=None):
        super().__init__(parent)
        self._thread = thread
        self.setWindowTitle(_("Импорт карты"))
        self.resize(420, 150)
        self._bar = QProgressBar()
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._status = QLabel(_("Подготовка…"))
        self._cancel_btn = QPushButton(_("Отменить"))
        self._cancel_btn.clicked.connect(self._cancel)
        layout = QVBoxLayout(self)
        layout.addWidget(self._bar)
        layout.addWidget(self._status)
        layout.addWidget(self._cancel_btn)
        self.result: dict = {"map_id": None, "error": None, "cancelled": False}
        thread.progress.connect(self._on_progress)
        thread.finished_ok.connect(self._on_ok)
        thread.error.connect(self._on_error)
        thread.cancelled.connect(self._on_cancelled)

    def _on_ok(self, map_id: str):
        self.result["map_id"] = map_id
        self.accept()

    def _on_error(self, msg: str):
        self.result["error"] = msg
        self.accept()

    def _on_cancelled(self):
        self.result["cancelled"] = True
        self.accept()

    def _on_progress(self, done: int, total: int):
        if total > 0:
            self._bar.setRange(0, 100)
            self._bar.setValue(max(0, min(100, int(done * 100 / total))))
            self._status.setText(
                _("Импорт… {done} / {total}").format(done=done, total=total)
            )
        else:
            self._bar.setRange(0, 0)

    def _cancel(self):
        if self._thread.isRunning():
            self._cancel_btn.setEnabled(False)
            self._status.setText(_("Отмена…"))
            self._thread.cancel()

    def reject(self):
        # Закрытие крестиком/Esc = отмена импорта, а не мгновенный выход.
        self._cancel()

    def closeEvent(self, event):
        if self._thread.isRunning():
            event.ignore()
            self._cancel()
        else:
            super().closeEvent(event)


def import_path_interactive(
    path: str | Path,
    settings: Settings,
    maps_dir: Path,
    parent=None,
) -> str | None:
    """Импорт указанного пути с подтверждением и прогрессом.

    Возвращает id импортированной карты (она становится активной) или None.
    """
    p = Path(path)
    info = inspect_tiles_dir(p) if p.is_dir() else inspect_map_file(p)
    if not info.ok:
        QMessageBox.warning(
            parent,
            _("Импорт карты"),
            _("Не удалось импортировать карту:\n{errors}").format(
                errors="\n".join(info.errors)
            ),
        )
        return None

    dlg = MapImportDialog(info, parent=parent)
    if dlg.exec() != QDialog.Accepted:
        return None

    thread = ImportThread(
        info, settings, maps_dir, dlg.map_name(), dlg.copy_file(), parent=parent
    )
    progress = ImportProgressDialog(thread, parent=parent)
    thread.start()
    progress.exec()
    if thread.isRunning():
        thread.wait(3000)
    result = progress.result

    if result["map_id"]:
        logger.info(
            "Импортирована карта %s из %s (%s, тайлов=%s, формат=%s)",
            result["map_id"],
            info.path,
            info.kind,
            info.tile_count,
            info.format,
        )
        return result["map_id"]
    if result["error"]:
        QMessageBox.warning(
            parent,
            _("Импорт карты"),
            _("Не удалось импортировать карту:\n{errors}").format(
                errors=result["error"]
            ),
        )
    return None


def pick_mbtiles_and_import(settings: Settings, maps_dir: Path, parent=None) -> str | None:
    """Диалог выбора MBTiles и импорт."""
    path, _selected = QFileDialog.getOpenFileName(
        parent,
        _("Импорт карты"),
        "",
        _("Карты MBTiles (*.mbtiles *.MBTILES);;Все файлы (*)"),
    )
    if not path:
        return None
    return import_path_interactive(path, settings, maps_dir, parent=parent)


def pick_tiles_dir_and_import(settings: Settings, maps_dir: Path, parent=None) -> str | None:
    """Диалог выбора папки тайлов и импорт."""
    path = QFileDialog.getExistingDirectory(parent, _("Импорт папки тайлов"))
    if not path:
        return None
    return import_path_interactive(path, settings, maps_dir, parent=parent)

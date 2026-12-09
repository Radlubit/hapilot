"""Всплывающее окно с предложением установить новое обновление HAPilot Client."""

from __future__ import annotations

import threading
import webbrowser
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

try:
    from updater import (
        UpdateInfo,
        download_update,
        launch_installer_and_restart,
    )
except ImportError:
    from hapilot_client.updater import (
        UpdateInfo,
        download_update,
        launch_installer_and_restart,
    )


class UpdateAvailableDialog(QDialog):
    """Окно уведомления о выходе новой версии с автоматической установкой."""

    sig_progress = Signal(object, object)
    sig_ready = Signal(str)
    sig_failed = Signal(str)

    def __init__(
        self,
        info: UpdateInfo,
        is_windows: bool,
        on_request_quit: Callable[[], None] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._info = info
        self._is_windows = is_windows
        self._on_request_quit = on_request_quit
        self._cancel = threading.Event()
        self._busy = False

        self.setWindowTitle(f"Доступно обновление HAPilot Client v{info.latest_version}")
        self.setMinimumSize(460, 320 if info.release_notes else 200)
        self.setWindowFlag(Qt.WindowType.Window, True)

        self.sig_progress.connect(self._on_progress)
        self.sig_ready.connect(self._on_ready)
        self.sig_failed.connect(self._on_failed)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        size_hint = ""
        if info.asset_size > 0:
            size_mb = info.asset_size / (1024 * 1024)
            size_hint = f" · {size_mb:.1f} МБ"

        lbl_title = QLabel(
            f"<b style='font-size:14px;'>Доступна новая версия HAPilot Client v{info.latest_version}</b><br>"
            f"<span style='color:#666;'>Установлена: v{info.current_version}{size_hint}</span>"
        )
        lbl_title.setWordWrap(True)
        root.addWidget(lbl_title)

        if info.release_notes:
            lbl_notes_hdr = QLabel("Что нового:")
            lbl_notes_hdr.setStyleSheet("font-weight: bold;")
            root.addWidget(lbl_notes_hdr)

            self.txt_notes = QPlainTextEdit()
            self.txt_notes.setReadOnly(True)
            self.txt_notes.setPlainText(info.release_notes)
            self.txt_notes.setMaximumHeight(220)
            root.addWidget(self.txt_notes)

        hint_text = (
            "Приложение скачает установщик, закроется, покажет ход установки и замены файлов, а затем запустится снова."
            if is_windows
            else "Приложение скачает .deb пакет, закроется, запросит пароль администратора для установки и запустится снова."
        )
        lbl_hint = QLabel(hint_text)
        lbl_hint.setWordWrap(True)
        lbl_hint.setStyleSheet("color: #555; font-size: 11px;")
        root.addWidget(lbl_hint)

        self.pb_download = QProgressBar()
        self.pb_download.setRange(0, 100)
        self.pb_download.setTextVisible(True)
        self.pb_download.hide()
        root.addWidget(self.pb_download)

        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet("color: #666; font-size: 11px;")
        self.lbl_status.hide()
        root.addWidget(self.lbl_status)

        btn_row = QHBoxLayout()

        self.btn_github = QPushButton("Открыть на GitHub")
        self.btn_github.clicked.connect(self._open_github)
        if not info.release_url:
            self.btn_github.hide()
        btn_row.addWidget(self.btn_github)

        btn_row.addStretch()

        self.btn_later = QPushButton("Позже")
        self.btn_later.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_later)

        self.btn_update = QPushButton(f"Обновить до v{info.latest_version}")
        self.btn_update.setStyleSheet(
            "QPushButton { background-color: #0b8043; color: white; font-weight: bold; padding: 5px 14px; }"
            "QPushButton:disabled { background-color: #9aa0a6; color: #f1f3f4; }"
        )
        self.btn_update.setDefault(True)
        self.btn_update.clicked.connect(self._start_download)
        if not info.can_auto_update:
            self.btn_update.hide()
        btn_row.addWidget(self.btn_update)

        root.addLayout(btn_row)

    def reject(self) -> None:
        if self._busy:
            self._cancel.set()
        super().reject()

    def closeEvent(self, event) -> None:
        if self._busy:
            self._cancel.set()
        super().closeEvent(event)

    def _open_github(self) -> None:
        if self._info.release_url:
            webbrowser.open(self._info.release_url)

    def _start_download(self) -> None:
        if self._busy or not self._info.can_auto_update:
            return

        self._busy = True
        self._cancel.clear()
        self.btn_update.setEnabled(False)
        self.btn_later.setText("Отмена")
        self.pb_download.setRange(0, 100 if self._info.asset_size > 0 else 0)
        self.pb_download.setValue(0)
        self.pb_download.show()
        self.lbl_status.setStyleSheet("color: #1a73e8; font-size: 11px;")
        self.lbl_status.setText(f"Загрузка {self._info.asset_name}...")
        self.lbl_status.show()

        def _worker() -> None:
            def _on_prog(done: int, total: int) -> None:
                try:
                    self.sig_progress.emit(done, total)
                except RuntimeError:
                    pass

            try:
                path = download_update(
                    self._info,
                    progress_cb=_on_prog,
                    cancel_event=self._cancel,
                )
                try:
                    self.sig_ready.emit(str(path))
                except RuntimeError:
                    pass
            except Exception as exc:
                try:
                    self.sig_failed.emit(str(exc))
                except RuntimeError:
                    pass

        threading.Thread(target=_worker, name="hapilot-startup-update-dl", daemon=True).start()

    def _on_progress(self, downloaded: int, total: int) -> None:
        mb_done = downloaded / (1024 * 1024)
        if total > 0:
            pct = min(100, int(downloaded * 100 / total))
            mb_total = total / (1024 * 1024)
            self.pb_download.setRange(0, 100)
            self.pb_download.setValue(pct)
            self.lbl_status.setText(f"Загрузка: {mb_done:.1f} / {mb_total:.1f} МБ ({pct}%)")
        else:
            self.pb_download.setRange(0, 0)
            self.lbl_status.setText(f"Загрузка: {mb_done:.1f} МБ...")

    def _on_failed(self, err: str) -> None:
        self._busy = False
        self.pb_download.hide()
        self.btn_later.setText("Позже")
        self.btn_update.setEnabled(True)
        self.lbl_status.setStyleSheet("color: #d93025; font-size: 11px;")
        self.lbl_status.setText(f"Ошибка обновления: {err}")
        self.lbl_status.show()

    def _on_ready(self, path_str: str) -> None:
        self.pb_download.setRange(0, 100)
        self.pb_download.setValue(100)
        self.lbl_status.setStyleSheet("color: #0b8043; font-weight: bold; font-size: 11px;")
        self.lbl_status.setText("Запуск установщика и перезапуск HAPilot Client...")
        self.lbl_status.show()

        ok, err = launch_installer_and_restart(Path(path_str))
        if not ok:
            self._on_failed(err)
            return

        self._busy = False
        self.accept()
        if self._on_request_quit is not None:
            QTimer.singleShot(150, self._on_request_quit)
        else:
            app = QApplication.instance()
            if app is not None:
                QTimer.singleShot(150, app.quit)

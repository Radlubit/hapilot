#!/usr/bin/env python3
"""HAPilot Client — кроссплатформенный клиент Home Assistant для Ubuntu и Windows."""

import os
import sys

if sys.platform != "win32":
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
else:
    os.environ.setdefault(
        "QTWEBENGINE_CHROMIUM_FLAGS",
        "--disable-features=CalculateNativeWinOcclusion",
    )

import argparse
import faulthandler
import gc
import json
import logging
import platform
import re
import shutil
import socket
import threading
import urllib.parse
import webbrowser
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import yaml
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSystemTrayIcon,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from backends import IS_WINDOWS, get_backend
from browser_ext import detect_installed_browsers, install_for_browser, prepare_extension_files
from mqtt_client import DesktopMQTTClient, slugify
from site_bridge import BRIDGE_PORT, BrowserSiteBridge

IPC_NAME = "hapilot-ipc-v1"

if IS_WINDOWS:
    BASE_DIR = Path(os.environ.get("APPDATA", Path.home())) / "HAPilot"
else:
    BASE_DIR = Path.home() / ".config" / "hapilot"

CONFIG_PATH = BASE_DIR / "config.yaml"
WEB_STORAGE_DIR = BASE_DIR / "webprofile"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "hapilot.log"
CRASH_FILE = LOG_DIR / "crash.log"
NOISY_LOGGERS = ("comtypes", "paho", "urllib3")

log = logging.getLogger("hapilot")
_CRASH_FH = None

COMMON_APP_PRESETS = [
    "Discord",
    "Telegram",
    "Zoom",
    "OBS Studio",
    "Skype",
    "Microsoft Teams",
    "Google Chrome",
    "Firefox",
    "Yandex Browser",
    "Microsoft Edge",
]

COMMON_SITE_PRESETS = [
    "discord.com",
    "meet.google.com",
    "telemost.yandex.ru",
    "zoom.us",
    "web.telegram.org",
    "teams.microsoft.com",
    "vk.com",
    "twitch.tv",
    "salutejazz.ru",
    "ktalk.ru",
]

PERMISSION_TREE = [
    (
        "Передача данных и телеметрии на сервер",
        [
            ("allow_media_state", "Состояние медиаплеера, трека и громкости"),
            ("allow_artwork", "Обложки треков и превью видео"),
            ("allow_audio_outputs", "Список аудиовыходов ПК"),
            ("allow_activity", "Датчик активности пользователя"),
            ("allow_lock_state", "Датчик блокировки экрана"),
            ("allow_mic_state", "Датчик использования микрофона"),
            ("allow_cam_state", "Датчик использования веб-камеры"),
            ("allow_battery", "Батарея ноутбука (уровень и зарядка)"),
            (
                "Телеметрия состояния ПК",
                [
                    ("allow_cpu", "Загрузка процессора (CPU, %)"),
                    ("allow_ram", "Использование памяти (RAM, %)"),
                    ("allow_disk", "Использование системного диска (%)"),
                    ("allow_temp", "Температура процессора (°C, если доступна)"),
                    ("allow_uptime", "Время работы системы (Uptime)"),
                ],
            ),
        ],
    ),
    (
        "Управление компьютером с сервера",
        [
            (
                "Питание и сеанс",
                [
                    ("allow_shutdown", "Выключение ПК"),
                    ("allow_reboot", "Перезагрузка ПК"),
                    ("allow_suspend", "Перевод ПК в спящий режим"),
                    ("allow_lock", "Блокировка экрана текущего сеанса"),
                ],
            ),
            (
                "Медиа и звук",
                [
                    ("allow_media_control", "Воспроизведение, пауза, переключение и перемотка"),
                    ("allow_volume_control", "Изменение громкости и Mute"),
                    ("allow_output_switch", "Переключение аудиовыходов"),
                ],
            ),
            (
                "Уведомления и ссылки",
                [
                    ("allow_notifications", "Приём уведомлений и интерактивных кнопок"),
                    ("allow_open_url", "Открытие веб-ссылок на ПК"),
                ],
            ),
        ],
    ),
]


def resource_path(name: str) -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / name
    here = Path(__file__).resolve().parent
    if (here / name).exists():
        return here / name
    return here.parent / name


def read_version() -> str:
    vf = resource_path("VERSION")
    return vf.read_text(encoding="utf-8").strip() if vf.exists() else "1.0.0"


APP_VERSION = read_version()

try:
    from updater import (
        UpdateInfo,
        check_latest_release,
        diagnose_update_connection,
        download_update,
        launch_installer_and_restart,
    )
    from update_dialog import UpdateAvailableDialog
except ImportError:
    from hapilot_client.updater import (
        UpdateInfo,
        check_latest_release,
        diagnose_update_connection,
        download_update,
        launch_installer_and_restart,
    )
    from hapilot_client.update_dialog import UpdateAvailableDialog

GITHUB_REPO = "Radlubit/hapilot"


def _silence_noisy_loggers() -> None:
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def apply_log_level(debug: bool) -> None:
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    for h in root.handlers:
        h.setLevel(level)
    _silence_noisy_loggers()
    log.info("Уровень логирования: %s", "DEBUG" if debug else "INFO")


def setup_logging(debug: bool = False) -> None:
    global _CRASH_FH
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    level = logging.DEBUG if debug else logging.INFO
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(threadName)s] %(name)s: %(message)s"
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)

    fh = RotatingFileHandler(
        LOG_FILE,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    fh.setLevel(level)
    root.addHandler(fh)

    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        sh.setLevel(level)
        root.addHandler(sh)

    _silence_noisy_loggers()

    try:
        if CRASH_FILE.exists() and CRASH_FILE.stat().st_size > 1024 * 1024:
            CRASH_FILE.unlink(missing_ok=True)
        _CRASH_FH = open(CRASH_FILE, "a", encoding="utf-8", buffering=1)
        _CRASH_FH.write(
            f"\n=== Session start {datetime.now().isoformat(timespec='seconds')} "
            f"(v{APP_VERSION}, pid={os.getpid()}) ===\n"
        )
        faulthandler.enable(file=_CRASH_FH, all_threads=True)
    except Exception as exc:
        log.warning("Не удалось включить faulthandler: %s", exc)

    def _sys_excepthook(exc_type, exc_value, exc_tb) -> None:
        log.critical("Необработанное исключение в главном потоке", exc_info=(exc_type, exc_value, exc_tb))

    def _thread_excepthook(args) -> None:
        tname = getattr(args.thread, "name", "unknown")
        log.critical(
            "Необработанное исключение в потоке %s",
            tname,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook

    log.info(
        "=== Запуск HAPilot Client v%s | OS=%s %s | Python=%s | PID=%d ===",
        APP_VERSION,
        platform.system(),
        platform.release(),
        platform.python_version(),
        os.getpid(),
    )


def default_config() -> dict:
    return {
        "ha_url": "",
        "dashboard_path": "/",
        "device_name": socket.gethostname(),
        "autostart": True,
        "debug_log": False,
        "check_updates_on_start": True,
        "mqtt": {
            "host": "",
            "port": 1883,
            "tls": False,
            "tls_insecure": False,
            "username": "",
            "password": "",
            "prefix": "hapilot",
        },
        "window": {
            "width": 460,
            "height": 740,
            "zoom": 0.95,
            "hide_on_blur": True,
            "start_hidden": True,
            "detached": False,
            "hide_tray_icon": False,
        },
        "activity": {
            "idle_timeout_sec": 300,
            "ignore_while_media_playing": True,
            "reset_timer_after_media": True,
            "inactive_when_locked": True,
        },
        "calls": {
            "monitor_mic": True,
            "monitor_camera": True,
            "app_filter_enabled": True,
            "app_filter_mode": "exclude",
            "app_filter_list": ["Discord"],
            "app_known_items": list(COMMON_APP_PRESETS),
            "site_filter_enabled": True,
            "site_filter_mode": "exclude",
            "site_filter_list": ["discord.com"],
            "site_known_items": list(COMMON_SITE_PRESETS),
        },
        "permissions": {
            "telemetry_interval_sec": 15,
            "allow_media_state": True,
            "allow_artwork": True,
            "allow_audio_outputs": True,
            "allow_activity": True,
            "allow_lock_state": True,
            "allow_mic_state": True,
            "allow_cam_state": True,
            "allow_battery": True,
            "allow_cpu": True,
            "allow_ram": True,
            "allow_disk": True,
            "allow_temp": True,
            "allow_uptime": True,
            "allow_shutdown": True,
            "allow_reboot": True,
            "allow_suspend": True,
            "allow_lock": True,
            "allow_media_control": True,
            "allow_volume_control": True,
            "allow_output_switch": True,
            "allow_notifications": True,
            "allow_open_url": True,
        },
    }


def migrate_legacy_profile() -> list[str]:
    """Одноразовый перенос настроек и веб-сессии из предыдущей версии клиента."""
    notes: list[str] = []
    if CONFIG_PATH.exists():
        return notes

    if IS_WINDOWS:
        old_dir = Path(os.environ.get("APPDATA", Path.home())) / "HA-Desktop"
    else:
        old_dir = Path.home() / ".config" / "ha-desktop"

    old_cfg_path = old_dir / "config.yaml"
    if not old_cfg_path.is_file():
        return notes

    try:
        BASE_DIR.mkdir(parents=True, exist_ok=True)
        data = yaml.safe_load(old_cfg_path.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict):
            mcfg = data.get("mqtt")
            if isinstance(mcfg, dict):
                old_prefix = str(mcfg.get("prefix", "")).strip().strip("/")
                if not old_prefix or old_prefix == "ha_desktop":
                    mcfg["prefix"] = "hapilot"
            CONFIG_PATH.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            if not IS_WINDOWS:
                os.chmod(CONFIG_PATH, 0o600)
            notes.append(f"Конфигурация перенесена из {old_cfg_path} (mqtt.prefix -> hapilot)")

        old_web = old_dir / "webprofile"
        if old_web.is_dir() and not WEB_STORAGE_DIR.exists():
            try:
                shutil.copytree(
                    old_web,
                    WEB_STORAGE_DIR,
                    ignore=shutil.ignore_patterns("cache", "Cache", "Code Cache", "GPUCache", "*LOCK*", "*.tmp"),
                    ignore_dangling_symlinks=True,
                )
                notes.append("Сессия браузера Home Assistant перенесена в новый профиль")
            except Exception as exc:
                notes.append(f"Не удалось перенести webprofile (войдите в HA заново): {exc}")

        if IS_WINDOWS:
            try:
                import winreg

                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Run",
                    0,
                    winreg.KEY_SET_VALUE,
                ) as key:
                    winreg.DeleteValue(key, "HADesktop")
                notes.append("Старая запись автозапуска Windows отключена")
            except OSError:
                pass
        else:
            try:
                old_auto = Path.home() / ".config" / "autostart" / "ha-desktop.desktop"
                old_sys = Path("/etc/xdg/autostart/ha-desktop.desktop")
                if old_sys.exists():
                    old_auto.parent.mkdir(parents=True, exist_ok=True)
                    old_auto.write_text("[Desktop Entry]\nType=Application\nHidden=true\n", encoding="utf-8")
                    notes.append("Системный автозапуск предыдущей версии отключён")
                elif old_auto.exists():
                    old_auto.unlink(missing_ok=True)
                    notes.append("Пользовательский автозапуск предыдущей версии удалён")
            except OSError:
                pass
    except Exception as exc:
        notes.append(f"Ошибка автомиграции старого профиля: {exc}")

    return notes


def load_config() -> dict | None:
    if not CONFIG_PATH.exists():
        return None
    data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    cfg = default_config()
    nested_keys = ("mqtt", "window", "activity", "calls", "permissions")
    for k, v in data.items():
        if k not in nested_keys:
            cfg[k] = v
    for nk in nested_keys:
        if isinstance(data.get(nk), dict):
            cfg[nk].update(data[nk])
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    if not IS_WINDOWS:
        os.chmod(CONFIG_PATH, 0o600)


class NotificationToast(QFrame):
    """Интерактивное всплывающее уведомление с произвольными кнопками (резервный вариант)."""

    def __init__(self, title: str, message: str, urgency: str, actions: list[dict], on_click, on_close):
        super().__init__(None)
        self._on_close = on_close
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setFixedWidth(360)

        border = "#d93025" if urgency == "critical" else "#18bcf2"
        self.setStyleSheet(
            f"NotificationToast {{ background: #22252a; border: 1px solid {border}; border-radius: 10px; }}"
            "QLabel { color: #f1f3f4; background: transparent; }"
            "QPushButton { background: #32363d; color: #f1f3f4; border: 1px solid #4a505a; "
            "border-radius: 6px; padding: 6px 10px; font-size: 12px; }"
            "QPushButton:hover { background: #18bcf2; color: #111; border-color: #18bcf2; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        hdr = QHBoxLayout()
        lbl_title = QLabel(f"<b>{title}</b>")
        lbl_title.setWordWrap(True)
        btn_x = QPushButton("×")
        btn_x.setFixedSize(24, 24)
        btn_x.setStyleSheet("QPushButton { padding: 0; border: none; background: transparent; font-size: 16px; }")
        btn_x.clicked.connect(self.dismiss)
        hdr.addWidget(lbl_title, 1)
        hdr.addWidget(btn_x, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(hdr)

        if message:
            lbl_msg = QLabel(message)
            lbl_msg.setWordWrap(True)
            lbl_msg.setStyleSheet("color: #cfd4dc;")
            root.addWidget(lbl_msg)

        if actions:
            btn_row = QHBoxLayout()
            btn_row.setSpacing(6)
            for act in actions:
                aid = str(act.get("action", "")).strip()
                atitle = str(act.get("title") or aid).strip()
                aurl = str(act.get("url", "")).strip()
                if not aid:
                    continue
                b = QPushButton(atitle)
                b.clicked.connect(lambda _=False, i=aid, t=atitle, u=aurl: self._trigger(on_click, i, t, u))
                btn_row.addWidget(b)
            root.addLayout(btn_row)

        self.adjustSize()
        timeout_ms = 25000 if urgency == "critical" else 15000
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)
        self._timer.start(timeout_ms)

    def _trigger(self, on_click, action_id: str, title: str, url: str) -> None:
        self._timer.stop()
        on_click(action_id, title, url)
        self.dismiss()

    def dismiss(self) -> None:
        self._timer.stop()
        self.hide()
        self._on_close(self)
        self.deleteLater()


class BrowserExtDialog(QDialog):
    """Окно выбора установленных браузеров и установки расширения HAPilot Bridge."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Установка расширения HAPilot Bridge")
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        lbl_info = QLabel(
            "Обнаруженные на этом ПК браузеры (отметьте нужные для установки моста определения сайтов):"
        )
        lbl_info.setWordWrap(True)
        root.addWidget(lbl_info)

        self._browsers = detect_installed_browsers()
        self._prepared: dict[str, Path | None] | None = None
        try:
            self._prepared = prepare_extension_files(BASE_DIR)
        except Exception as exc:
            self._prep_err = str(exc)
        else:
            self._prep_err = ""

        has_signed_ff = bool(self._prepared and self._prepared.get("firefox_signed_xpi"))

        self.list_browsers = QListWidget()
        self.list_browsers.setMaximumHeight(180)
        for br in self._browsers:
            if br["engine"] == "firefox":
                mode_hint = "автоустановка (.xpi подписан)" if has_signed_ff else "через about:debugging"
            else:
                mode_hint = "распакованное (chrome://extensions)"
            li = QListWidgetItem(f"{br['name']}  —  {mode_hint}")
            li.setFlags(li.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            li.setCheckState(Qt.CheckState.Checked)
            li.setData(Qt.ItemDataRole.UserRole, br)
            self.list_browsers.addItem(li)

        if not self._browsers:
            li = QListWidgetItem("Установленные поддерживаемые браузеры не найдены")
            li.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list_browsers.addItem(li)
        root.addWidget(self.list_browsers)

        btn_row = QHBoxLayout()
        self.btn_install = QPushButton("Установить в выбранные браузеры")
        self.btn_install.setEnabled(bool(self._browsers and self._prepared))
        self.btn_install.clicked.connect(self._run_install)
        btn_open_dir = QPushButton("Открыть папку расширения")
        btn_open_dir.setEnabled(bool(self._prepared))
        btn_open_dir.clicked.connect(self._open_folder)
        btn_row.addWidget(self.btn_install)
        btn_row.addWidget(btn_open_dir)
        root.addLayout(btn_row)

        self.lbl_log = QLabel(self._prep_err or "")
        self.lbl_log.setWordWrap(True)
        self.lbl_log.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_log.setStyleSheet("color: #555; font-size: 11px;")
        root.addWidget(self.lbl_log)

        lbl_note = QLabel(
            "Примечание: для постоянной автоматической установки в стандартный Firefox Release "
            "подпишите файл <code>hapilot-firefox-unsigned.xpi</code> (из папки расширения) "
            "на <b>addons.mozilla.org</b> в режиме <i>On your own (Unlisted)</i> и сохраните его как "
            "<code>hapilot_bridge/signed.xpi</code> перед пересборкой."
        )
        lbl_note.setWordWrap(True)
        lbl_note.setStyleSheet("color: #777; font-size: 11px;")
        root.addWidget(lbl_note)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.accept)
        root.addWidget(btns)

    def _open_folder(self) -> None:
        if self._prepared and self._prepared.get("root"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._prepared["root"])))

    def _run_install(self) -> None:
        if not self._prepared:
            return
        lines: list[str] = []
        last_clip: Path | None = None
        need_folder = False

        for i in range(self.list_browsers.count()):
            item = self.list_browsers.item(i)
            br = item.data(Qt.ItemDataRole.UserRole)
            if not br or item.checkState() != Qt.CheckState.Checked:
                continue
            ok, msg, clip_path = install_for_browser(br, self._prepared)
            mark = "✓" if ok else "✕"
            lines.append(f"{mark} <b>{br['name']}:</b> {msg}")
            if clip_path is not None:
                last_clip = clip_path
                need_folder = True

        if last_clip is not None:
            QApplication.clipboard().setText(str(last_clip))
        if need_folder and self._prepared.get("root"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._prepared["root"])))

        self.lbl_log.setText("<br>".join(lines) if lines else "Ни один браузер не выбран.")


class CheckableFilterWidget(QGroupBox):
    """Независимый блок фильтрации с выключателем, режимом и списком выбора галочками."""

    def __init__(
        self,
        title: str,
        enable_label: str,
        enabled: bool,
        mode: str,
        checked_items: list[str],
        known_items: list[str],
        add_prompt: str,
        scan_btn_text: str | None = None,
        scan_callback=None,
    ):
        super().__init__(title)
        self._add_prompt = add_prompt
        self._scan_callback = scan_callback

        lay = QVBoxLayout(self)
        lay.setSpacing(6)

        self.chk_enabled = QCheckBox(enable_label)
        self.chk_enabled.setChecked(enabled)
        lay.addWidget(self.chk_enabled)

        self.body = QWidget()
        blay = QVBoxLayout(self.body)
        blay.setContentsMargins(0, 0, 0, 0)
        blay.setSpacing(6)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Режим:"))
        self.cb_mode = QComboBox()
        self.cb_mode.addItem("Исключать отмеченные", "exclude")
        self.cb_mode.addItem("Учитывать только отмеченные", "include")
        self.cb_mode.setCurrentIndex(max(0, self.cb_mode.findData(mode)))
        mode_row.addWidget(self.cb_mode, 1)
        blay.addLayout(mode_row)

        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("Поиск по списку...")
        self.ed_search.textChanged.connect(self._apply_search)
        blay.addWidget(self.ed_search)

        self.list_widget = QListWidget()
        self.list_widget.setMinimumHeight(130)
        self.list_widget.setMaximumHeight(170)
        blay.addWidget(self.list_widget)

        btn_row = QHBoxLayout()
        if scan_btn_text and scan_callback:
            btn_scan = QPushButton(scan_btn_text)
            btn_scan.clicked.connect(self._on_scan)
            btn_row.addWidget(btn_scan)

        btn_add = QPushButton("+ Добавить")
        btn_add.clicked.connect(self._on_add)
        btn_del = QPushButton("Удалить")
        btn_del.clicked.connect(self._on_delete)
        btn_row.addWidget(btn_add)
        btn_row.addWidget(btn_del)
        blay.addLayout(btn_row)

        lay.addWidget(self.body)
        self.chk_enabled.toggled.connect(self.body.setEnabled)
        self.body.setEnabled(enabled)

        self._populate(known_items, checked_items)

    def _populate(self, known_items: list[str], checked_items: list[str]) -> None:
        checked_low = {c.strip().lower() for c in checked_items if c.strip()}
        merged: dict[str, str] = {}
        for item in list(checked_items) + list(known_items):
            s = str(item).strip()
            if s and s.lower() not in merged:
                merged[s.lower()] = s

        ordered = sorted(
            merged.values(),
            key=lambda x: (0 if x.lower() in checked_low else 1, x.lower()),
        )
        self.list_widget.clear()
        for text in ordered:
            li = QListWidgetItem(text)
            li.setFlags(li.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            li.setCheckState(Qt.CheckState.Checked if text.lower() in checked_low else Qt.CheckState.Unchecked)
            self.list_widget.addItem(li)

    def add_items(self, new_items: list[str], check: bool = False) -> None:
        existing = {self.list_widget.item(i).text().lower() for i in range(self.list_widget.count())}
        for raw in new_items:
            s = str(raw).strip()
            if not s or s.lower() in existing:
                continue
            existing.add(s.lower())
            li = QListWidgetItem(s)
            li.setFlags(li.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            li.setCheckState(Qt.CheckState.Checked if check else Qt.CheckState.Unchecked)
            if check:
                self.list_widget.insertItem(0, li)
            else:
                self.list_widget.addItem(li)
        self._apply_search(self.ed_search.text())

    def _apply_search(self, query: str) -> None:
        q = query.strip().lower()
        for i in range(self.list_widget.count()):
            it = self.list_widget.item(i)
            it.setHidden(bool(q) and q not in it.text().lower())

    def _on_scan(self) -> None:
        if self._scan_callback:
            items = self._scan_callback() or []
            self.add_items(items, check=False)

    def _on_add(self) -> None:
        text, ok = QInputDialog.getText(self, "Добавить элемент", self._add_prompt)
        if ok and text.strip():
            clean = re.sub(r"^https?://", "", text.strip()).split("/")[0] if "." in text and " " not in text.strip() else text.strip()
            self.add_items([clean], check=True)

    def _on_delete(self) -> None:
        row = self.list_widget.currentRow()
        if row >= 0:
            self.list_widget.takeItem(row)

    def get_state(self) -> tuple[bool, str, list[str], list[str]]:
        checked: list[str] = []
        all_items: list[str] = []
        for i in range(self.list_widget.count()):
            it = self.list_widget.item(i)
            txt = it.text().strip()
            if not txt:
                continue
            all_items.append(txt)
            if it.checkState() == Qt.CheckState.Checked:
                checked.append(txt)
        return (
            self.chk_enabled.isChecked(),
            self.cb_mode.currentData() or "exclude",
            checked,
            all_items,
        )


class SettingsDialog(QDialog):
    sig_update_checked = Signal(object)
    sig_update_progress = Signal(object, object)
    sig_update_ready = Signal(str)
    sig_update_failed = Signal(str)
    sig_diag_ready = Signal(str)

    def __init__(
        self,
        cfg: dict,
        backend,
        site_bridge,
        first_run: bool = False,
        on_request_quit=None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Первичная настройка HAPilot" if first_run else "Настройки HAPilot Client")
        self.setMinimumSize(580, 620)
        self._base_cfg = cfg
        self._backend = backend
        self._site_bridge = site_bridge
        self._on_request_quit = on_request_quit
        self._perm_items: dict[str, QTreeWidgetItem] = {}

        self._update_info: UpdateInfo | None = None
        self._update_cancel = threading.Event()
        self._update_busy = False
        self.sig_update_checked.connect(self._on_update_checked)
        self.sig_update_progress.connect(self._on_update_progress)
        self.sig_update_ready.connect(self._on_update_ready)
        self.sig_update_failed.connect(self._on_update_failed)
        self.sig_diag_ready.connect(self._on_diag_ready)

        root = QVBoxLayout(self)
        tabs = QTabWidget()
        root.addWidget(tabs)

        # --- Вкладка 1: Home Assistant ---
        t_ha = QWidget()
        f_ha = QFormLayout(t_ha)
        self.ed_url = QLineEdit(cfg.get("ha_url", ""))
        self.ed_url.setPlaceholderText("http://192.168.1.100:8123 или https://ha.example.com")
        self.ed_name = QLineEdit(cfg.get("device_name") or socket.gethostname())
        self.ed_path = QLineEdit(cfg.get("dashboard_path", "/"))
        self.chk_autostart = QCheckBox("Запускать автоматически при входе в систему")
        self.chk_autostart.setChecked(bool(cfg.get("autostart", True)))
        f_ha.addRow("Адрес сервера HA:", self.ed_url)
        f_ha.addRow("Имя этого ПК:", self.ed_name)
        f_ha.addRow("Стартовая панель:", self.ed_path)
        f_ha.addRow(self.chk_autostart)
        tabs.addTab(t_ha, "Home Assistant")

        # --- Вкладка 2: MQTT ---
        mcfg = cfg.get("mqtt", {})
        t_mq = QWidget()
        f_mq = QFormLayout(t_mq)

        self.ed_mhost = QLineEdit(mcfg.get("host", ""))
        self.ed_mhost.setPlaceholderText("IP или домен брокера (пусто = хост сервера HA)")

        self.sp_mport = QSpinBox()
        self.sp_mport.setRange(1, 65535)
        self.sp_mport.setValue(int(mcfg.get("port", 8883 if mcfg.get("tls", False) else 1883)))

        self.chk_mtls = QCheckBox("Использовать защищённое соединение (MQTTS / TLS)")
        self.chk_mtls.setChecked(bool(mcfg.get("tls", False)))
        self.chk_mtls.toggled.connect(self._on_tls_toggled)

        self.chk_mtls_insecure = QCheckBox("Не проверять SSL-сертификат MQTT (для самоподписанных)")
        self.chk_mtls_insecure.setChecked(bool(mcfg.get("tls_insecure", False)))
        self.chk_mtls_insecure.setEnabled(self.chk_mtls.isChecked())

        self.ed_muser = QLineEdit(mcfg.get("username", ""))
        self.ed_mpass = QLineEdit(mcfg.get("password", ""))
        self.ed_mpass.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_mprefix = QLineEdit(mcfg.get("prefix", "hapilot"))

        self.lbl_hint = QLabel()
        self._update_slug_hint(self.ed_name.text())
        self.ed_name.textChanged.connect(self._update_slug_hint)

        f_mq.addRow("Хост MQTT:", self.ed_mhost)
        f_mq.addRow("Порт:", self.sp_mport)
        f_mq.addRow(self.chk_mtls)
        f_mq.addRow(self.chk_mtls_insecure)
        f_mq.addRow("Логин MQTT:", self.ed_muser)
        f_mq.addRow("Пароль MQTT:", self.ed_mpass)
        f_mq.addRow("Префикс топиков:", self.ed_mprefix)
        f_mq.addRow(self.lbl_hint)
        tabs.addTab(t_mq, "MQTT")

        # --- Вкладка 3: Объединённая «Активность и созвоны» ---
        scroll_act = QScrollArea()
        scroll_act.setWidgetResizable(True)
        scroll_act.setFrameShape(QFrame.Shape.NoFrame)
        t_act = QWidget()
        v_act = QVBoxLayout(t_act)
        v_act.setSpacing(10)

        acfg = cfg.get("activity", {})
        gb_idle = QGroupBox("Активность за компьютером")
        f_idle = QFormLayout(gb_idle)
        self.sp_idle = QSpinBox()
        self.sp_idle.setRange(10, 7200)
        self.sp_idle.setSingleStep(30)
        self.sp_idle.setSuffix(" сек")
        self.sp_idle.setValue(int(acfg.get("idle_timeout_sec", 300)))

        self.chk_ignore_media = QCheckBox("Игнорировать простой, пока играет медиа (видео / музыка)")
        self.chk_ignore_media.setChecked(bool(acfg.get("ignore_while_media_playing", True)))

        self.chk_reset_after_media = QCheckBox("Начинать отсчёт простоя заново после паузы / окончания медиа")
        self.chk_reset_after_media.setChecked(bool(acfg.get("reset_timer_after_media", True)))

        self.chk_inactive_locked = QCheckBox("Считать неактивным сразу при блокировке экрана")
        self.chk_inactive_locked.setChecked(bool(acfg.get("inactive_when_locked", True)))

        f_idle.addRow("Порог неактивности:", self.sp_idle)
        f_idle.addRow(self.chk_ignore_media)
        f_idle.addRow(self.chk_reset_after_media)
        f_idle.addRow(self.chk_inactive_locked)
        v_act.addWidget(gb_idle)

        ccfg = cfg.get("calls", {})
        gb_av = QGroupBox("Мониторинг микрофона и веб-камеры")
        v_av = QVBoxLayout(gb_av)
        av_row = QHBoxLayout()
        self.chk_mon_mic = QCheckBox("Отслеживать микрофон")
        self.chk_mon_mic.setChecked(bool(ccfg.get("monitor_mic", True)))
        self.chk_mon_cam = QCheckBox("Отслеживать веб-камеру")
        self.chk_mon_cam.setChecked(bool(ccfg.get("monitor_camera", True)))
        av_row.addWidget(self.chk_mon_mic)
        av_row.addWidget(self.chk_mon_cam)
        av_row.addStretch()
        v_av.addLayout(av_row)

        live_row = QHBoxLayout()
        btn_live = QPushButton("Проверить сейчас (приложения и сайты)")
        btn_live.clicked.connect(self._scan_live_av)
        btn_ext = QPushButton("Установить HAPilot Bridge в браузеры...")
        btn_ext.clicked.connect(self._open_browser_ext_dialog)
        live_row.addWidget(btn_live)
        live_row.addWidget(btn_ext)
        v_av.addLayout(live_row)

        self.lbl_live_av = QLabel("")
        self.lbl_live_av.setWordWrap(True)
        self.lbl_live_av.setStyleSheet("color: #666; font-size: 11px;")
        v_av.addWidget(self.lbl_live_av)
        v_act.addWidget(gb_av)

        self.w_app_filter = CheckableFilterWidget(
            title="Список приложений (независимый фильтр)",
            enable_label="Включить фильтр приложений",
            enabled=bool(ccfg.get("app_filter_enabled", True)),
            mode=str(ccfg.get("app_filter_mode", "exclude")),
            checked_items=list(ccfg.get("app_filter_list") or []),
            known_items=list(ccfg.get("app_known_items") or COMMON_APP_PRESETS),
            add_prompt="Имя приложения или процесса (например, Discord или obs):",
            scan_btn_text="Загрузить с ПК",
            scan_callback=self._backend.get_available_apps,
        )
        v_act.addWidget(self.w_app_filter)

        self.w_site_filter = CheckableFilterWidget(
            title="Список сайтов в браузере (независимый фильтр)",
            enable_label="Включить фильтр сайтов",
            enabled=bool(ccfg.get("site_filter_enabled", True)),
            mode=str(ccfg.get("site_filter_mode", "exclude")),
            checked_items=list(ccfg.get("site_filter_list") or []),
            known_items=list(ccfg.get("site_known_items") or COMMON_SITE_PRESETS),
            add_prompt="Домен сайта (например, discord.com или meet.google.com):",
            scan_btn_text="Подхватить активные",
            scan_callback=self._collect_current_sites,
        )
        v_act.addWidget(self.w_site_filter)
        v_act.addStretch()

        scroll_act.setWidget(t_act)
        tabs.addTab(scroll_act, "Активность и созвоны")

        # --- Вкладка 4: Дерево разрешений ---
        pcfg = cfg.get("permissions", {})
        t_perm = QWidget()
        v_perm = QVBoxLayout(t_perm)

        lbl_pinfo = QLabel("Выберите, какие данные отправлять на сервер и чем Home Assistant может управлять на этом ПК:")
        lbl_pinfo.setWordWrap(True)
        v_perm.addWidget(lbl_pinfo)

        self.tree_perms = QTreeWidget()
        self.tree_perms.setHeaderHidden(True)
        self._build_permission_tree(pcfg)
        self.tree_perms.expandAll()
        v_perm.addWidget(self.tree_perms, 1)

        tel_row = QHBoxLayout()
        tel_row.addWidget(QLabel("Интервал обновления телеметрии ПК:"))
        self.sp_tel_int = QSpinBox()
        self.sp_tel_int.setRange(5, 300)
        self.sp_tel_int.setSingleStep(5)
        self.sp_tel_int.setSuffix(" сек")
        self.sp_tel_int.setValue(int(pcfg.get("telemetry_interval_sec", 15)))
        tel_row.addWidget(self.sp_tel_int)
        tel_row.addStretch()
        v_perm.addLayout(tel_row)
        tabs.addTab(t_perm, "Разрешения")

        # --- Вкладка 5: Окно ---
        wcfg = cfg.get("window", {})
        t_win = QWidget()
        f_win = QFormLayout(t_win)
        self.sp_w = QSpinBox()
        self.sp_w.setRange(320, 1920)
        self.sp_w.setValue(int(wcfg.get("width", 460)))
        self.sp_h = QSpinBox()
        self.sp_h.setRange(360, 1440)
        self.sp_h.setValue(int(wcfg.get("height", 740)))
        self.sp_z = QDoubleSpinBox()
        self.sp_z.setRange(0.5, 1.5)
        self.sp_z.setSingleStep(0.05)
        self.sp_z.setValue(float(wcfg.get("zoom", 0.95)))
        self.chk_blur = QCheckBox("Скрывать закреплённое окно при клике вне его")
        self.chk_blur.setChecked(bool(wcfg.get("hide_on_blur", True)))
        self.chk_hidden = QCheckBox("Запускать свёрнутым в трей")
        self.chk_hidden.setChecked(bool(wcfg.get("start_hidden", True)))
        self.chk_hide_tray = QCheckBox("Скрыть иконку Qt в трее (если включено расширение GNOME)")
        self.chk_hide_tray.setChecked(bool(wcfg.get("hide_tray_icon", False)))
        f_win.addRow("Ширина (px):", self.sp_w)
        f_win.addRow("Высота (px):", self.sp_h)
        f_win.addRow("Масштаб:", self.sp_z)
        f_win.addRow(self.chk_blur)
        f_win.addRow(self.chk_hidden)
        if not IS_WINDOWS:
            f_win.addRow(self.chk_hide_tray)
        tabs.addTab(t_win, "Окно")

        # --- Вкладка 6: О программе ---
        t_about = QWidget()
        v_about = QVBoxLayout(t_about)
        v_about.setAlignment(Qt.AlignmentFlag.AlignTop)
        v_about.setSpacing(12)

        hdr_about = QHBoxLayout()
        lbl_ico = QLabel()
        pix = QPixmap(str(resource_path("icon.svg")))
        if not pix.isNull():
            lbl_ico.setPixmap(pix.scaled(64, 64, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        hdr_about.addWidget(lbl_ico, 0, Qt.AlignmentFlag.AlignTop)

        lbl_head = QLabel(
            f"<h2 style='margin:0;'>HAPilot Client</h2>"
            f"<p style='margin:2px 0 0 0; color:#666;'>Версия {APP_VERSION} • {self._backend.os_name}</p>"
            f"<p style='margin:2px 0 0 0; color:#666;'>Проект полностью создан при помощи ИИ (Radlubit + Google AI)</p>"
        )
        lbl_head.setWordWrap(True)
        hdr_about.addWidget(lbl_head, 1)
        v_about.addLayout(hdr_about)

        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        v_about.addWidget(line)

        ext_status = "подключено" if (self._site_bridge and self._site_bridge.has_extension_connected()) else "не подключено"
        bridge_status = f"127.0.0.1:{BRIDGE_PORT} ({ext_status})" if (self._site_bridge and self._site_bridge.is_running()) else "отключён"

        lbl_desc = QLabel(
            "<p>HAPilot Client — кроссплатформенный клиент-компаньон для Home Assistant (Ubuntu / Windows): "
            "панель управления в трее, медиаплеер с обложками и аудиовыходами, контроль активности "
            "и созвонов, телеметрия ПК, интерактивные уведомления и удалённое управление по MQTT / MQTTS.</p>"
            f"<p style='color:#666; font-size:11px;'>"
            f"Конфигурация: <code>{CONFIG_PATH}</code><br>"
            f"Журнал отладки: <code>{LOG_FILE}</code><br>"
            f"Журнал сбоев: <code>{CRASH_FILE}</code><br>"
            f"Мост расширений браузера: <code>{bridge_status}</code>"
            "</p>"
        )
        lbl_desc.setWordWrap(True)
        lbl_desc.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v_about.addWidget(lbl_desc)

        log_row = QHBoxLayout()
        self.chk_debug_log = QCheckBox("Подробный журнал отладки (DEBUG)")
        self.chk_debug_log.setChecked(bool(cfg.get("debug_log", False)))
        btn_logs = QPushButton("Открыть папку логов")
        btn_logs.clicked.connect(self._open_logs_folder)
        log_row.addWidget(self.chk_debug_log)
        log_row.addStretch()
        log_row.addWidget(btn_logs)
        v_about.addLayout(log_row)

        self.chk_check_updates_start = QCheckBox("Проверять обновления при запуске")
        self.chk_check_updates_start.setChecked(bool(cfg.get("check_updates_on_start", True)))
        v_about.addWidget(self.chk_check_updates_start)

        upd_row = QHBoxLayout()
        self.btn_check_update = QPushButton("Проверить обновления")
        self.btn_check_update.clicked.connect(self._check_updates_async)

        self.btn_diag_update = QPushButton("Диагностика")
        self.btn_diag_update.setToolTip("Проверить прокси, DNS, маршруты к GitHub и сессии медиаплеера")
        self.btn_diag_update.clicked.connect(self._run_diagnostics_async)

        self.btn_install_update = QPushButton("Обновить")
        self.btn_install_update.setStyleSheet(
            "QPushButton { background-color: #0b8043; color: white; font-weight: bold; padding: 4px 12px; }"
            "QPushButton:disabled { background-color: #9aa0a6; color: #f1f3f4; }"
        )
        self.btn_install_update.clicked.connect(self._start_auto_update)
        self.btn_install_update.hide()

        self.btn_open_release = QPushButton("Открыть на GitHub")
        self.btn_open_release.clicked.connect(self._open_release_page)
        self.btn_open_release.hide()

        upd_row.addWidget(self.btn_check_update)
        upd_row.addWidget(self.btn_diag_update)
        upd_row.addWidget(self.btn_install_update)
        upd_row.addWidget(self.btn_open_release)
        upd_row.addStretch()
        v_about.addLayout(upd_row)

        self.pb_update = QProgressBar()
        self.pb_update.setRange(0, 100)
        self.pb_update.setTextVisible(True)
        self.pb_update.hide()
        v_about.addWidget(self.pb_update)

        self.lbl_update_status = QLabel("")
        self.lbl_update_status.setWordWrap(True)
        self.lbl_update_status.setStyleSheet("color: #666; font-size: 11px;")
        v_about.addWidget(self.lbl_update_status)

        v_about.addStretch()
        tabs.addTab(t_about, "О программе")

        # Ошибки и кнопки диалога
        self.err = QLabel("")
        self.err.setStyleSheet("color: #d93025;")
        self.err.hide()
        root.addWidget(self.err)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._validate_and_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    def _open_logs_folder(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_DIR)))

    def reject(self) -> None:
        if self._update_busy:
            self._update_cancel.set()
        super().reject()

    def _open_release_page(self) -> None:
        if self._update_info and self._update_info.release_url:
            webbrowser.open(self._update_info.release_url)

    def _check_updates_async(self) -> None:
        if self._update_busy:
            return
        self.btn_check_update.setEnabled(False)
        self.btn_install_update.hide()
        self.btn_open_release.hide()
        self.pb_update.hide()
        self.lbl_update_status.setStyleSheet("color: #666; font-size: 11px;")
        self.lbl_update_status.setText("Проверка обновлений на GitHub...")

        def _worker() -> None:
            info = check_latest_release(GITHUB_REPO, APP_VERSION)
            try:
                self.sig_update_checked.emit(info)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, name="hapilot-update-check", daemon=True).start()

    def _on_update_checked(self, info: UpdateInfo) -> None:
        self.btn_check_update.setEnabled(True)
        self._update_info = info

        if info.error:
            self.lbl_update_status.setStyleSheet("color: #d93025; font-size: 11px;")
            self.lbl_update_status.setText(info.error)
            self.btn_install_update.hide()
            self.btn_open_release.hide()
            return

        route_hint = f" · {info.source_used}" if info.source_used else ""
        if info.available:
            size_hint = ""
            if info.asset_size > 0:
                size_mb = info.asset_size / (1024 * 1024)
                size_hint = f" ({size_mb:.1f} МБ)"
            self.lbl_update_status.setStyleSheet("color: #0b8043; font-weight: bold; font-size: 11px;")
            self.lbl_update_status.setText(
                f"Доступна новая версия: v{info.latest_version} (у вас v{info.current_version}){size_hint}{route_hint}"
            )
            self.btn_open_release.show()
            if info.can_auto_update:
                self.btn_install_update.setText(f"Обновить до v{info.latest_version}")
                self.btn_install_update.setEnabled(True)
                self.btn_install_update.show()
            else:
                self.btn_install_update.hide()
        else:
            self.lbl_update_status.setStyleSheet("color: #666; font-size: 11px;")
            self.lbl_update_status.setText(f"Установлена актуальная версия (v{info.current_version}){route_hint}.")
            self.btn_install_update.hide()
            self.btn_open_release.hide()

    def _run_diagnostics_async(self) -> None:
        self.btn_diag_update.setEnabled(False)
        self.lbl_update_status.setStyleSheet("color: #666; font-size: 11px;")
        self.lbl_update_status.setText("Выполняется диагностика обновлений и медиаплеера...")

        perms = dict(self._base_cfg.get("permissions") or {})

        def _worker() -> None:
            parts: list[str] = [
                f"HAPilot Client v{APP_VERSION} ({self._backend.os_name})",
                "",
                diagnose_update_connection(GITHUB_REPO, APP_VERSION),
                "",
            ]
            if hasattr(self._backend, "get_media_diagnostics"):
                parts.append(self._backend.get_media_diagnostics())
            parts.append(
                f"Разрешения медиа: state={perms.get('allow_media_state', True)}, "
                f"control={perms.get('allow_media_control', True)}, "
                f"artwork={perms.get('allow_artwork', True)}, "
                f"outputs={perms.get('allow_audio_outputs', True)}"
            )
            try:
                self.sig_diag_ready.emit("\n".join(parts))
            except RuntimeError:
                pass

        threading.Thread(target=_worker, name="hapilot-diag", daemon=True).start()

    def _on_diag_ready(self, report: str) -> None:
        self.btn_diag_update.setEnabled(True)
        self.lbl_update_status.setText("")

        dlg = QDialog(self)
        dlg.setWindowTitle("Диагностика HAPilot Client")
        dlg.resize(640, 480)
        lay = QVBoxLayout(dlg)

        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText(report)
        lay.addWidget(txt)

        row = QHBoxLayout()
        btn_copy = QPushButton("Копировать отчёт")
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(report))
        btn_close = QPushButton("Закрыть")
        btn_close.clicked.connect(dlg.accept)
        row.addWidget(btn_copy)
        row.addStretch()
        row.addWidget(btn_close)
        lay.addLayout(row)

        dlg.exec()

    def _start_auto_update(self) -> None:
        info = self._update_info
        if self._update_busy or not info or not info.can_auto_update:
            return

        extra = (
            "\n\nДля установки .deb пакета система запросит пароль администратора."
            if not IS_WINDOWS
            else "\n\nОткроется окно установки с прогрессом замены файлов, после чего клиент запустится снова."
        )
        ans = QMessageBox.question(
            self,
            "Обновление HAPilot Client",
            f"Скачать и установить HAPilot Client v{info.latest_version}?\n"
            f"Приложение закроется, автоматически обновится и запустится снова.{extra}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return

        self._update_busy = True
        self._update_cancel.clear()
        self.btn_check_update.setEnabled(False)
        self.btn_install_update.setEnabled(False)
        self.pb_update.setRange(0, 100 if info.asset_size > 0 else 0)
        self.pb_update.setValue(0)
        self.pb_update.show()
        self.lbl_update_status.setStyleSheet("color: #1a73e8; font-size: 11px;")
        self.lbl_update_status.setText(f"Загрузка {info.asset_name}...")

        def _worker() -> None:
            def _on_prog(done: int, total: int) -> None:
                try:
                    self.sig_update_progress.emit(done, total)
                except RuntimeError:
                    pass

            try:
                path = download_update(
                    info,
                    progress_cb=_on_prog,
                    cancel_event=self._update_cancel,
                )
                try:
                    self.sig_update_ready.emit(str(path))
                except RuntimeError:
                    pass
            except Exception as exc:
                try:
                    self.sig_update_failed.emit(str(exc))
                except RuntimeError:
                    pass

        threading.Thread(target=_worker, name="hapilot-update-download", daemon=True).start()

    def _on_update_progress(self, downloaded: int, total: int) -> None:
        mb_done = downloaded / (1024 * 1024)
        if total > 0:
            pct = min(100, int(downloaded * 100 / total))
            mb_total = total / (1024 * 1024)
            self.pb_update.setRange(0, 100)
            self.pb_update.setValue(pct)
            self.lbl_update_status.setText(f"Загрузка: {mb_done:.1f} / {mb_total:.1f} МБ ({pct}%)")
        else:
            self.pb_update.setRange(0, 0)
            self.lbl_update_status.setText(f"Загрузка: {mb_done:.1f} МБ...")

    def _on_update_failed(self, err: str) -> None:
        self._update_busy = False
        self.pb_update.hide()
        self.btn_check_update.setEnabled(True)
        if self._update_info and self._update_info.can_auto_update:
            self.btn_install_update.setEnabled(True)
            self.btn_install_update.show()
        self.lbl_update_status.setStyleSheet("color: #d93025; font-size: 11px;")
        self.lbl_update_status.setText(f"Ошибка обновления: {err}")

    def _on_update_ready(self, path_str: str) -> None:
        self.pb_update.setRange(0, 100)
        self.pb_update.setValue(100)
        self.lbl_update_status.setStyleSheet("color: #0b8043; font-weight: bold; font-size: 11px;")
        self.lbl_update_status.setText("Запуск установщика и перезапуск HAPilot Client...")

        ok, err = launch_installer_and_restart(Path(path_str))
        if not ok:
            self._on_update_failed(err)
            return

        self._update_busy = False
        self.reject()
        if self._on_request_quit is not None:
            QTimer.singleShot(150, self._on_request_quit)
        else:
            app = QApplication.instance()
            if app is not None:
                QTimer.singleShot(150, app.quit)

    def _open_browser_ext_dialog(self) -> None:
        BrowserExtDialog(self).exec()

    def _build_permission_tree(self, pcfg: dict) -> None:
        def _add_nodes(parent, nodes):
            for key_or_title, val in nodes:
                if isinstance(val, list):
                    grp = QTreeWidgetItem(parent, [key_or_title])
                    grp.setFlags(
                        grp.flags()
                        | Qt.ItemFlag.ItemIsUserCheckable
                        | Qt.ItemFlag.ItemIsAutoTristate
                    )
                    _add_nodes(grp, val)
                else:
                    leaf = QTreeWidgetItem(parent, [val])
                    leaf.setFlags(leaf.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    checked = bool(pcfg.get(key_or_title, True))
                    leaf.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                    self._perm_items[key_or_title] = leaf

        _add_nodes(self.tree_perms, PERMISSION_TREE)

    def _collect_current_sites(self) -> list[str]:
        sites: list[str] = []
        if self._site_bridge:
            m, c, _ = self._site_bridge.get_active_sites()
            sites.extend(m)
            sites.extend(c)
        sites.extend(self._backend.get_browser_window_sites())
        return sorted(set(sites))

    def _scan_live_av(self) -> None:
        mics = self._backend.get_mic_apps()
        cams = self._backend.get_camera_apps()
        ext_m, ext_c, fresh = self._site_bridge.get_active_sites() if self._site_bridge else ([], [], False)
        win_sites = self._backend.get_browser_window_sites()

        if mics or cams:
            self.w_app_filter.add_items(mics + cams, check=False)
        all_sites = sorted(set(ext_m + ext_c + win_sites))
        if all_sites:
            self.w_site_filter.add_items(all_sites, check=False)

        src = "расширение браузера" if fresh else "заголовки окон браузера"
        self.lbl_live_av.setText(
            f"Микрофон: {', '.join(mics) if mics else 'нет'} | "
            f"Камера: {', '.join(cams) if cams else 'нет'}\n"
            f"Сайты ({src}): {', '.join(all_sites) if all_sites else 'нет'}"
        )

    def _on_tls_toggled(self, checked: bool) -> None:
        self.chk_mtls_insecure.setEnabled(checked)
        if checked and self.sp_mport.value() == 1883:
            self.sp_mport.setValue(8883)
        elif not checked and self.sp_mport.value() == 8883:
            self.sp_mport.setValue(1883)

    def _update_slug_hint(self, text: str) -> None:
        slug = slugify(text or socket.gethostname())
        self.lbl_hint.setText(f"Идентификатор в HA (slug): <b>{slug}</b>")

    def _validate_and_accept(self) -> None:
        url = self.ed_url.text().strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            self.err.setText("Укажите корректный адрес сервера (http:// или https://)")
            self.err.show()
            return
        if not self.ed_name.text().strip():
            self.err.setText("Укажите имя компьютера")
            self.err.show()
            return
        self.accept()

    def result_config(self) -> dict:
        cfg = json.loads(json.dumps(self._base_cfg))
        cfg["ha_url"] = self.ed_url.text().strip().rstrip("/")
        cfg["device_name"] = self.ed_name.text().strip()
        cfg["dashboard_path"] = self.ed_path.text().strip() or "/"
        cfg["autostart"] = self.chk_autostart.isChecked()
        cfg["debug_log"] = self.chk_debug_log.isChecked()
        cfg["check_updates_on_start"] = self.chk_check_updates_start.isChecked()
        cfg["mqtt"] = {
            "host": self.ed_mhost.text().strip() or (urllib.parse.urlparse(cfg["ha_url"]).hostname or ""),
            "port": self.sp_mport.value(),
            "tls": self.chk_mtls.isChecked(),
            "tls_insecure": self.chk_mtls_insecure.isChecked() if self.chk_mtls.isChecked() else False,
            "username": self.ed_muser.text().strip(),
            "password": self.ed_mpass.text(),
            "prefix": self.ed_mprefix.text().strip().strip("/") or "hapilot",
        }
        cfg["activity"] = {
            "idle_timeout_sec": self.sp_idle.value(),
            "ignore_while_media_playing": self.chk_ignore_media.isChecked(),
            "reset_timer_after_media": self.chk_reset_after_media.isChecked(),
            "inactive_when_locked": self.chk_inactive_locked.isChecked(),
        }

        app_en, app_mode, app_checked, app_known = self.w_app_filter.get_state()
        site_en, site_mode, site_checked, site_known = self.w_site_filter.get_state()
        cfg["calls"] = {
            "monitor_mic": self.chk_mon_mic.isChecked(),
            "monitor_camera": self.chk_mon_cam.isChecked(),
            "app_filter_enabled": app_en,
            "app_filter_mode": app_mode,
            "app_filter_list": app_checked,
            "app_known_items": app_known,
            "site_filter_enabled": site_en,
            "site_filter_mode": site_mode,
            "site_filter_list": site_checked,
            "site_known_items": site_known,
        }

        perms = {"telemetry_interval_sec": self.sp_tel_int.value()}
        for key, item in self._perm_items.items():
            perms[key] = item.checkState(0) == Qt.CheckState.Checked
        cfg["permissions"] = perms

        cfg["window"].update({
            "width": self.sp_w.value(),
            "height": self.sp_h.value(),
            "zoom": round(self.sp_z.value(), 2),
            "hide_on_blur": self.chk_blur.isChecked(),
            "start_hidden": self.chk_hidden.isChecked(),
            "hide_tray_icon": self.chk_hide_tray.isChecked() if not IS_WINDOWS else False,
        })
        return cfg


class WindowShell(QWidget):
    def __init__(self, on_hide):
        super().__init__()
        self._on_hide = on_hide
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)

    def closeEvent(self, event) -> None:
        event.ignore()
        if self._on_hide:
            self._on_hide()


class HAPilotController(QObject):
    sig_mqtt_status = Signal(str)
    sig_notify = Signal(dict)
    sig_open_url = Signal(str, bool)
    sig_startup_update = Signal(object)

    def __init__(self, app: QApplication, cfg: dict, show_on_start: bool):
        super().__init__()
        self.app = app
        self.cfg = cfg
        self.backend = get_backend()
        self.site_bridge = BrowserSiteBridge()
        self.site_bridge.start()

        self._detached = bool(cfg["window"].get("detached", False))
        self._last_notify_url: str | None = None
        self._settings_open = False
        self._quitting = False
        self._update_dialog: UpdateAvailableDialog | None = None
        self._toasts: list[NotificationToast] = []
        self._tray_actions: list[QAction] = []
        self._shortcuts: list[QShortcut] = []

        self._blur_timer = QTimer(self)
        self._blur_timer.setSingleShot(True)
        self._blur_timer.timeout.connect(self._hide_if_inactive)
        self._focus_watch_timer = QTimer(self)
        self._focus_watch_timer.setInterval(200)
        self._focus_watch_timer.timeout.connect(self._check_anchored_focus)

        self.icon = QIcon(str(resource_path("icon.svg")))
        self.app.setWindowIcon(self.icon)

        icon_png = self._ensure_windows_icon()
        if icon_png is not None and hasattr(self.backend, "set_notification_icon"):
            self.backend.set_notification_icon(icon_png)

        WEB_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        self.profile = QWebEngineProfile("hapilot-profile", self)
        self.profile.setPersistentStoragePath(str(WEB_STORAGE_DIR))
        self.profile.setCachePath(str(WEB_STORAGE_DIR / "cache"))
        self.profile.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies
        )

        # Создаём окно-оболочку ДО QWebEngineView, чтобы никогда не перепривязывать Chromium HWND
        self.shell = WindowShell(self.hide_window)
        self.shell.setWindowIcon(self.icon)
        self.shell.setWindowTitle(f"HAPilot — {self.cfg.get('device_name', '')}")
        self.shell.resize(int(self.cfg["window"]["width"]), int(self.cfg["window"]["height"]))
        self._configure_shell_flags(self._detached)

        self.webview = QWebEngineView(self.shell)
        self.page = QWebEnginePage(self.profile, self.webview)
        self.page.renderProcessTerminated.connect(self._on_render_terminated)
        self.webview.setPage(self.page)
        self.webview.setZoomFactor(float(cfg["window"].get("zoom", 0.95)))
        self.shell.box.addWidget(self.webview)

        self._shortcuts = [
            QShortcut(QKeySequence("F5"), self.shell, activated=self.webview.reload),
            QShortcut(QKeySequence("Escape"), self.shell, activated=self._on_escape),
            QShortcut(QKeySequence("Ctrl+D"), self.shell, activated=self.toggle_mode),
        ]

        self._build_tray()
        self.webview.load(QUrl(self._full_url()))
        if show_on_start:
            self.show_window()

        self.app.applicationStateChanged.connect(self._on_app_state_changed)
        self.sig_mqtt_status.connect(self._update_mqtt_status)
        self.sig_notify.connect(self._show_notification)
        self.sig_open_url.connect(self._open_url)
        self.sig_startup_update.connect(self._on_startup_update_checked)

        self._start_ipc()
        self.mqtt = DesktopMQTTClient(
            self.cfg,
            self.backend,
            self.site_bridge,
            APP_VERSION,
            self.sig_mqtt_status.emit,
            self.sig_notify.emit,
            self._emit_open_url,
        )
        self.mqtt.start()

        if self.cfg.get("check_updates_on_start", True):
            QTimer.singleShot(5000, self._check_updates_on_startup)

    def _emit_open_url(self, url: str, in_panel: bool) -> None:
        self.sig_open_url.emit(url, in_panel)

    def _on_escape(self) -> None:
        if not self._detached:
            self.hide_window()

    def _on_render_terminated(self, status, exit_code: int) -> None:
        log.error("QtWebEngine renderer terminated: status=%s, exit_code=%s", status, exit_code)
        QTimer.singleShot(500, self.webview.reload)

    def _ensure_windows_icon(self) -> Path | None:
        if not IS_WINDOWS:
            return None
        dst = BASE_DIR / "icon.png"
        try:
            BASE_DIR.mkdir(parents=True, exist_ok=True)
            bundled_png = resource_path("icon.png")
            if bundled_png.is_file():
                shutil.copy2(bundled_png, dst)
                return dst
            pix = self.icon.pixmap(256, 256)
            if not pix.isNull() and pix.save(str(dst), "PNG"):
                return dst
        except Exception as exc:
            log.debug("Windows icon.png prepare error: %s", exc)
        return dst if dst.is_file() else None

    def _full_url(self, path: str = "") -> str:
        base = self.cfg["ha_url"].rstrip("/")
        p = path or self.cfg.get("dashboard_path", "/")
        return base if p in ("", "/") else f"{base}/{p.lstrip('/')}"

    def _configure_shell_flags(self, detached: bool) -> None:
        if detached:
            self.shell.setWindowFlags(Qt.WindowType.Window)
            self.shell.setStyleSheet("")
            self.shell.box.setContentsMargins(0, 0, 0, 0)
        else:
            self.shell.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.shell.setStyleSheet("QWidget { background: #1c1c1c; border: 1px solid #444; }")
            self.shell.box.setContentsMargins(1, 1, 1, 1)

    def _apply_window_mode(self, detached: bool, show: bool) -> None:
        self._blur_timer.stop()
        self._detached = detached
        self.webview.clearFocus()
        self.shell.hide()
        self._configure_shell_flags(detached)
        self.act_mode.setText("Закрепить у трея (бесшовно)" if detached else "Открыть как отдельное окно")
        if show:
            QTimer.singleShot(0, self.show_window)

    def _position_anchored(self) -> None:
        if self._detached or not self.shell:
            return
        screen = self.app.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        w, h = self.shell.width(), self.shell.height()
        x = geo.x() + geo.width() - w - 8
        y = (geo.y() + geo.height() - h - 8) if IS_WINDOWS else (geo.y() + 6)
        self.shell.move(max(geo.x(), x), max(geo.y(), y))

    def _check_anchored_focus(self) -> None:
        if not self.shell or not self.shell.isVisible() or self._detached or self._settings_open:
            self._focus_watch_timer.stop()
            return
        if not self.cfg["window"].get("hide_on_blur", True):
            return
        if IS_WINDOWS and hasattr(self.backend, "is_window_foreground"):
            if not self.backend.is_window_foreground(int(self.shell.winId())):
                if not self._blur_timer.isActive():
                    self._handle_blur()
        elif not self.shell.isActiveWindow():
            if not self._blur_timer.isActive():
                self._handle_blur()

    def _on_app_state_changed(self, state) -> None:
        if state != Qt.ApplicationState.ApplicationActive:
            self._handle_blur()
        else:
            self._blur_timer.stop()

    def _handle_blur(self) -> None:
        if (
            self.shell
            and self.shell.isVisible()
            and not self._detached
            and not self._settings_open
            and self.cfg["window"].get("hide_on_blur", True)
        ):
            self._blur_timer.start(180)

    def _hide_if_inactive(self) -> None:
        if not (
            self.shell
            and self.shell.isVisible()
            and not self._detached
            and not self._settings_open
        ):
            return
        if IS_WINDOWS and hasattr(self.backend, "is_window_foreground"):
            if self.backend.is_window_foreground(int(self.shell.winId())):
                return
            self.hide_window()
            return
        if (
            not self.shell.isActiveWindow()
            or self.app.applicationState() != Qt.ApplicationState.ApplicationActive
        ):
            self.hide_window()

    def show_window(self, url: str | None = None) -> None:
        if not self.shell:
            log.warning("show_window вызван до инициализации shell")
            return
        self._blur_timer.stop()
        log.debug("show_window(url=%r, detached=%s)", url, self._detached)
        if url:
            self.webview.load(QUrl(url))
        if not self._detached:
            self._position_anchored()
        self.shell.show()
        self.shell.raise_()
        self.shell.activateWindow()
        if IS_WINDOWS and hasattr(self.backend, "focus_window"):
            self.backend.focus_window(int(self.shell.winId()))
        self.act_toggle.setText("Скрыть панель HA")
        if not self._detached:
            self._focus_watch_timer.start()

    def hide_window(self) -> None:
        self._blur_timer.stop()
        self._focus_watch_timer.stop()
        if self.shell and self.shell.isVisible():
            log.debug("hide_window()")
            self.webview.clearFocus()
            self.shell.hide()
        self.act_toggle.setText("Показать панель HA")

    def toggle_window(self) -> None:
        visible = bool(self.shell and self.shell.isVisible())
        log.info("Переключение панели (была видима: %s)", visible)
        if visible:
            self.hide_window()
        else:
            self.show_window()

    def toggle_mode(self) -> None:
        self.cfg["window"]["detached"] = not self._detached
        save_config(self.cfg)
        self._apply_window_mode(detached=not self._detached, show=True)

    def _go_home(self) -> None:
        self.show_window(self._full_url())

    def _open_in_browser(self) -> None:
        webbrowser.open(self.webview.url().toString() or self._full_url())

    def _on_tray_message_clicked(self) -> None:
        self._open_url(self._last_notify_url or "", False)

    def _open_logs_dir(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_DIR)))

    def _add_tray_action(self, text: str, slot=None, enabled: bool = True) -> QAction:
        act = QAction(text, self.tray_menu)
        act.setEnabled(enabled)
        if slot is not None:
            act.triggered.connect(slot)
        self.tray_menu.addAction(act)
        self._tray_actions.append(act)
        return act

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.icon, self)
        self.tray.setToolTip(f"HAPilot ({self.cfg.get('device_name', '')})")
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.messageClicked.connect(self._on_tray_message_clicked)

        # Явно храним QMenu в self.tray_menu, чтобы GC Python не уничтожил C++-объект меню
        self.tray_menu = QMenu()
        self._tray_actions.clear()

        self.act_toggle = self._add_tray_action("Показать панель HA", self.toggle_window)
        mode_text = "Закрепить у трея (бесшовно)" if self._detached else "Открыть как отдельное окно"
        self.act_mode = self._add_tray_action(mode_text, self.toggle_mode)

        self.tray_menu.addSeparator()
        proto = "MQTTS" if self.cfg.get("mqtt", {}).get("tls", False) else "MQTT"
        self.act_status = self._add_tray_action(f"○ {proto}: подключение...", enabled=False)
        self.act_dev = self._add_tray_action(f"ПК: {self.cfg.get('device_name', '')}", enabled=False)

        self.tray_menu.addSeparator()
        self._add_tray_action("Назад", self.webview.back)
        self._add_tray_action("На стартовую панель", self._go_home)
        self._add_tray_action("Обновить страницу", self.webview.reload)
        self._add_tray_action("Открыть в браузере", self._open_in_browser)

        self.tray_menu.addSeparator()
        self._add_tray_action("Открыть папку логов", self._open_logs_dir)
        self._add_tray_action("Настройки...", self._open_settings_deferred)
        self._add_tray_action("Выход", self._quit)

        self.tray.setContextMenu(self.tray_menu)
        if not self.cfg["window"].get("hide_tray_icon", False):
            self.tray.show()

    def _on_tray_activated(self, reason) -> None:
        log.debug("Трей активирован: reason=%s", reason)
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.MiddleClick,
        ):
            QTimer.singleShot(0, self.toggle_window)

    def _update_mqtt_status(self, state: str) -> None:
        proto = "MQTTS" if self.cfg.get("mqtt", {}).get("tls", False) else "MQTT"
        labels = {
            "connected": f"● HAPilot / {proto}: подключено",
            "connecting": f"○ HAPilot / {proto}: подключение...",
            "reconnecting": f"○ HAPilot / {proto}: переподключение...",
            "error": f"✕ HAPilot / {proto}: ошибка",
        }
        self.act_status.setText(labels.get(state, state))

    def _open_url(self, u: str, in_panel: bool = False) -> None:
        u = (u or "").strip()
        if not u:
            self.show_window()
            return
        if u.startswith("/"):
            self.show_window(self._full_url(u))
            return
        if not u.startswith(("http://", "https://")):
            return
        if in_panel or u.startswith(self.cfg["ha_url"]):
            self.show_window(u)
        else:
            webbrowser.open(u)

    def _position_toasts(self) -> None:
        screen = self.app.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        offset = 12
        for toast in reversed(self._toasts):
            x = geo.x() + geo.width() - toast.width() - 12
            y = (geo.y() + geo.height() - toast.height() - offset) if IS_WINDOWS else (geo.y() + offset)
            toast.move(max(geo.x(), x), max(geo.y(), y))
            offset += toast.height() + 10

    def _remove_toast(self, toast: NotificationToast) -> None:
        if toast in self._toasts:
            self._toasts.remove(toast)
            self._position_toasts()

    def _show_notification(self, data: dict) -> None:
        title = str(data.get("title", "Home Assistant"))
        message = str(data.get("message", ""))
        urgency = str(data.get("urgency", "normal")).lower()
        url = str(data.get("url", "")).strip()
        tag = str(data.get("tag", "")).strip()
        actions = data.get("actions") if isinstance(data.get("actions"), list) else []
        want_sound = bool(data.get("sound", True))
        self._last_notify_url = url or None

        log.info("Показ уведомления: title=%r, actions=%d, urgency=%s", title, len(actions), urgency)
        sent = self.backend.send_native_notify(
            title,
            message,
            urgency,
            url=url,
            actions=actions,
            on_open=lambda u: self.sig_open_url.emit(u, False),
            on_action=lambda aid, atitle: self.mqtt.publish_notification_action(aid, atitle, tag),
            sound=want_sound,
        )
        if not sent:
            if actions:
                def _on_toast_click(aid: str, atitle: str, aurl: str) -> None:
                    self.mqtt.publish_notification_action(aid, atitle, tag)
                    if aurl:
                        self._open_url(aurl, False)

                toast = NotificationToast(title, message, urgency, actions, _on_toast_click, self._remove_toast)
                self._toasts.append(toast)
                self._position_toasts()
                toast.show()
            else:
                icon = (
                    QSystemTrayIcon.MessageIcon.Warning
                    if urgency == "critical"
                    else QSystemTrayIcon.MessageIcon.Information
                )
                self.tray.showMessage(title, message, icon, 7000)

        if want_sound and (not IS_WINDOWS or not sent):
            self.backend.play_sound()

    def _check_updates_on_startup(self) -> None:
        if self._quitting or not self.cfg.get("check_updates_on_start", True):
            return
        log.debug("Автопроверка обновлений при запуске...")

        def _worker() -> None:
            info = check_latest_release(GITHUB_REPO, APP_VERSION)
            try:
                self.sig_startup_update.emit(info)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, name="hapilot-startup-update-check", daemon=True).start()

    def _on_startup_update_checked(self, info: UpdateInfo) -> None:
        if self._quitting:
            return
        if info.error:
            log.debug("Автопроверка обновлений не удалась: %s", info.error)
            return
        if not info.available:
            log.debug("Автопроверка обновлений: установлена актуальная версия v%s", APP_VERSION)
            return
        if self._settings_open:
            QTimer.singleShot(3000, lambda: self._on_startup_update_checked(info))
            return
        if self._update_dialog is not None:
            self._update_dialog.raise_()
            self._update_dialog.activateWindow()
            return

        log.info("Найдено обновление v%s — показ окна обновления", info.latest_version)
        dlg = UpdateAvailableDialog(info, IS_WINDOWS, on_request_quit=self._quit)
        dlg.setWindowIcon(self.icon)
        dlg.finished.connect(self._on_update_dialog_closed)
        self._update_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_update_dialog_closed(self, _result: int) -> None:
        dlg = self._update_dialog
        self._update_dialog = None
        if dlg is not None:
            dlg.deleteLater()

    def _open_settings_deferred(self) -> None:
        QTimer.singleShot(0, self._open_settings)

    def _open_settings(self) -> None:
        log.info("Открытие окна настроек")
        self._blur_timer.stop()
        self._settings_open = True
        try:
            dlg = SettingsDialog(
                self.cfg,
                self.backend,
                self.site_bridge,
                first_run=False,
                on_request_quit=self._quit,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            old_url = self._full_url()
            self.cfg = dlg.result_config()
            save_config(self.cfg)
            apply_log_level(bool(self.cfg.get("debug_log", False)))
            self.backend.set_autostart(bool(self.cfg.get("autostart", True)))
            self.webview.setZoomFactor(float(self.cfg["window"]["zoom"]))
            self.act_dev.setText(f"ПК: {self.cfg['device_name']}")
            self.tray.setToolTip(f"HAPilot ({self.cfg.get('device_name', '')})")
            if self.cfg["window"].get("hide_tray_icon", False):
                self.tray.hide()
            else:
                self.tray.show()

            if self.shell:
                self.shell.setWindowTitle(f"HAPilot — {self.cfg.get('device_name', '')}")
                self.shell.resize(int(self.cfg["window"]["width"]), int(self.cfg["window"]["height"]))
                if not self._detached and self.shell.isVisible():
                    self._position_anchored()

            if self._full_url() != old_url:
                self.webview.load(QUrl(self._full_url()))

            self.mqtt.stop()
            self.mqtt = DesktopMQTTClient(
                self.cfg,
                self.backend,
                self.site_bridge,
                APP_VERSION,
                self.sig_mqtt_status.emit,
                self.sig_notify.emit,
                self._emit_open_url,
            )
            self.mqtt.start()
        finally:
            self._settings_open = False

    def _start_ipc(self) -> None:
        QLocalServer.removeServer(IPC_NAME)
        self.server = QLocalServer(self)
        self.server.newConnection.connect(self._on_ipc)
        if not self.server.listen(IPC_NAME):
            log.warning("Не удалось запустить IPC-сервер %s: %s", IPC_NAME, self.server.errorString())

    def _on_ipc(self) -> None:
        sock = self.server.nextPendingConnection()
        if not sock:
            return
        try:
            sock.waitForReadyRead(300)
            cmd = bytes(sock.readAll()).decode("utf-8", errors="ignore").strip()
            sock.close()
        finally:
            sock.deleteLater()

        log.info("IPC команда: %s", cmd)
        actions = {
            "toggle": self.toggle_window,
            "show": self.show_window,
            "toggle_mode": self.toggle_mode,
            "back": self.webview.back,
            "home": self._go_home,
            "reload": self.webview.reload,
            "browser": self._open_in_browser,
            "settings": self._open_settings,
            "quit": self._quit,
        }
        if cmd in actions:
            actions[cmd]()

    def _quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True

        log.info("Штатный выход из HAPilot Client")
        self._blur_timer.stop()
        self._focus_watch_timer.stop()
        if self._update_dialog is not None:
            try:
                self._update_dialog.close()
                self._update_dialog.deleteLater()
            except Exception:
                pass
            self._update_dialog = None
        try:
            self.app.applicationStateChanged.disconnect(self._on_app_state_changed)
        except Exception:
            pass
        self.mqtt.stop()
        self.site_bridge.stop()
        if hasattr(self.backend, "shutdown"):
            self.backend.shutdown()
        self.server.close()
        self.tray.hide()
        self.tray.setContextMenu(None)
        self.tray_menu.deleteLater()
        if self.shell:
            self.shell._on_hide = None
            self.webview.clearFocus()
            self.shell.hide()
        try:
            self.webview.stop()
            self.shell.deleteLater()
        except Exception:
            pass
        QTimer.singleShot(50, self._finish_quit)

    def _finish_quit(self) -> None:
        try:
            self.profile.deleteLater()
        except Exception:
            pass
        QTimer.singleShot(50, self.app.quit)


def send_ipc(cmd: str) -> bool:
    sock = QLocalSocket()
    sock.connectToServer(IPC_NAME)
    if not sock.waitForConnected(200):
        return False
    sock.write(cmd.encode("utf-8"))
    sock.waitForBytesWritten(300)
    sock.disconnectFromServer()
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    for flag in ("toggle", "show", "toggle-mode", "back", "home", "reload", "browser", "settings", "quit"):
        parser.add_argument(f"--{flag}", action="store_true")
    args = parser.parse_args()

    cmd = None
    for flag in ("toggle", "show", "toggle_mode", "back", "home", "reload", "browser", "settings", "quit"):
        if getattr(args, flag):
            cmd = flag
            break

    if send_ipc(cmd or "noop"):
        sys.exit(0)
    if cmd == "quit":
        sys.exit(0)

    migration_notes = migrate_legacy_profile()
    cfg = load_config()
    setup_logging(debug=bool(cfg.get("debug_log", False)) if cfg else False)
    for note in migration_notes:
        log.info("Миграция профиля: %s", note)

    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv)
    app.setApplicationName("HAPilot")
    app.setQuitOnLastWindowClosed(False)

    first_run = False
    if not cfg or not cfg.get("ha_url"):
        first_run = True
        dlg = SettingsDialog(cfg or default_config(), get_backend(), None, first_run=True)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            sys.exit(0)
        cfg = dlg.result_config()
        save_config(cfg)
        apply_log_level(bool(cfg.get("debug_log", False)))
        get_backend().set_autostart(bool(cfg.get("autostart", True)))
    elif migration_notes:
        try:
            get_backend().set_autostart(bool(cfg.get("autostart", True)))
        except Exception as exc:
            log.debug("Не удалось обновить автозапуск после миграции: %s", exc)

    _ctrl = HAPilotController(
        app,
        cfg,
        show_on_start=(first_run or cmd in ("show", "toggle") or not cfg["window"].get("start_hidden", True)),
    )
    code = app.exec()
    del _ctrl
    gc.collect()
    sys.exit(code)


if __name__ == "__main__":
    main()

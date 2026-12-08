"""Проверка, скачивание и автоматическая установка обновлений HAPilot Client с GitHub Releases."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("hapilot")

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

ProgressCallback = Callable[[int, int], None]


@dataclass
class UpdateInfo:
    available: bool
    current_version: str
    latest_version: str = ""
    release_url: str = ""
    release_notes: str = ""
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    can_auto_update: bool = False
    error: str = ""


def parse_version(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(n) for n in nums) if nums else (0,)


def _select_platform_asset(assets: list[dict]) -> tuple[str, str, int]:
    """Подбирает подходящий файл установщика для текущей ОС и архитектуры."""
    valid = [
        a for a in (assets or [])
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
    ]
    if IS_WINDOWS:
        exes = [a for a in valid if str(a["name"]).lower().endswith(".exe")]
        preferred = [a for a in exes if "setup" in str(a["name"]).lower()]
        pick = (preferred or exes or [None])[0]
    elif IS_LINUX:
        debs = [a for a in valid if str(a["name"]).lower().endswith(".deb")]
        mach = platform.machine().lower()
        arch_tags = ("amd64", "x86_64") if mach in ("x86_64", "amd64") else (mach,)
        preferred = [
            a for a in debs
            if any(tag in str(a["name"]).lower() for tag in arch_tags)
        ]
        pick = (preferred or debs or [None])[0]
    else:
        pick = None

    if not pick:
        return "", "", 0
    return (
        str(pick["name"]),
        str(pick["browser_download_url"]),
        int(pick.get("size") or 0),
    )


def check_latest_release(
    repo: str,
    current_version: str,
    timeout: float = 8.0,
) -> UpdateInfo:
    """Запрашивает последний релиз репозитория на GitHub и сравнивает версии."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"HAPilot/{current_version}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            msg = "На GitHub пока нет опубликованных релизов."
        elif exc.code == 403:
            msg = "Превышен лимит запросов GitHub API, попробуйте позже."
        else:
            msg = f"Ошибка GitHub API (HTTP {exc.code})."
        return UpdateInfo(available=False, current_version=current_version, error=msg)
    except Exception as exc:
        return UpdateInfo(
            available=False,
            current_version=current_version,
            error=f"Не удалось проверить обновления: {exc}",
        )

    tag = str(data.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV")
    html_url = str(
        data.get("html_url") or f"https://github.com/{repo}/releases/latest"
    )
    notes = str(data.get("body") or "").strip()

    if not latest_ver:
        return UpdateInfo(
            available=False,
            current_version=current_version,
            release_url=html_url,
            error="Не удалось определить номер версии релиза на GitHub.",
        )

    available = parse_version(latest_ver) > parse_version(current_version)
    asset_name, asset_url, asset_size = _select_platform_asset(data.get("assets") or [])
    can_auto = bool(asset_url) and (IS_WINDOWS or IS_LINUX)

    return UpdateInfo(
        available=available,
        current_version=current_version,
        latest_version=latest_ver,
        release_url=html_url,
        release_notes=notes,
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        can_auto_update=can_auto,
    )


def _get_update_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "hapilot-update"
    d.mkdir(parents=True, exist_ok=True)
    if IS_LINUX:
        try:
            os.chmod(d, 0o755)
        except OSError:
            pass
    return d


def download_update(
    info: UpdateInfo,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 30.0,
) -> Path:
    """Скачивает установщик во временный каталог с отчётом о прогрессе."""
    if not info.asset_url or not info.asset_name:
        raise RuntimeError("В релизе отсутствует установочный файл для вашей ОС.")

    safe_name = Path(info.asset_name).name
    update_dir = _get_update_dir()
    final_path = update_dir / safe_name
    part_path = update_dir / f"{safe_name}.part"

    req = urllib.request.Request(
        info.asset_url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"HAPilot/{info.current_version}",
        },
    )

    downloaded = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or info.asset_size or 0)
            with open(part_path, "wb") as f:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Загрузка отменена пользователем.")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise

    if downloaded <= 0:
        part_path.unlink(missing_ok=True)
        raise RuntimeError("Скачан пустой файл обновления.")
    if info.asset_size > 0 and downloaded != info.asset_size:
        part_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Файл скачан не полностью ({downloaded} из {info.asset_size} байт)."
        )

    part_path.replace(final_path)
    if IS_LINUX:
        try:
            os.chmod(final_path, 0o644)
        except OSError:
            pass

    log.info("Файл обновления скачан: %s (%d байт)", final_path, downloaded)
    return final_path


def launch_installer_and_restart(
    installer_path: Path,
    current_pid: int | None = None,
) -> tuple[bool, str]:
    """Запускает отвязанный фоновый скрипт установки и перезапуска HAPilot Client."""
    pid = current_pid or os.getpid()
    installer = Path(installer_path).resolve()
    if not installer.is_file():
        return False, f"Файл установщика не найден: {installer}"

    if IS_WINDOWS:
        return _launch_windows_updater(installer, pid)
    if IS_LINUX:
        return _launch_linux_updater(installer, pid)
    return False, "Автоматическое обновление не поддерживается на этой ОС."


def _launch_windows_updater(installer: Path, old_pid: int) -> tuple[bool, str]:
    update_dir = _get_update_dir()
    script_path = update_dir / "apply_update.ps1"

    if getattr(sys, "frozen", False):
        app_exe = str(Path(sys.executable).resolve())
    else:
        app_exe = str(
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Programs"
            / "HAPilot"
            / "HAPilot.exe"
        )

    ps_script = r"""param(
    [int]$OldPid,
    [string]$Installer,
    [string]$AppExe
)
$ErrorActionPreference = "SilentlyContinue"

for ($i = 0; $i -lt 40; $i++) {
    if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 500
}
if (Get-Process -Id $OldPid -ErrorAction SilentlyContinue) {
    Stop-Process -Id $OldPid -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
}

$argsList = @(
    "/VERYSILENT",
    "/SUPPRESSMSGBOXES",
    "/NORESTART",
    "/CLOSEAPPLICATIONS",
    "/FORCECLOSEAPPLICATIONS"
)
$proc = Start-Process -FilePath $Installer -ArgumentList $argsList -Wait -PassThru
if ($proc -and $proc.ExitCode -eq 0) {
    Remove-Item -LiteralPath $Installer -Force -ErrorAction SilentlyContinue
}

$candidates = @(
    $AppExe,
    (Join-Path $env:LOCALAPPDATA "Programs\HAPilot\HAPilot.exe"),
    (Join-Path $env:ProgramFiles "HAPilot\HAPilot.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "HAPilot\HAPilot.exe")
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }

$target = $candidates | Select-Object -First 1
if ($target) {
    Start-Process -FilePath $target -ArgumentList "--show"
}
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""
    # UTF-8 с BOM обязателен для PowerShell 5.1 при кириллице в путях Windows
    script_path.write_text(ps_script, encoding="utf-8-sig")

    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
                "-OldPid",
                str(old_pid),
                "-Installer",
                str(installer),
                "-AppExe",
                app_exe,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except Exception as exc:
        return False, f"Не удалось запустить установщик Windows: {exc}"

    log.info("Запущен фоновый обновлятор Windows для %s", installer.name)
    return True, ""


def _launch_linux_updater(installer: Path, old_pid: int) -> tuple[bool, str]:
    if not shutil.which("pkexec"):
        return False, "Не найдена утилита pkexec. Установите .deb пакет вручную."
    if not shutil.which("apt-get") and not shutil.which("dpkg"):
        return False, "Не найдены apt-get / dpkg для установки .deb пакета."

    update_dir = _get_update_dir()
    script_path = update_dir / "apply_update.sh"
    fallback_bin = str(Path(sys.executable).resolve()) if getattr(sys, "frozen", False) else "/usr/bin/hapilot"

    sh_script = """#!/usr/bin/env bash
OLD_PID="$1"
DEB_PATH="$2"
FALLBACK_BIN="$3"

for _ in $(seq 1 40); do
    if ! kill -0 "$OLD_PID" 2>/dev/null; then
        break
    fi
    sleep 0.5
done

if command -v apt-get >/dev/null 2>&1; then
    pkexec env DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "$DEB_PATH"
    RC=$?
else
    pkexec dpkg -i "$DEB_PATH"
    RC=$?
fi

if [ "$RC" -eq 0 ]; then
    rm -f "$DEB_PATH"
    command -v notify-send >/dev/null 2>&1 && notify-send "HAPilot" "Обновление установлено. Перезапуск..." || true
    TARGET="/usr/bin/hapilot"
    [ -x "$TARGET" ] || TARGET="$FALLBACK_BIN"
    nohup "$TARGET" --show >/dev/null 2>&1 &
else
    command -v notify-send >/dev/null 2>&1 && notify-send "HAPilot" "Обновление отменено или завершилось ошибкой." || true
    TARGET="$FALLBACK_BIN"
    [ -x "$TARGET" ] || TARGET="/usr/bin/hapilot"
    [ -x "$TARGET" ] && nohup "$TARGET" >/dev/null 2>&1 &
fi

rm -f "$0"
"""
    script_path.write_text(sh_script, encoding="utf-8")
    os.chmod(script_path, 0o755)

    try:
        subprocess.Popen(
            ["/bin/bash", str(script_path), str(old_pid), str(installer), fallback_bin],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except Exception as exc:
        return False, f"Не удалось запустить установщик Ubuntu: {exc}"

    log.info("Запущен фоновый обновлятор Ubuntu для %s", installer.name)
    return True, ""

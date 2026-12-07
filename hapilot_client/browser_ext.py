"""Обнаружение установленных браузеров и установка расширения HAPilot (Firefox + Chromium)."""

import configparser
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
FIREFOX_ADDON_ID = "bridge@hapilot.radlubit.local"
SHARED_FILES = ("hook.js", "bridge.js", "background.js")


def get_bundled_ext_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "hapilot_bridge"
    return Path(__file__).resolve().parent.parent / "hapilot_bridge"


def prepare_extension_files(base_dir: Path) -> dict[str, Path | None]:
    """Разворачивает встроенное расширение в постоянную папку пользователя."""
    src = get_bundled_ext_dir()
    if not src.is_dir():
        raise FileNotFoundError(f"Каталог расширения не найден: {src}")

    dst_root = base_dir / "hapilot_bridge"
    dst_chr = dst_root / "chromium"
    dst_ff = dst_root / "firefox"
    dst_chr.mkdir(parents=True, exist_ok=True)
    dst_ff.mkdir(parents=True, exist_ok=True)

    for fname in SHARED_FILES:
        sfile = src / fname
        if sfile.exists():
            shutil.copy2(sfile, dst_chr / fname)
            shutil.copy2(sfile, dst_ff / fname)

    if (src / "manifest.json").exists():
        shutil.copy2(src / "manifest.json", dst_chr / "manifest.json")
    if (src / "manifest.firefox.json").exists():
        shutil.copy2(src / "manifest.firefox.json", dst_ff / "manifest.json")

    # Проверяем наличие заранее подписанного .xpi (AMO Unlisted)
    signed_dst: Path | None = None
    for cand in (src / "signed.xpi", src / f"{FIREFOX_ADDON_ID}.xpi"):
        if cand.is_file():
            signed_dst = dst_root / f"{FIREFOX_ADDON_ID}.xpi"
            shutil.copy2(cand, signed_dst)
            break

    # Также собираем неподписанный архив для ручной подписи на AMO при необходимости
    unsigned_xpi = dst_root / "hapilot-firefox-unsigned.xpi"
    with zipfile.ZipFile(unsigned_xpi, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname in ("manifest.json", *SHARED_FILES):
            fpath = dst_ff / fname
            if fpath.exists():
                zf.write(fpath, arcname=fname)

    return {
        "root": dst_root,
        "chromium": dst_chr,
        "firefox": dst_ff,
        "firefox_signed_xpi": signed_dst,
        "firefox_unsigned_xpi": unsigned_xpi,
    }


def _find_windows_exe(exe_name: str, fallback_paths: list[Path]) -> str | None:
    import winreg

    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for sub in (
            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
            rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
        ):
            try:
                with winreg.OpenKey(root, sub) as k:
                    val, _ = winreg.QueryValueEx(k, "")
                    if val and Path(val).is_file():
                        return str(Path(val))
            except OSError:
                continue

    for p in fallback_paths:
        if p.is_file():
            return str(p)
    return None


def detect_installed_browsers() -> list[dict]:
    """Возвращает список обнаруженных на ПК браузеров."""
    found: list[dict] = []

    if IS_WINDOWS:
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        la = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))

        specs = [
            ("firefox", "Mozilla Firefox", "firefox", "firefox.exe", "about:debugging#/runtime/this-firefox", [
                pf / "Mozilla Firefox/firefox.exe",
                pf86 / "Mozilla Firefox/firefox.exe",
                la / "Mozilla Firefox/firefox.exe",
            ]),
            ("chrome", "Google Chrome", "chromium", "chrome.exe", "chrome://extensions", [
                pf / "Google/Chrome/Application/chrome.exe",
                pf86 / "Google/Chrome/Application/chrome.exe",
                la / "Google/Chrome/Application/chrome.exe",
            ]),
            ("yandex", "Яндекс Браузер", "chromium", "browser.exe", "browser://extensions", [
                la / "Yandex/YandexBrowser/Application/browser.exe",
                pf / "Yandex/YandexBrowser/Application/browser.exe",
                pf86 / "Yandex/YandexBrowser/Application/browser.exe",
            ]),
            ("edge", "Microsoft Edge", "chromium", "msedge.exe", "edge://extensions", [
                pf86 / "Microsoft/Edge/Application/msedge.exe",
                pf / "Microsoft/Edge/Application/msedge.exe",
            ]),
            ("brave", "Brave", "chromium", "brave.exe", "brave://extensions", [
                pf / "BraveSoftware/Brave-Browser/Application/brave.exe",
                la / "BraveSoftware/Brave-Browser/Application/brave.exe",
            ]),
            ("vivaldi", "Vivaldi", "chromium", "vivaldi.exe", "vivaldi://extensions", [
                la / "Vivaldi/Application/vivaldi.exe",
                pf / "Vivaldi/Application/vivaldi.exe",
            ]),
            ("opera", "Opera", "chromium", "opera.exe", "opera://extensions", [
                la / "Programs/Opera/opera.exe",
                la / "Programs/Opera GX/opera.exe",
            ]),
        ]
        for bid, name, engine, exe_name, ext_url, paths in specs:
            exe = _find_windows_exe(exe_name, paths)
            if exe:
                found.append({
                    "id": bid,
                    "name": name,
                    "engine": engine,
                    "cmd": [exe],
                    "ext_url": ext_url,
                })
        return found

    # Linux / Ubuntu
    specs_linux = [
        ("firefox", "Mozilla Firefox", "firefox", ["firefox", "/snap/bin/firefox", "/usr/bin/firefox"], "org.mozilla.firefox", "about:debugging#/runtime/this-firefox"),
        ("chrome", "Google Chrome", "chromium", ["google-chrome", "google-chrome-stable"], "com.google.Chrome", "chrome://extensions"),
        ("chromium", "Chromium", "chromium", ["chromium", "chromium-browser", "/snap/bin/chromium"], "org.chromium.Chromium", "chrome://extensions"),
        ("yandex", "Яндекс Браузер", "chromium", ["yandex-browser", "yandex-browser-stable"], "ru.yandex.Browser", "browser://extensions"),
        ("edge", "Microsoft Edge", "chromium", ["microsoft-edge", "microsoft-edge-stable"], "com.microsoft.Edge", "edge://extensions"),
        ("brave", "Brave", "chromium", ["brave-browser", "brave-browser-stable"], "com.brave.Browser", "brave://extensions"),
        ("vivaldi", "Vivaldi", "chromium", ["vivaldi", "vivaldi-stable"], "com.vivaldi.Vivaldi", "vivaldi://extensions"),
        ("opera", "Opera", "chromium", ["opera"], None, "opera://extensions"),
    ]
    has_flatpak = bool(shutil.which("flatpak"))
    flatpak_apps: set[str] = set()
    if has_flatpak:
        try:
            r = subprocess.run(
                ["flatpak", "list", "--app", "--columns=application"],
                capture_output=True, text=True, timeout=2.0, check=False,
            )
            if r.returncode == 0:
                flatpak_apps = {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}
        except Exception:
            pass

    for bid, name, engine, bins, fp_id, ext_url in specs_linux:
        cmd: list[str] | None = None
        for b in bins:
            resolved = b if (b.startswith("/") and os.access(b, os.X_OK)) else shutil.which(b)
            if resolved:
                cmd = [resolved]
                break
        if cmd is None and fp_id and fp_id in flatpak_apps:
            cmd = ["flatpak", "run", fp_id]
        if cmd:
            found.append({
                "id": bid,
                "name": name,
                "engine": engine,
                "cmd": cmd,
                "ext_url": ext_url,
            })

    return found


def find_firefox_profiles() -> list[Path]:
    """Ищет каталоги пользовательских профилей Firefox (APT, Snap, Flatpak, Windows)."""
    if IS_WINDOWS:
        roots = [Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming"))) / "Mozilla/Firefox"]
    else:
        roots = [
            Path.home() / ".mozilla/firefox",
            Path.home() / "snap/firefox/common/.mozilla/firefox",
            Path.home() / ".var/app/org.mozilla.firefox/.mozilla/firefox",
        ]

    profiles: list[Path] = []
    seen: set[str] = set()

    for root in roots:
        if not root.is_dir():
            continue
        ini = root / "profiles.ini"
        if ini.is_file():
            cp = configparser.ConfigParser()
            try:
                cp.read(ini, encoding="utf-8")
                for sec in cp.sections():
                    if not cp.has_option(sec, "Path"):
                        continue
                    rel = cp.get(sec, "Path")
                    is_rel = cp.get(sec, "IsRelative", fallback="1") == "1"
                    p = (root / rel) if is_rel else Path(rel)
                    if p.is_dir():
                        key = str(p.resolve())
                        if key not in seen:
                            seen.add(key)
                            profiles.append(p)
            except Exception:
                pass

        for sub in root.glob("*.default*"):
            if sub.is_dir():
                key = str(sub.resolve())
                if key not in seen:
                    seen.add(key)
                    profiles.append(sub)

    return profiles


def install_for_browser(browser: dict, prepared: dict[str, Path | None]) -> tuple[bool, str, Path | None]:
    """
    Устанавливает расширение или открывает страницу ручной загрузки.
    Возвращает: (успех, пояснение, путь_для_буфера_обмена).
    """
    engine = browser["engine"]
    cmd = browser["cmd"]
    ext_url = browser["ext_url"]

    if engine == "firefox":
        signed_xpi = prepared.get("firefox_signed_xpi")
        if signed_xpi and signed_xpi.is_file():
            profiles = find_firefox_profiles()
            if not profiles:
                return False, "Профили Firefox не найдены (запустите Firefox хотя бы один раз).", None
            copied = 0
            for prof in profiles:
                ext_dir = prof / "extensions"
                ext_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(signed_xpi, ext_dir / f"{FIREFOX_ADDON_ID}.xpi")
                copied += 1
            return (
                True,
                f"Автоматически установлено в {copied} профил(ь/я) Firefox. Перезапустите Firefox и включите расширение.",
                None,
            )

        ff_manifest = prepared["firefox"] / "manifest.json"
        try:
            subprocess.Popen([*cmd, ext_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        return (
            True,
            "Открыта about:debugging (нет подписанного signed.xpi). Нажмите «Загрузить временное дополнение» и выберите manifest.json — путь скопирован в буфер.",
            ff_manifest,
        )

    # Chromium-семейство
    chr_dir = prepared["chromium"]
    try:
        subprocess.Popen([*cmd, ext_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    return (
        True,
        "Открыта страница расширений. Включите «Режим разработчика» → «Загрузить распакованное» и вставьте путь из буфера обмена.",
        chr_dir,
    )
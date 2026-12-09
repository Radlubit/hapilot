"""Проверка, скачивание, проверка целостности и диагностика обновлений HAPilot Client."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("hapilot")

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

ProgressCallback = Callable[[int, int], None]

RELEASE_MIRROR_PREFIXES = (
    "https://ghfast.top/",
    "https://gh-proxy.com/",
)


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
    source_used: str = ""
    sha256: str = ""
    sha256_url: str = ""
    repo: str = ""


def parse_version(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(n) for n in nums) if nums else (0,)


def _expected_asset_prefix_ext() -> tuple[str, str]:
    if IS_WINDOWS:
        return "hapilot-client-setup-", ".exe"
    if IS_LINUX:
        return "hapilot-client_", ".deb"
    return "", ""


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


def _find_sha256sums_url(assets: list[dict]) -> str:
    for a in assets or []:
        if not isinstance(a, dict):
            continue
        if str(a.get("name") or "").strip().upper() == "SHA256SUMS.TXT":
            return str(a.get("browser_download_url") or "")
    return ""


def _inspect_proxy_state() -> dict:
    """Собирает сведения о системном прокси и проверяет доступность локального порта прокси."""
    proxies = urllib.request.getproxies() or {}
    reg_enable = None
    reg_server = ""
    if IS_WINDOWS:
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                try:
                    reg_enable = int(winreg.QueryValueEx(k, "ProxyEnable")[0])
                except OSError:
                    reg_enable = None
                try:
                    reg_server = str(winreg.QueryValueEx(k, "ProxyServer")[0] or "")
                except OSError:
                    reg_server = ""
        except Exception:
            pass

    proxy_urls = [v for k, v in proxies.items() if k in ("https", "http", "all") and v]
    local_dead: list[str] = []
    local_alive: list[str] = []
    for raw in proxy_urls:
        parsed = urllib.parse.urlparse(raw if "://" in raw else f"http://{raw}")
        host = (parsed.hostname or "").lower()
        port = parsed.port
        if host in ("127.0.0.1", "localhost", "::1") and port:
            try:
                with socket.create_connection((host, port), timeout=0.35):
                    local_alive.append(f"{host}:{port}")
            except OSError:
                local_dead.append(f"{host}:{port}")

    return {
        "proxies": proxies,
        "has_proxy": bool(proxy_urls),
        "reg_enable": reg_enable,
        "reg_server": reg_server,
        "local_alive": local_alive,
        "local_dead": local_dead,
    }


def _get_opener_modes(proxy_state: dict | None = None) -> list[tuple[str, urllib.request.OpenerDirector]]:
    """
    Возвращает упорядоченный список транспортов:
    если локальный системный прокси мёртв (WinError 10061), сначала идём напрямую.
    """
    st = proxy_state or _inspect_proxy_state()
    direct = ("без прокси", urllib.request.build_opener(urllib.request.ProxyHandler({})))
    if not st["has_proxy"]:
        return [direct]
    system = ("системный прокси", urllib.request.build_opener())
    if st["local_dead"] and not st["local_alive"]:
        return [direct, system]
    return [system, direct]


def _open_url_with_modes(
    url: str,
    headers: dict[str, str],
    timeout: float,
    proxy_state: dict | None = None,
):
    modes = _get_opener_modes(proxy_state)
    errors: list[str] = []
    for mode_name, opener in modes:
        req = urllib.request.Request(url, headers=headers)
        try:
            resp = opener.open(req, timeout=timeout)
            return resp, mode_name
        except urllib.error.HTTPError as exc:
            errors.append(f"{mode_name}: HTTP {exc.code}")
            if exc.code in (404, 403):
                raise
        except Exception as exc:
            errors.append(f"{mode_name}: {exc}")
    raise RuntimeError("; ".join(errors))


def _read_text_with_modes(
    url: str,
    headers: dict[str, str],
    timeout: float,
    proxy_state: dict | None = None,
) -> tuple[str, str, str]:
    resp, mode_name = _open_url_with_modes(url, headers, timeout, proxy_state)
    with resp:
        final_url = resp.geturl()
        body = resp.read().decode("utf-8", errors="ignore")
    return body, final_url, mode_name


def _parse_changelog_notes(changelog_text: str, ver: str) -> str:
    if not changelog_text or not ver:
        return ""
    pattern = re.compile(
        rf"^##\s+\[?v?{re.escape(ver)}\]?[^\n]*\n(.*?)(?=^##\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    m = pattern.search(changelog_text)
    return m.group(1).strip() if m else ""


def _parse_human_size(text: str) -> int:
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(B|KB|KiB|MB|MiB|GB|GiB)\b", text or "", re.IGNORECASE)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).upper()
    mult = {
        "B": 1,
        "KB": 1000,
        "KIB": 1024,
        "MB": 1000 * 1000,
        "MIB": 1024 * 1024,
        "GB": 1000 * 1000 * 1000,
        "GIB": 1024 * 1024 * 1024,
    }.get(unit, 1)
    return int(val * mult)


def _strip_html(raw: str) -> str:
    txt = re.sub(r"<br\s*/?>", "\n", raw or "", flags=re.IGNORECASE)
    txt = re.sub(r"</li>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<li[^>]*>", "- ", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html.unescape(txt)
    lines = [ln.rstrip() for ln in txt.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _check_via_github_api(
    repo: str,
    current_version: str,
    timeout: float,
    proxy_state: dict,
) -> UpdateInfo:
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    raw, _, mode_name = _read_text_with_modes(
        api_url,
        {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"HAPilot/{current_version}",
        },
        timeout,
        proxy_state,
    )
    data = json.loads(raw)
    tag = str(data.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV")
    html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases/latest")
    notes = str(data.get("body") or "").strip()
    if not latest_ver:
        raise ValueError("пустой tag_name в ответе GitHub API")

    assets = data.get("assets") or []
    asset_name, asset_url, asset_size = _select_platform_asset(assets)
    sha_url = _find_sha256sums_url(assets)
    return UpdateInfo(
        available=parse_version(latest_ver) > parse_version(current_version),
        current_version=current_version,
        latest_version=latest_ver,
        release_url=html_url,
        release_notes=notes,
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        can_auto_update=bool(asset_url) and (IS_WINDOWS or IS_LINUX),
        source_used=f"GitHub API ({mode_name})",
        sha256_url=sha_url,
        repo=repo,
    )


def _check_via_github_web(
    repo: str,
    current_version: str,
    timeout: float,
    proxy_state: dict,
) -> UpdateInfo:
    headers = {"User-Agent": f"HAPilot/{current_version}"}
    latest_ver = ""
    tag = ""
    notes = ""
    mode_used = ""

    # 1. Пробуем releases.atom (без API rate-limit)
    try:
        atom_url = f"https://github.com/{repo}/releases.atom"
        atom_xml, _, mode_used = _read_text_with_modes(atom_url, headers, timeout, proxy_state)
        root = ET.fromstring(atom_xml)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entry = root.find("a:entry", ns)
        if entry is not None:
            link_el = entry.find("a:link", ns)
            href = link_el.attrib.get("href", "") if link_el is not None else ""
            m_tag = re.search(r"/releases/tag/([^/?#]+)", href)
            if m_tag:
                tag = urllib.parse.unquote(m_tag.group(1))
                latest_ver = tag.lstrip("vV")
            content_el = entry.find("a:content", ns)
            if content_el is not None and content_el.text:
                notes = _strip_html(content_el.text)
    except Exception:
        pass

    # 2. Резерв: редирект /releases/latest
    if not latest_ver:
        _, final_url, mode_used = _read_text_with_modes(
            f"https://github.com/{repo}/releases/latest",
            headers,
            timeout,
            proxy_state,
        )
        m_tag = re.search(r"/releases/tag/([^/?#]+)", final_url)
        if not m_tag:
            raise ValueError("не удалось определить тег релиза из github.com/releases/latest")
        tag = urllib.parse.unquote(m_tag.group(1))
        latest_ver = tag.lstrip("vV")

    # 3. Получаем список ассетов через expanded_assets
    assets: list[dict] = []
    try:
        exp_url = f"https://github.com/{repo}/releases/expanded_assets/{urllib.parse.quote(tag)}"
        exp_html, _, _ = _read_text_with_modes(exp_url, headers, timeout, proxy_state)
        for li in re.findall(r"<li\b.*?</li>", exp_html, flags=re.DOTALL | re.IGNORECASE):
            m_href = re.search(r'href="([^"]+/releases/download/[^"]+)"', li)
            if not m_href:
                continue
            rel_href = html.unescape(m_href.group(1))
            full_url = urllib.parse.urljoin("https://github.com", rel_href)
            fname = Path(urllib.parse.urlparse(full_url).path).name
            assets.append({
                "name": fname,
                "browser_download_url": full_url,
                "size": _parse_human_size(li),
            })
    except Exception:
        pass

    asset_name, asset_url, asset_size = _select_platform_asset(assets)
    sha_url = _find_sha256sums_url(assets)

    if not asset_url and (IS_WINDOWS or IS_LINUX):
        asset_name, asset_url = _synthesize_expected_asset(repo, latest_ver)

    return UpdateInfo(
        available=parse_version(latest_ver) > parse_version(current_version),
        current_version=current_version,
        latest_version=latest_ver,
        release_url=f"https://github.com/{repo}/releases/tag/{tag}",
        release_notes=notes,
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        can_auto_update=bool(asset_url) and (IS_WINDOWS or IS_LINUX),
        source_used=f"GitHub Web ({mode_used})",
        sha256_url=sha_url,
        repo=repo,
    )


def _synthesize_expected_asset(repo: str, ver: str) -> tuple[str, str]:
    if IS_WINDOWS:
        name = f"HAPilot-Client-Setup-{ver}.exe"
    elif IS_LINUX:
        name = f"hapilot-client_{ver}_amd64.deb"
    else:
        return "", ""
    return name, f"https://github.com/{repo}/releases/download/v{ver}/{name}"


def _check_via_jsdelivr(
    repo: str,
    current_version: str,
    timeout: float,
    proxy_state: dict,
) -> UpdateInfo:
    headers = {"User-Agent": f"HAPilot/{current_version}"}
    ver_url = f"https://cdn.jsdelivr.net/gh/{repo}@main/VERSION"
    ver_txt, _, mode_used = _read_text_with_modes(ver_url, headers, timeout, proxy_state)
    latest_ver = ver_txt.strip().lstrip("vV")
    if not re.fullmatch(r"\d+\.\d+\.\d+", latest_ver):
        raise ValueError(f"некорректный VERSION из jsDelivr: {latest_ver!r}")

    notes = ""
    try:
        cl_url = f"https://cdn.jsdelivr.net/gh/{repo}@v{latest_ver}/CHANGELOG.md"
        cl_txt, _, _ = _read_text_with_modes(cl_url, headers, timeout, proxy_state)
        notes = _parse_changelog_notes(cl_txt, latest_ver)
    except Exception:
        try:
            cl_url = f"https://cdn.jsdelivr.net/gh/{repo}@main/CHANGELOG.md"
            cl_txt, _, _ = _read_text_with_modes(cl_url, headers, timeout, proxy_state)
            notes = _parse_changelog_notes(cl_txt, latest_ver)
        except Exception:
            pass

    asset_name, asset_url = _synthesize_expected_asset(repo, latest_ver)
    sha_url = f"https://github.com/{repo}/releases/download/v{latest_ver}/SHA256SUMS.txt"

    return UpdateInfo(
        available=parse_version(latest_ver) > parse_version(current_version),
        current_version=current_version,
        latest_version=latest_ver,
        release_url=f"https://github.com/{repo}/releases/tag/v{latest_ver}",
        release_notes=notes,
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=0,
        can_auto_update=bool(asset_url) and (IS_WINDOWS or IS_LINUX),
        source_used=f"jsDelivr CDN ({mode_used})",
        sha256_url=sha_url,
        repo=repo,
    )


def check_latest_release(
    repo: str,
    current_version: str,
    timeout: float = 8.0,
) -> UpdateInfo:
    """Запрашивает последний релиз с каскадным переключением маршрутов и обходом сбойного прокси."""
    proxy_state = _inspect_proxy_state()
    errors: list[str] = []

    for label, fn in (
        ("GitHub API", _check_via_github_api),
        ("GitHub Web", _check_via_github_web),
        ("jsDelivr CDN", _check_via_jsdelivr),
    ):
        try:
            info = fn(repo, current_version, timeout, proxy_state)
            log.debug("Проверка обновлений успешна через %s: v%s", info.source_used, info.latest_version)
            return info
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and label == "GitHub API":
                errors.append(f"{label}: релизы не найдены (HTTP 404)")
            elif exc.code == 403 and label == "GitHub API":
                errors.append(f"{label}: лимит API (HTTP 403)")
            else:
                errors.append(f"{label}: HTTP {exc.code}")
        except Exception as exc:
            errors.append(f"{label}: {exc}")

    proxy_hint = ""
    if proxy_state["local_dead"]:
        proxy_hint = (
            f" Обнаружен неотвечающий системный прокси {', '.join(proxy_state['local_dead'])}."
        )

    return UpdateInfo(
        available=False,
        current_version=current_version,
        error=f"Не удалось проверить обновления ({'; '.join(errors)}).{proxy_hint}",
        repo=repo,
    )


def _fetch_expected_sha256(info: UpdateInfo, proxy_state: dict, timeout: float = 8.0) -> str:
    if info.sha256:
        return info.sha256
    if not info.sha256_url or not info.asset_name:
        return ""

    candidates = [info.sha256_url] + [f"{m}{info.sha256_url}" for m in RELEASE_MIRROR_PREFIXES]
    headers = {"User-Agent": f"HAPilot/{info.current_version}"}
    for url in candidates:
        try:
            text, _, _ = _read_text_with_modes(url, headers, timeout, proxy_state)
            for line in text.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and Path(parts[-1].lstrip("*")).name == info.asset_name:
                    digest = parts[0].lower()
                    if re.fullmatch(r"[0-9a-f]{64}", digest):
                        return digest
        except Exception:
            continue
    return ""


def _validate_installer_magic(path: Path) -> None:
    with path.open("rb") as f:
        head = f.read(16)
    low = path.name.lower()
    if low.endswith(".exe") and not head.startswith(b"MZ"):
        raise RuntimeError("Скачанный .exe повреждён или сервер вернул HTML вместо установщика.")
    if low.endswith(".deb") and not head.startswith(b"!<arch>\n"):
        raise RuntimeError("Скачанный .deb повреждён или сервер вернул HTML вместо пакета.")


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
    timeout: float = 25.0,
) -> Path:
    """Скачивает установщик с перебором прямого/прокси маршрутов и зеркал, проверяя целостность."""
    if not info.asset_url or not info.asset_name:
        raise RuntimeError("В релизе отсутствует установочный файл для вашей ОС.")

    safe_name = Path(info.asset_name).name
    update_dir = _get_update_dir()
    final_path = update_dir / safe_name
    part_path = update_dir / f"{safe_name}.part"

    proxy_state = _inspect_proxy_state()
    expected_sha256 = _fetch_expected_sha256(info, proxy_state)

    candidate_urls = [info.asset_url] + [
        f"{prefix}{info.asset_url}" for prefix in RELEASE_MIRROR_PREFIXES
    ]
    modes = _get_opener_modes(proxy_state)
    headers = {
        "Accept": "application/octet-stream",
        "User-Agent": f"HAPilot/{info.current_version}",
    }

    last_errors: list[str] = []
    for url in candidate_urls:
        for mode_name, opener in modes:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Загрузка отменена пользователем.")

            downloaded = 0
            hasher = hashlib.sha256()
            try:
                req = urllib.request.Request(url, headers=headers)
                with opener.open(req, timeout=timeout) as resp:
                    ctype = str(resp.headers.get("Content-Type") or "").lower()
                    if "text/html" in ctype:
                        raise RuntimeError(f"сервер вернул HTML ({ctype})")
                    total = int(resp.headers.get("Content-Length") or info.asset_size or 0)
                    with open(part_path, "wb") as f:
                        while True:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Загрузка отменена пользователем.")
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
                            hasher.update(chunk)
                            downloaded += len(chunk)
                            if progress_cb:
                                progress_cb(downloaded, total)

                if downloaded <= 0:
                    raise RuntimeError("скачан пустой файл")
                if info.asset_size > 0 and downloaded != info.asset_size:
                    raise RuntimeError(f"неполный размер ({downloaded} из {info.asset_size} байт)")
                _validate_installer_magic(part_path)
                if expected_sha256:
                    actual = hasher.hexdigest().lower()
                    if actual != expected_sha256:
                        raise RuntimeError(
                            f"не совпал SHA-256 (ожидался {expected_sha256[:12]}..., получен {actual[:12]}...)"
                        )

                part_path.replace(final_path)
                if IS_LINUX:
                    try:
                        os.chmod(final_path, 0o644)
                    except OSError:
                        pass
                log.info("Файл обновления скачан (%s, %s): %s (%d байт)", url, mode_name, final_path, downloaded)
                return final_path
            except InterruptedError:
                part_path.unlink(missing_ok=True)
                raise
            except Exception as exc:
                part_path.unlink(missing_ok=True)
                host = urllib.parse.urlparse(url).netloc
                last_errors.append(f"{host} [{mode_name}]: {exc}")

    raise RuntimeError("Не удалось скачать обновление ни по одному из маршрутов: " + "; ".join(last_errors))


def diagnose_update_connection(repo: str, current_version: str, timeout: float = 5.0) -> str:
    """Выполняет подробную диагностику сети, прокси, DNS и всех маршрутов обновления GitHub."""
    lines: list[str] = []
    proxy_state = _inspect_proxy_state()

    lines.append("=== 1. Системный прокси ===")
    if IS_WINDOWS:
        lines.append(f"Реестр ProxyEnable: {proxy_state['reg_enable']}, ProxyServer: {proxy_state['reg_server'] or '(пусто)'}")
    lines.append(f"urllib.getproxies(): {proxy_state['proxies'] or '(нет)'}")
    if proxy_state["local_dead"]:
        lines.append(
            f"[!] Локальный прокси не отвечает (причина WinError 10061): {', '.join(proxy_state['local_dead'])}"
        )
    elif proxy_state["local_alive"]:
        lines.append(f"[OK] Локальный прокси активен: {', '.join(proxy_state['local_alive'])}")

    lines.append("\n=== 2. DNS-разрешение ===")
    for host in (
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "cdn.jsdelivr.net",
        "ghfast.top",
        "gh-proxy.com",
    ):
        t0 = time.monotonic()
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            ips = sorted({i[4][0] for i in infos})[:3]
            ms = int((time.monotonic() - t0) * 1000)
            lines.append(f"[OK] {host} -> {', '.join(ips)} ({ms} мс)")
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            lines.append(f"[ERR] {host} ({ms} мс): {exc}")

    lines.append("\n=== 3. Проверка маршрутов обновлений ===")
    modes = _get_opener_modes(proxy_state)
    probe_urls = [
        ("GitHub API", f"https://api.github.com/repos/{repo}/releases/latest"),
        ("GitHub Atom", f"https://github.com/{repo}/releases.atom"),
        ("jsDelivr CDN", f"https://cdn.jsdelivr.net/gh/{repo}@main/VERSION"),
        ("Mirror ghfast.top", f"https://ghfast.top/https://raw.githubusercontent.com/{repo}/main/VERSION"),
        ("Mirror gh-proxy.com", f"https://gh-proxy.com/https://raw.githubusercontent.com/{repo}/main/VERSION"),
    ]
    for label, url in probe_urls:
        for mode_name, opener in modes:
            t0 = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": f"HAPilot/{current_version}"})
                with opener.open(req, timeout=timeout) as resp:
                    _ = resp.read(256)
                    ms = int((time.monotonic() - t0) * 1000)
                    lines.append(f"[OK] {label} [{mode_name}]: HTTP {resp.status} ({ms} мс)")
            except urllib.error.HTTPError as exc:
                ms = int((time.monotonic() - t0) * 1000)
                lines.append(f"[WARN] {label} [{mode_name}]: HTTP {exc.code} ({ms} мс)")
            except Exception as exc:
                ms = int((time.monotonic() - t0) * 1000)
                lines.append(f"[ERR] {label} [{mode_name}] ({ms} мс): {exc}")

    lines.append("\n=== 4. Итог проверки релиза ===")
    info = check_latest_release(repo, current_version, timeout=timeout)
    if info.error:
        lines.append(f"[ERR] {info.error}")
    else:
        lines.append(
            f"[OK] Маршрут: {info.source_used} | Текущая: v{info.current_version} | Последняя: v{info.latest_version}"
        )
        lines.append(f"Файл для ОС: {info.asset_name or '(нет)'}")

    return "\n".join(lines)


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
    log_path = update_dir / "update.log"
    inno_log_path = update_dir / "inno_setup.log"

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
    [string]$AppExe,
    [string]$LogPath,
    [string]$InnoLogPath
)
$ErrorActionPreference = "Continue"

function Write-Log([string]$Msg) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $LogPath -Value "[$ts] $Msg" -Encoding UTF8 -ErrorAction SilentlyContinue
}

Set-Content -LiteralPath $LogPath -Value "" -Encoding UTF8 -ErrorAction SilentlyContinue
Write-Log "Updater started. OldPid=$OldPid Installer=$Installer AppExe=$AppExe"

$hasForms = $false
try {
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing -ErrorAction Stop
    [System.Windows.Forms.Application]::EnableVisualStyles()
    $hasForms = $true
} catch {
    Write-Log "WinForms unavailable: $_"
}

$form = $null
$lblStep = $null
$lblSub = $null
$pb = $null

function Pump-UI {
    if ($hasForms -and $form -and -not $form.IsDisposed) {
        [System.Windows.Forms.Application]::DoEvents()
    }
}

function Set-Stage([string]$StepText, [string]$SubText, [int]$Percent) {
    Write-Log "STAGE [$Percent%]: $StepText | $SubText"
    if ($hasForms -and $form -and -not $form.IsDisposed) {
        $lblStep.Text = $StepText
        $lblSub.Text = $SubText
        if ($Percent -lt 0) {
            $pb.Style = [System.Windows.Forms.ProgressBarStyle]::Marquee
        } else {
            $pb.Style = [System.Windows.Forms.ProgressBarStyle]::Continuous
            $pb.Value = [Math]::Max(0, [Math]::Min(100, $Percent))
        }
        Pump-UI
    }
}

if ($hasForms) {
    $form = New-Object System.Windows.Forms.Form
    $form.Text = "HAPilot Client — Обновление"
    $form.Size = New-Object System.Drawing.Size(470, 170)
    $form.StartPosition = "CenterScreen"
    $form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedDialog
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.ControlBox = $false
    $form.Font = New-Object System.Drawing.Font("Segoe UI", 9.5)

    $lblStep = New-Object System.Windows.Forms.Label
    $lblStep.Location = New-Object System.Drawing.Point(18, 16)
    $lblStep.Size = New-Object System.Drawing.Size(420, 24)
    $lblStep.Font = New-Object System.Drawing.Font("Segoe UI", 10, [System.Drawing.FontStyle]::Bold)
    $form.Controls.Add($lblStep)

    $lblSub = New-Object System.Windows.Forms.Label
    $lblSub.Location = New-Object System.Drawing.Point(18, 44)
    $lblSub.Size = New-Object System.Drawing.Size(420, 32)
    $lblSub.ForeColor = [System.Drawing.Color]::FromArgb(90, 90, 90)
    $form.Controls.Add($lblSub)

    $pb = New-Object System.Windows.Forms.ProgressBar
    $pb.Location = New-Object System.Drawing.Point(18, 86)
    $pb.Size = New-Object System.Drawing.Size(420, 22)
    $pb.Minimum = 0
    $pb.Maximum = 100
    $form.Controls.Add($pb)

    $form.Show()
    Pump-UI
}

try {
    Set-Stage "Шаг 1/3: Завершение HAPilot Client..." "Ожидание закрытия процесса (PID $OldPid)" 15
    for ($i = 0; $i -lt 30; $i++) {
        if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 300
        Pump-UI
    }
    if (Get-Process -Id $OldPid -ErrorAction SilentlyContinue) {
        Write-Log "Force stopping OldPid=$OldPid"
        Stop-Process -Id $OldPid -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 600
        Pump-UI
    }

    $appDir = if ($AppExe) { Split-Path -Parent $AppExe } else { "" }
    if ($appDir) {
        foreach ($pname in @("HAPilot", "QtWebEngineProcess")) {
            Get-Process -Name $pname -ErrorAction SilentlyContinue | ForEach-Object {
                try {
                    if ($_.Path -and $_.Path.StartsWith($appDir, [System.StringComparison]::OrdinalIgnoreCase)) {
                        Write-Log "Stopping leftover process $($_.Name) (PID $($_.Id))"
                        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
                    }
                } catch {}
            }
        }
        Start-Sleep -Milliseconds 400
        Pump-UI
    }

    Set-Stage "Шаг 2/3: Установка и замена файлов..." "Выполняется установка обновления (см. окно установщика)" -1
    $argsList = @(
        "/SILENT",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
        "/FORCECLOSEAPPLICATIONS",
        "/LOG=`"$InnoLogPath`""
    )
    Write-Log "Launching installer: $Installer $($argsList -join ' ')"
    $proc = Start-Process -FilePath $Installer -ArgumentList $argsList -PassThru
    while ($proc -and -not $proc.HasExited) {
        Start-Sleep -Milliseconds 150
        Pump-UI
    }
    $exitCode = if ($proc) { $proc.ExitCode } else { -1 }
    Write-Log "Installer exited with code $exitCode"

    $candidates = @(
        $AppExe,
        (Join-Path $env:LOCALAPPDATA "Programs\HAPilot\HAPilot.exe"),
        (Join-Path $env:ProgramFiles "HAPilot\HAPilot.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "HAPilot\HAPilot.exe")
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
    $target = $candidates | Select-Object -First 1

    if ($exitCode -eq 0) {
        Remove-Item -LiteralPath $Installer -Force -ErrorAction SilentlyContinue
        Set-Stage "Шаг 3/3: Изменения применены!" "Запуск обновлённого HAPilot Client..." 100
        Start-Sleep -Milliseconds 600
        Pump-UI
        if ($target) {
            Write-Log "Relaunching: $target --show"
            Start-Process -FilePath $target -ArgumentList "--show"
        } else {
            Write-Log "Target HAPilot.exe not found after install!"
            if ($hasForms) {
                [System.Windows.Forms.MessageBox]::Show(
                    "Обновление завершено, но не найден HAPilot.exe для автозапуска.`nЛог: $LogPath",
                    "HAPilot Client",
                    [System.Windows.Forms.MessageBoxButtons]::OK,
                    [System.Windows.Forms.MessageBoxIcon]::Warning
                ) | Out-Null
            }
        }
    } else {
        Write-Log "Install failed with exit code $exitCode"
        if ($hasForms) {
            [System.Windows.Forms.MessageBox]::Show(
                "Установка обновления не завершилась (код $exitCode).`nПодробности в логе: $LogPath",
                "Ошибка обновления HAPilot Client",
                [System.Windows.Forms.MessageBoxButtons]::OK,
                [System.Windows.Forms.MessageBoxIcon]::Error
            ) | Out-Null
        }
        if ($target) {
            Start-Process -FilePath $target -ArgumentList "--show"
        }
    }
} catch {
    Write-Log "Unhandled updater exception: $_"
    if ($hasForms) {
        [System.Windows.Forms.MessageBox]::Show(
            "Ошибка при обновлении: $_`nЛог: $LogPath",
            "Ошибка обновления HAPilot Client",
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
    }
} finally {
    if ($form -and -not $form.IsDisposed) {
        $form.Close()
        $form.Dispose()
    }
    Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
}
"""
    # UTF-8 с BOM обязателен для PowerShell 5.1 при кириллице в тексте и путях Windows
    script_path.write_text(ps_script, encoding="utf-8-sig")

    ps_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    ps_bin = str(ps_exe) if ps_exe.is_file() else (shutil.which("powershell.exe") or "powershell.exe")

    # ВАЖНО: не передавать DETACHED_PROCESS — с ним powershell.exe завершается сразу без выполнения скрипта.
    flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        subprocess.Popen(
            [
                ps_bin,
                "-NoProfile",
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
                "-LogPath",
                str(log_path),
                "-InnoLogPath",
                str(inno_log_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except Exception as exc:
        return False, f"Не удалось запустить установщик Windows: {exc}"

    log.info("Запущен обновлятор Windows (%s), лог: %s", installer.name, log_path)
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

"""Платформенные драйверы: аудио/выходы, медиа+обложки, питание, блокировка, простой, мик/камера, телеметрия."""

import asyncio
import ctypes
import hashlib
import logging
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

try:
    import psutil
except ImportError:
    psutil = None

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    from ctypes import wintypes

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    class _SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", wintypes.BYTE),
            ("BatteryFlag", wintypes.BYTE),
            ("BatteryLifePercent", wintypes.BYTE),
            ("SystemStatusFlag", wintypes.BYTE),
            ("BatteryLifeTime", wintypes.DWORD),
            ("BatteryFullLifeTime", wintypes.DWORD),
        ]

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    DBusAddress = None
    HeaderFields = None
    MatchRule = None
    MessageType = None
    new_method_call = None
    jeepney_message_bus = None
    open_dbus_router = None
else:
    try:
        from jeepney import DBusAddress, HeaderFields, MatchRule, MessageType, new_method_call
        from jeepney.bus_messages import message_bus as jeepney_message_bus
        from jeepney.io.threading import open_dbus_router
    except ImportError:
        DBusAddress = None
        HeaderFields = None
        MatchRule = None
        MessageType = None
        new_method_call = None
        jeepney_message_bus = None
        open_dbus_router = None

log = logging.getLogger("hapilot")
WINDOWS_APP_ID = "Radlubit.HAPilot"
MAX_VALID_DURATION_SEC = 86400 * 7
MAX_ARTWORK_BYTES = 2 * 1024 * 1024

BROWSER_MARKERS = (
    "chrome", "chromium", "firefox", "msedge", "edge",
    "yandex", "brave", "opera", "vivaldi", "librewolf", "waterfox", "browser.exe",
)

TITLE_TO_SITE = (
    ("discord", "discord.com"),
    ("google meet", "meet.google.com"),
    ("телемост", "telemost.yandex.ru"),
    ("telemost", "telemost.yandex.ru"),
    ("zoom", "zoom.us"),
    ("telegram", "web.telegram.org"),
    ("microsoft teams", "teams.microsoft.com"),
    ("jitsi", "meet.jit.si"),
    ("whatsapp", "web.whatsapp.com"),
    ("youtube", "youtube.com"),
    ("twitch", "twitch.tv"),
    ("вконтакте", "vk.com"),
    ("vk звонки", "vk.com"),
    ("vk calls", "vk.com"),
    ("kontur.talk", "ktalk.ru"),
    ("толк", "ktalk.ru"),
    ("sberjazz", "salutejazz.ru"),
    ("salutejazz", "salutejazz.ru"),
    ("skype", "web.skype.com"),
)


def is_browser_app(name: str) -> bool:
    low = (name or "").lower()
    return any(m in low for m in BROWSER_MARKERS)


def extract_site_from_title(title: str) -> str:
    low = (title or "").lower()
    for needle, domain in TITLE_TO_SITE:
        if needle in low:
            return domain
    cleaned = re.sub(
        r"\s*[-—|]\s*(Google Chrome|Chromium|Mozilla Firefox|Microsoft Edge|Яндекс Браузер|Yandex|Brave|Opera|Vivaldi).*$",
        "",
        title or "",
        flags=re.IGNORECASE,
    ).strip()
    m_dom = re.search(r"\b([a-z0-9-]+\.[a-z]{2,10})\b", cleaned.lower())
    if m_dom:
        return m_dom.group(1)
    return cleaned[:48] if cleaned else ""


def _detect_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return fallback or "image/jpeg"


def _format_uptime(seconds: int) -> str:
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days}д")
    if hours or days:
        parts.append(f"{hours}ч")
    parts.append(f"{mins}м")
    return " ".join(parts)


class _BaseTelemetryMixin:
    def _init_telemetry(self) -> None:
        if psutil is not None:
            try:
                psutil.cpu_percent(interval=None)
            except Exception:
                pass

    def get_cpu_temp(self) -> float | None:
        if psutil is not None and hasattr(psutil, "sensors_temperatures"):
            try:
                temps = psutil.sensors_temperatures() or {}
                for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "x86_pkg_temp", "acpitz"):
                    entries = temps.get(key)
                    if entries:
                        vals = [e.current for e in entries if e.current is not None and 0 < e.current < 130]
                        if vals:
                            return round(max(vals), 1)
                for entries in temps.values():
                    vals = [e.current for e in entries if e.current is not None and 0 < e.current < 130]
                    if vals:
                        return round(max(vals), 1)
            except Exception:
                pass
        if not IS_WINDOWS:
            troot = Path("/sys/class/thermal")
            if troot.is_dir():
                for z in sorted(troot.glob("thermal_zone*/temp")):
                    try:
                        val = int(z.read_text(encoding="utf-8").strip()) / 1000.0
                        if 0 < val < 130:
                            return round(val, 1)
                    except (OSError, ValueError):
                        continue
        return None

    def get_telemetry(self, perms: dict) -> dict:
        out: dict = {}
        if psutil is None:
            return out

        if perms.get("allow_cpu", True):
            try:
                out["cpu_percent"] = round(float(psutil.cpu_percent(interval=None)), 1)
            except Exception:
                pass

        if perms.get("allow_ram", True):
            try:
                vm = psutil.virtual_memory()
                out["ram_percent"] = round(float(vm.percent), 1)
                out["ram_used_gb"] = round((vm.total - vm.available) / (1024 ** 3), 2)
                out["ram_total_gb"] = round(vm.total / (1024 ** 3), 2)
            except Exception:
                pass

        if perms.get("allow_disk", True):
            mount = "C:\\" if IS_WINDOWS else "/"
            try:
                du = psutil.disk_usage(mount)
                out["disk_percent"] = round(float(du.percent), 1)
                out["disk_free_gb"] = round(du.free / (1024 ** 3), 1)
                out["disk_total_gb"] = round(du.total / (1024 ** 3), 1)
                out["disk_mount"] = mount
            except Exception:
                pass

        if perms.get("allow_temp", True):
            temp = self.get_cpu_temp()
            if temp is not None:
                out["cpu_temp"] = temp

        if perms.get("allow_uptime", True):
            try:
                up_sec = int(max(0.0, time.time() - psutil.boot_time()))
                out["uptime_hours"] = round(up_sec / 3600.0, 2)
                out["uptime_text"] = _format_uptime(up_sec)
            except Exception:
                pass

        return out


class LinuxBackend(_BaseTelemetryMixin):
    os_name = f"Ubuntu / Linux ({platform.release()})"

    def __init__(self) -> None:
        self._init_telemetry()
        self._active_player: str = ""
        self._output_map: dict[str, str] = {}
        self._art_cache_url: str = ""
        self._art_cache_data: tuple[bytes | None, str, str] = (None, "image/jpeg", "")
        self._notify_lock = threading.Lock()
        self._pending_notifications: dict[int, dict] = {}
        self._dbus_router = None
        self._dbus_ready = threading.Event()
        self._dbus_stop = threading.Event()
        self._dbus_thread: threading.Thread | None = None

    def shutdown(self) -> None:
        self._dbus_stop.set()

    @staticmethod
    def _clean_env() -> dict[str, str]:
        env = os.environ.copy()
        if getattr(sys, "frozen", False):
            orig = env.get("LD_LIBRARY_PATH_ORIG")
            if orig is None:
                env.pop("LD_LIBRARY_PATH", None)
            else:
                env["LD_LIBRARY_PATH"] = orig
        return env

    @classmethod
    def _run_ex(cls, cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=cls._clean_env(),
            )
            return r.returncode, r.stdout.strip(), r.stderr.strip()
        except Exception:
            return -1, "", ""

    @classmethod
    def _run(cls, cmd: list[str], timeout: float = 2.0) -> tuple[int, str]:
        rc, out, _ = cls._run_ex(cmd, timeout=timeout)
        return rc, out

    @staticmethod
    def _parse_us(raw: str) -> float | None:
        raw = raw.strip()
        if not raw:
            return None
        try:
            val = float(raw) / 1_000_000.0
            return val if val >= 0.0 else None
        except ValueError:
            return None

    # --- Аудио и переключение выходов ---

    def get_audio(self) -> tuple[float, bool]:
        if shutil.which("wpctl"):
            rc, out = self._run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
            if rc == 0 and out:
                m = re.search(r"Volume:\s*([0-9.]+)", out)
                vol = max(0.0, min(1.0, float(m.group(1)))) if m else 0.0
                return round(vol, 2), "[MUTED]" in out
        if shutil.which("pactl"):
            rc1, o1 = self._run(["pactl", "get-sink-volume", "@DEFAULT_AUDIO_SINK@"])
            rc2, o2 = self._run(["pactl", "get-sink-mute", "@DEFAULT_AUDIO_SINK@"])
            m = re.search(r"(\d+)%", o1) if rc1 == 0 else None
            vol = max(0.0, min(1.0, int(m.group(1)) / 100.0)) if m else 0.0
            return round(vol, 2), (rc2 == 0 and "yes" in o2.lower())
        return 0.0, False

    def set_volume(self, pct: int) -> None:
        pct = max(0, min(100, int(round(pct))))
        if shutil.which("wpctl"):
            self._run(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{pct / 100:.2f}"])
        elif shutil.which("pactl"):
            self._run(["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", f"{pct}%"])

    def step_volume(self, delta_pct: int) -> None:
        sign = "+" if delta_pct >= 0 else "-"
        if shutil.which("wpctl"):
            self._run(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{abs(delta_pct)}%{sign}"])
        elif shutil.which("pactl"):
            self._run(["pactl", "set-sink-volume", "@DEFAULT_AUDIO_SINK@", f"{sign}{abs(delta_pct)}%"])

    def set_mute(self, muted: bool) -> None:
        if shutil.which("wpctl"):
            self._run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if muted else "0"])
        elif shutil.which("pactl"):
            self._run(["pactl", "set-sink-mute", "@DEFAULT_AUDIO_SINK@", "1" if muted else "0"])

    def get_audio_outputs(self) -> tuple[str | None, list[str]]:
        if shutil.which("pactl"):
            rc_def, default_sink = self._run(["pactl", "get-default-sink"])
            rc, out = self._run(["pactl", "list", "sinks"])
            if rc == 0 and out:
                mapping: dict[str, str] = {}
                names: list[str] = []
                current: str | None = None
                for block in re.split(r"(?m)^Sink #\d+", out):
                    if not block.strip():
                        continue
                    m_name = re.search(r"^\s*Name:\s*(.+)$", block, re.MULTILINE)
                    m_desc = re.search(r"^\s*Description:\s*(.+)$", block, re.MULTILINE)
                    if not m_name:
                        continue
                    sname = m_name.group(1).strip()
                    desc = (m_desc.group(1).strip() if m_desc else sname) or sname
                    label = desc
                    idx = 2
                    while label in mapping:
                        label = f"{desc} ({idx})"
                        idx += 1
                    mapping[label] = sname
                    names.append(label)
                    if rc_def == 0 and sname == default_sink.strip():
                        current = label
                self._output_map = mapping
                return current, names

        if shutil.which("wpctl"):
            rc, out = self._run(["wpctl", "status"])
            if rc == 0 and out:
                in_audio = False
                in_sinks = False
                mapping = {}
                names = []
                current = None
                for line in out.splitlines():
                    if line.startswith("Audio"):
                        in_audio = True
                        continue
                    if in_audio and re.match(r"^[A-Z]", line):
                        break
                    if not in_audio:
                        continue
                    if "Sinks:" in line:
                        in_sinks = True
                        continue
                    if in_sinks:
                        if re.search(r"(Sources|Filters|Streams):", line):
                            break
                        m = re.search(r"(\*?)\s*(\d+)\.\s+(.+?)(?:\s+\[vol:.*)?$", line)
                        if m:
                            is_def = m.group(1) == "*"
                            sid = m.group(2)
                            desc = m.group(3).strip()
                            label = desc
                            idx = 2
                            while label in mapping:
                                label = f"{desc} ({idx})"
                                idx += 1
                            mapping[label] = f"wpctl:{sid}"
                            names.append(label)
                            if is_def:
                                current = label
                self._output_map = mapping
                return current, names

        return None, []

    def set_audio_output(self, label: str) -> None:
        if label not in self._output_map:
            self.get_audio_outputs()
        target = self._output_map.get(label)
        if not target:
            return
        if target.startswith("wpctl:") and shutil.which("wpctl"):
            self._run(["wpctl", "set-default", target.split(":", 1)[1]])
            return
        if shutil.which("pactl"):
            self._run(["pactl", "set-default-sink", target])
            rc, out = self._run(["pactl", "list", "short", "sink-inputs"])
            if rc == 0 and out:
                for line in out.splitlines():
                    parts = line.split()
                    if parts and parts[0].isdigit():
                        self._run(["pactl", "move-sink-input", parts[0], target])

    # --- Медиа и обложки ---

    def _fetch_artwork(self, art_url: str) -> tuple[bytes | None, str, str]:
        art_url = art_url.strip()
        if not art_url:
            self._art_cache_url = ""
            self._art_cache_data = (None, "image/jpeg", "")
            return self._art_cache_data
        if art_url == self._art_cache_url:
            return self._art_cache_data

        raw: bytes | None = None
        mime = "image/jpeg"
        try:
            if art_url.startswith("file://"):
                p = Path(urllib.parse.unquote(urllib.parse.urlparse(art_url).path))
                if p.is_file() and p.stat().st_size <= MAX_ARTWORK_BYTES:
                    raw = p.read_bytes()
            elif art_url.startswith(("http://", "https://")):
                req = urllib.request.Request(art_url, headers={"User-Agent": "HAPilot/1.0"})
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    mime = (resp.headers.get_content_type() or "image/jpeg").lower()
                    data = resp.read(MAX_ARTWORK_BYTES + 1)
                    if 0 < len(data) <= MAX_ARTWORK_BYTES:
                        raw = data
        except Exception as exc:
            log.debug("Linux artwork load error (%s): %s", art_url, exc)

        if raw:
            mime = _detect_image_mime(raw, mime)
            digest = hashlib.md5(raw).hexdigest()[:12]
            self._art_cache_url = art_url
            self._art_cache_data = (raw, mime, digest)
        else:
            self._art_cache_url = ""
            self._art_cache_data = (None, "image/jpeg", "")
        return self._art_cache_data

    def get_media(self, fetch_artwork: bool = True) -> dict | None:
        empty = {
            "state": "idle",
            "title": "",
            "artist": "",
            "album": "",
            "app_name": "",
            "duration": None,
            "position": None,
            "artwork_bytes": None,
            "artwork_type": "image/jpeg",
            "artwork_hash": "",
        }
        if not shutil.which("playerctl"):
            self._active_player = ""
            return empty

        rc, out, err = self._run_ex([
            "playerctl", "-a", "metadata", "--format",
            "{{status}}\x1f{{title}}\x1f{{artist}}\x1f{{album}}\x1f{{playerName}}\x1f{{mpris:length}}\x1f{{position}}\x1f{{mpris:artUrl}}",
        ])
        if rc != 0:
            if "no player" in err.lower():
                self._active_player = ""
                return empty
            return None

        if not out:
            self._active_player = ""
            return empty

        smap = {"playing": "playing", "paused": "paused", "stopped": "idle"}
        chosen = dict(empty)
        chosen_art_url = ""
        for line in out.splitlines():
            parts = (line.split("\x1f") + [""] * 8)[:8]
            st = smap.get(parts[0].strip().lower(), "idle")
            dur = self._parse_us(parts[5])
            if dur is not None and (dur <= 0.0 or dur > MAX_VALID_DURATION_SEC):
                dur = None
            pos = self._parse_us(parts[6])
            if pos is not None and dur is not None:
                pos = min(pos, dur)

            item = {
                "state": st,
                "title": parts[1].strip(),
                "artist": parts[2].strip(),
                "album": parts[3].strip(),
                "app_name": parts[4].strip(),
                "duration": round(dur, 1) if dur is not None else None,
                "position": round(pos, 1) if pos is not None else None,
                "artwork_bytes": None,
                "artwork_type": "image/jpeg",
                "artwork_hash": "",
            }
            if st == "playing":
                chosen = item
                chosen_art_url = parts[7].strip()
                break
            if st == "paused" and chosen["state"] == "idle":
                chosen = item
                chosen_art_url = parts[7].strip()

        self._active_player = chosen["app_name"]

        if chosen["state"] in ("playing", "paused") and chosen["position"] is None:
            cmd = ["playerctl", "-p", self._active_player, "position"] if self._active_player else ["playerctl", "position"]
            prc, pout, _ = self._run_ex(cmd)
            if prc == 0 and pout:
                try:
                    p = max(0.0, float(pout))
                    if chosen["duration"] is not None:
                        p = min(p, chosen["duration"])
                    chosen["position"] = round(p, 1)
                except ValueError:
                    pass

        if fetch_artwork and chosen["state"] in ("playing", "paused") and chosen_art_url:
            raw, mime, digest = self._fetch_artwork(chosen_art_url)
            chosen["artwork_bytes"] = raw
            chosen["artwork_type"] = mime
            chosen["artwork_hash"] = digest

        return chosen

    def _run_playerctl(self, args: list[str]) -> bool:
        if not shutil.which("playerctl"):
            return False
        if self._active_player:
            rc, _, _ = self._run_ex(["playerctl", "-p", self._active_player, *args])
            if rc == 0:
                return True
        rc, _, _ = self._run_ex(["playerctl", *args])
        return rc == 0

    def media_cmd(self, action: str) -> None:
        cmap = {
            "play": "play",
            "pause": "pause",
            "play_pause": "play-pause",
            "stop": "stop",
            "next": "next",
            "previous": "previous",
        }
        if action in cmap:
            self._run_playerctl([cmap[action]])

    def media_seek(self, position_sec: float) -> None:
        pos = max(0.0, float(position_sec))
        self._run_playerctl(["position", f"{pos:.2f}"])

    def media_seek_relative(self, delta_sec: float, fallback_pos: float | None = None) -> None:
        delta = float(delta_sec)
        if delta == 0.0:
            return
        arg = f"{abs(delta):.2f}+" if delta > 0 else f"{abs(delta):.2f}-"
        if self._run_playerctl(["position", arg]):
            return
        media = self.get_media(fetch_artwork=False)
        pos = media.get("position") if media else None
        if pos is None:
            pos = fallback_pos
        if pos is not None:
            target = max(0.0, pos + delta)
            if media and media.get("duration") is not None:
                target = min(target, media["duration"])
            self.media_seek(target)

    def get_media_diagnostics(self) -> str:
        lines = ["=== Медиаплеер (Linux MPRIS / playerctl) ==="]
        if not shutil.which("playerctl"):
            lines.append("[ERR] Утилита playerctl не установлена.")
            return "\n".join(lines)
        rc, out, err = self._run_ex([
            "playerctl", "-a", "metadata", "--format",
            "{{playerName}}\t{{status}}\t{{title}}\t{{artist}}",
        ])
        if rc != 0 or not out:
            lines.append(f"Активных MPRIS-сессий не обнаружено ({err or 'пусто'}).")
        else:
            for ln in out.splitlines():
                lines.append(f"  - {ln}")
        return "\n".join(lines)

    # --- Питание и блокировка ---

    def lock_screen(self) -> None:
        if shutil.which("loginctl"):
            rc, _ = self._run(["loginctl", "lock-session"])
            if rc == 0:
                return
        if shutil.which("gdbus"):
            self._run([
                "gdbus", "call", "--session",
                "--dest", "org.gnome.ScreenSaver",
                "--object-path", "/org/gnome/ScreenSaver",
                "--method", "org.gnome.ScreenSaver.Lock",
            ])

    def power(self, action: str) -> None:
        if action == "lock":
            self.lock_screen()
            return
        pmap = {
            "shutdown": ["systemctl", "poweroff"],
            "reboot": ["systemctl", "reboot"],
            "suspend": ["systemctl", "suspend"],
        }
        if action in pmap:
            subprocess.Popen(
                pmap[action],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._clean_env(),
            )

    # --- Простой, блокировка, микрофон, веб-камера, сайты, приложения, батарея ---

    def get_idle_seconds(self) -> float:
        if shutil.which("gdbus"):
            rc, out = self._run([
                "gdbus", "call", "--session",
                "--dest", "org.gnome.Mutter.IdleMonitor",
                "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime",
            ])
            if rc == 0 and out:
                m = re.search(r"(\d+)", out)
                if m:
                    return float(m.group(1)) / 1000.0
        if shutil.which("xprintidle"):
            rc, out = self._run(["xprintidle"])
            if rc == 0 and out.isdigit():
                return float(out) / 1000.0
        return 0.0

    def is_screen_locked(self) -> bool:
        if shutil.which("gdbus"):
            rc, out = self._run([
                "gdbus", "call", "--session",
                "--dest", "org.gnome.ScreenSaver",
                "--object-path", "/org/gnome/ScreenSaver",
                "--method", "org.gnome.ScreenSaver.GetActive",
            ])
            if rc == 0 and out:
                return "true" in out.lower()
        sid = os.environ.get("XDG_SESSION_ID", "")
        if sid and shutil.which("loginctl"):
            rc, out = self._run(["loginctl", "show-session", sid, "-p", "LockedHint", "--value"])
            if rc == 0:
                return out.strip().lower() == "yes"
        return False

    def get_mic_apps(self) -> list[str]:
        if not shutil.which("pactl"):
            return []
        rc, out = self._run(["pactl", "list", "source-outputs"])
        if rc != 0 or not out:
            return []

        apps: list[str] = []
        seen: set[str] = set()
        ignored_bins = {"pavucontrol", "gnome-control-center", "gsd-media-keys", "pipewire-pulse"}

        for block in re.split(r"(?m)^Source Output #\d+", out):
            if not block.strip():
                continue
            if re.search(r"^\s*Corked:\s*yes\b", block, re.MULTILINE | re.IGNORECASE):
                continue
            m_media = re.search(r'media\.name\s*=\s*"([^"]*)"', block)
            if m_media and "peak detect" in m_media.group(1).lower():
                continue
            m_name = re.search(r'application\.name\s*=\s*"([^"]*)"', block)
            m_bin = re.search(r'application\.process\.binary\s*=\s*"([^"]*)"', block)
            name = m_name.group(1).strip() if m_name else ""
            binary = m_bin.group(1).strip() if m_bin else ""
            if binary.lower() in ignored_bins:
                continue
            label = name or binary
            if label and binary and binary.lower() not in label.lower():
                label = f"{label} ({binary})"
            if label and label.lower() not in seen:
                seen.add(label.lower())
                apps.append(label)
        return apps

    def get_camera_apps(self) -> list[str]:
        dev_dir = Path("/dev")
        if not any(dev_dir.glob("video*")):
            return []

        apps: list[str] = []
        seen: set[str] = set()
        own_pid = str(os.getpid())
        ignored = {"wireplumber", "v4l_id", "systemd-udevd"}

        try:
            for entry in os.scandir("/proc"):
                if not entry.name.isdigit() or entry.name == own_pid:
                    continue
                fd_dir = f"/proc/{entry.name}/fd"
                try:
                    fds = os.listdir(fd_dir)
                except OSError:
                    continue
                uses_cam = False
                for fd in fds:
                    try:
                        target = os.readlink(f"{fd_dir}/{fd}")
                    except OSError:
                        continue
                    if re.match(r"^/dev/video\d+$", target):
                        uses_cam = True
                        break
                if not uses_cam:
                    continue
                try:
                    comm = Path(f"/proc/{entry.name}/comm").read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    comm = ""
                if comm.lower() in ignored:
                    continue
                if comm and comm.lower() not in seen:
                    seen.add(comm.lower())
                    apps.append(comm)
        except OSError:
            pass
        return apps

    def get_browser_window_sites(self) -> list[str]:
        sites: list[str] = []
        seen: set[str] = set()
        if shutil.which("wmctrl"):
            rc, out = self._run(["wmctrl", "-lp"])
            if rc == 0 and out:
                for line in out.splitlines():
                    parts = line.split(None, 4)
                    if len(parts) < 5:
                        continue
                    pid_s, title = parts[2], parts[4]
                    is_br = any(m in title.lower() for m in ("chrome", "firefox", "edge", "yandex", "яндекс", "brave", "opera", "vivaldi"))
                    if not is_br and psutil is not None and pid_s.isdigit():
                        try:
                            is_br = is_browser_app(psutil.Process(int(pid_s)).name())
                        except Exception:
                            pass
                    if not is_br:
                        continue
                    site = extract_site_from_title(title)
                    if site and site.lower() not in seen:
                        seen.add(site.lower())
                        sites.append(site)
        return sites

    def get_available_apps(self) -> list[str]:
        found: dict[str, str] = {}

        def _add(name: str) -> None:
            clean = name.strip()
            if clean and len(clean) >= 2 and clean.lower() not in found:
                found[clean.lower()] = clean

        for a in self.get_mic_apps() + self.get_camera_apps():
            _add(a)

        desktop_dirs = [
            Path("/usr/share/applications"),
            Path("/var/lib/snapd/desktop/applications"),
            Path("/var/lib/flatpak/exports/share/applications"),
            Path.home() / ".local" / "share" / "applications",
        ]
        for d in desktop_dirs:
            if not d.is_dir():
                continue
            for f in d.glob("*.desktop"):
                try:
                    txt = f.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "NoDisplay=true" in txt or "Type=Application" not in txt:
                    continue
                m_name = re.search(r"^Name=(.+)$", txt, re.MULTILINE)
                if m_name:
                    _add(m_name.group(1).strip())

        return sorted(found.values(), key=str.lower)

    def get_battery(self) -> dict | None:
        ps_root = Path("/sys/class/power_supply")
        if not ps_root.is_dir():
            return None
        for dev in sorted(ps_root.iterdir()):
            try:
                ptype = (dev / "type").read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if ptype != "Battery":
                continue
            scope_f = dev / "scope"
            if scope_f.exists():
                try:
                    if scope_f.read_text(encoding="utf-8").strip().lower() == "device":
                        continue
                except OSError:
                    pass
            cap_f = dev / "capacity"
            if not cap_f.exists():
                continue
            try:
                level = max(0, min(100, int(cap_f.read_text(encoding="utf-8").strip())))
            except (OSError, ValueError):
                continue
            status = "unknown"
            try:
                status = (dev / "status").read_text(encoding="utf-8").strip().lower()
            except OSError:
                pass
            charging = status == "charging"
            return {"level": level, "charging": charging, "status": status}
        return None

    # --- Уведомления (постоянное D-Bus-соединение через jeepney) и автозапуск ---

    def set_notification_icon(self, _icon_path: Path | None) -> None:
        pass

    def play_sound(self) -> None:
        snd = "/usr/share/sounds/freedesktop/stereo/message-new-instant.oga"
        player = shutil.which("pw-play") or shutil.which("paplay")
        if player and os.path.exists(snd):
            subprocess.Popen(
                [player, snd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._clean_env(),
            )

    def _dbus_loop(self) -> None:
        try:
            with open_dbus_router(bus="SESSION") as router:
                rule = MatchRule(
                    type="signal",
                    interface="org.freedesktop.Notifications",
                    path="/org/freedesktop/Notifications",
                )
                router.send_and_get_reply(jeepney_message_bus.AddMatch(rule), timeout=3.0)
                q: queue.Queue = queue.Queue(maxsize=64)
                with router.filter(rule, queue=q):
                    self._dbus_router = router
                    self._dbus_ready.set()
                    while not self._dbus_stop.is_set():
                        try:
                            msg = q.get(timeout=0.5)
                        except queue.Empty:
                            continue
                        member = msg.header.fields.get(HeaderFields.member)
                        body = msg.body or ()
                        if member == "ActionInvoked" and len(body) >= 2:
                            nid = int(body[0])
                            aid = str(body[1])
                            with self._notify_lock:
                                entry = self._pending_notifications.pop(nid, None)
                            if entry:
                                try:
                                    self._dispatch_linux_action(entry, aid)
                                except Exception as exc:
                                    log.warning("Linux notification action error: %s", exc)
        except Exception as exc:
            log.warning("Linux D-Bus notification router error: %s", exc)
        finally:
            self._dbus_router = None
            self._dbus_ready.set()

    def _ensure_dbus_router(self):
        if open_dbus_router is None:
            return None
        if self._dbus_router is not None and self._dbus_thread and self._dbus_thread.is_alive():
            return self._dbus_router

        with self._notify_lock:
            if self._dbus_router is not None and self._dbus_thread and self._dbus_thread.is_alive():
                return self._dbus_router
            self._dbus_ready.clear()
            self._dbus_stop.clear()
            t = threading.Thread(target=self._dbus_loop, name="linux-dbus-notify", daemon=True)
            self._dbus_thread = t
            t.start()

        self._dbus_ready.wait(timeout=2.5)
        return self._dbus_router

    @staticmethod
    def _dispatch_linux_action(entry: dict, action_id: str) -> None:
        by_id = entry.get("by_id") or {}
        on_action = entry.get("on_action")
        on_open = entry.get("on_open")
        url = entry.get("url", "")

        if action_id in by_id:
            act = by_id[action_id]
            if on_action:
                on_action(act["action"], act["title"])
            if act.get("url") and on_open:
                on_open(act["url"])
        elif action_id in ("default", "open") and url and on_open:
            on_open(url)

    def send_native_notify(
        self,
        title: str,
        message: str,
        urgency: str,
        url: str = "",
        actions: list[dict] | None = None,
        on_open=None,
        on_action=None,
        sound: bool = True,
    ) -> bool:
        u = urgency if urgency in ("low", "normal", "critical") else "normal"
        norm_actions = [
            {
                "action": str(a.get("action", "")).strip(),
                "title": str(a.get("title") or a.get("action") or "").strip(),
                "url": str(a.get("url", "")).strip(),
            }
            for a in (actions or [])
            if str(a.get("action", "")).strip()
        ]

        router = self._ensure_dbus_router()
        if router is not None and DBusAddress is not None and new_method_call is not None:
            try:
                urg_byte = {"low": 0, "normal": 1, "critical": 2}.get(u, 1)
                flat_actions: list[str] = []
                by_id: dict[str, dict] = {}
                if norm_actions:
                    if url:
                        flat_actions.extend(["default", "Открыть"])
                    for act in norm_actions:
                        aid = act["action"]
                        flat_actions.extend([aid, act["title"]])
                        by_id[aid] = act
                elif url and on_open:
                    flat_actions.extend(["default", "Открыть", "open", "Открыть"])

                hints = {
                    "urgency": ("y", urg_byte),
                    "desktop-entry": ("s", "hapilot"),
                }
                addr = DBusAddress(
                    "/org/freedesktop/Notifications",
                    bus_name="org.freedesktop.Notifications",
                    interface="org.freedesktop.Notifications",
                )
                call_msg = new_method_call(
                    addr,
                    "Notify",
                    "susssasa{sv}i",
                    (
                        "Home Assistant",
                        0,
                        "hapilot",
                        title,
                        message,
                        flat_actions,
                        hints,
                        -1,
                    ),
                )
                reply = router.send_and_get_reply(call_msg, timeout=3.0)
                if reply.header.message_type == MessageType.error:
                    log.warning("Linux D-Bus Notify error: %s", reply.body)
                else:
                    nid = int(reply.body[0]) if reply.body else 0
                    if nid and flat_actions:
                        with self._notify_lock:
                            self._pending_notifications[nid] = {
                                "by_id": by_id,
                                "url": url,
                                "on_open": on_open,
                                "on_action": on_action,
                            }
                            if len(self._pending_notifications) > 50:
                                oldest = next(iter(self._pending_notifications))
                                self._pending_notifications.pop(oldest, None)
                    return True
            except Exception as exc:
                log.warning("Linux jeepney notification error: %s", exc)

        if not norm_actions and shutil.which("notify-send"):
            subprocess.Popen(
                ["notify-send", "-a", "HAPilot", "-u", u, "-i", "hapilot", title, message],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._clean_env(),
            )
            return True

        return False

    def set_autostart(self, enabled: bool) -> None:
        user_file = Path.home() / ".config" / "autostart" / "hapilot.desktop"
        sys_file = Path("/etc/xdg/autostart/hapilot.desktop")
        user_file.parent.mkdir(parents=True, exist_ok=True)

        if not enabled:
            if sys_file.exists():
                user_file.write_text("[Desktop Entry]\nType=Application\nHidden=true\n", encoding="utf-8")
            else:
                user_file.unlink(missing_ok=True)
            return

        if sys_file.exists():
            user_file.unlink(missing_ok=True)
            return

        exe = sys.executable if getattr(sys, "frozen", False) else f"{sys.executable} {Path(__file__).with_name('main.py')}"
        user_file.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=HAPilot Client\n"
            f"Exec={exe}\n"
            "Icon=hapilot\n"
            "X-GNOME-Autostart-enabled=true\n"
            "X-GNOME-Autostart-Delay=5\n",
            encoding="utf-8",
        )


class WindowsBackend(_BaseTelemetryMixin):
    os_name = f"Windows {platform.release()}"

    def __init__(self) -> None:
        self._init_telemetry()
        self._com_tls = threading.local()
        self._audio_gen: int = 0
        self._last_default_audio_id: str = ""
        self._policy_iface_cls = None
        self._output_map: dict[str, str] = {}
        self._art_cache_key: tuple[str, str, str, str] | None = None
        self._art_cache_data: tuple[bytes | None, str, str] = (None, "image/jpeg", "")
        self._active_toasts: list = []
        self._toast_lock = threading.Lock()
        self._smtc_lock = threading.Lock()
        self._smtc_loop: asyncio.AbstractEventLoop | None = None
        self._smtc_thread: threading.Thread | None = None
        self._smtc_mgr = None
        self._last_smtc_debug: str = ""
        self._icon_path: Path | None = None
        self._init_winapi()
        self._register_windows_aumid()

    def _init_winapi(self) -> None:
        self._ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        self._ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self._ole32.CoInitializeEx.restype = ctypes.c_long

        self._shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self._shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        self._shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long

        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.GetTickCount.argtypes = []
        self._kernel32.GetTickCount.restype = wintypes.DWORD
        self._kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(_SYSTEM_POWER_STATUS)]
        self._kernel32.GetSystemPowerStatus.restype = wintypes.BOOL

        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        self._user32.GetLastInputInfo.restype = wintypes.BOOL
        self._user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._user32.OpenInputDesktop.restype = wintypes.HANDLE
        self._user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        self._user32.CloseDesktop.restype = wintypes.BOOL
        self._user32.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._user32.GetUserObjectInformationW.restype = wintypes.BOOL
        self._user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        self._user32.EnumWindows.restype = wintypes.BOOL
        self._user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self._user32.IsWindowVisible.restype = wintypes.BOOL
        self._user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        self._user32.GetWindowTextLengthW.restype = ctypes.c_int
        self._user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._user32.GetWindowTextW.restype = ctypes.c_int
        self._user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self._user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
        self._user32.keybd_event.restype = None
        self._user32.LockWorkStation.argtypes = []
        self._user32.LockWorkStation.restype = wintypes.BOOL
        self._user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self._user32.SetForegroundWindow.restype = wintypes.BOOL
        self._user32.GetForegroundWindow.argtypes = []
        self._user32.GetForegroundWindow.restype = wintypes.HWND

        self._powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
        self._powrprof.SetSuspendState.argtypes = [wintypes.BOOL, wintypes.BOOL, wintypes.BOOL]
        self._powrprof.SetSuspendState.restype = wintypes.BOOL

    def shutdown(self) -> None:
        with self._smtc_lock:
            loop = self._smtc_loop
            thread = self._smtc_thread
            self._smtc_loop = None
            self._smtc_thread = None
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _ensure_com_mta(self) -> None:
        if getattr(self._com_tls, "inited", False):
            return
        try:
            # COINIT_MULTITHREADED = 0x0; RPC_E_CHANGED_MODE допустим для GUI STA-потока
            self._ole32.CoInitializeEx(None, 0x0)
        except Exception as exc:
            log.debug("CoInitializeEx error: %s", exc)
        self._com_tls.inited = True

    def _ensure_smtc_loop(self) -> asyncio.AbstractEventLoop | None:
        if self._smtc_loop is not None and self._smtc_thread and self._smtc_thread.is_alive():
            return self._smtc_loop
        with self._smtc_lock:
            if self._smtc_loop is not None and self._smtc_thread and self._smtc_thread.is_alive():
                return self._smtc_loop
            ready = threading.Event()
            holder: dict[str, asyncio.AbstractEventLoop] = {}

            def _worker() -> None:
                self._ensure_com_mta()
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    self._smtc_mgr = None
                    try:
                        loop.close()
                    except Exception:
                        pass

            t = threading.Thread(target=_worker, name="win-smtc-loop", daemon=True)
            self._smtc_thread = t
            t.start()
            ready.wait(timeout=2.0)
            self._smtc_loop = holder.get("loop")
            return self._smtc_loop

    def _run_winrt(self, coro, timeout: float = 3.0):
        loop = self._ensure_smtc_loop()
        if loop is None or loop.is_closed():
            coro.close()
            return None
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout=timeout)
        except Exception as exc:
            fut.cancel()
            log.debug("Windows WinRT call error/timeout: %s", exc)
            return None

    def set_notification_icon(self, icon_path: Path | None) -> None:
        self._icon_path = icon_path if (icon_path and icon_path.is_file()) else None
        self._register_windows_aumid(self._icon_path)

    def _register_windows_aumid(self, icon_path: Path | None = None) -> None:
        try:
            self._shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_ID)
        except Exception as exc:
            log.debug("SetCurrentProcessExplicitAppUserModelID error: %s", exc)
        try:
            import winreg

            key_path = rf"Software\Classes\AppUserModelId\{WINDOWS_APP_ID}"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "HAPilot")
                winreg.SetValueEx(k, "ShowInSettings", 0, winreg.REG_DWORD, 1)
                if icon_path and icon_path.is_file():
                    winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, str(icon_path.resolve()))
                    winreg.SetValueEx(k, "IconBackgroundColor", 0, winreg.REG_SZ, "0")
        except Exception as exc:
            log.debug("Windows AUMID registry error: %s", exc)

    def _get_enumerator(self):
        from pycaw.pycaw import AudioUtilities

        self._ensure_com_mta()
        enum = getattr(self._com_tls, "enumerator", None)
        if enum is None:
            enum = AudioUtilities.GetDeviceEnumerator()
            self._com_tls.enumerator = enum
        return enum

    def focus_window(self, hwnd: int) -> None:
        try:
            self._user32.SetForegroundWindow(wintypes.HWND(hwnd))
        except Exception:
            pass

    def is_window_foreground(self, hwnd: int) -> bool:
     try:
         fg = self._user32.GetForegroundWindow()
         return bool(fg) and int(fg) == int(hwnd)
     except Exception:
         return False

    def reset_after_sleep(self) -> None:
        log.info("Обнаружен выход из сна — сброс кэшей COM и SMTC")
        self._audio_gen += 1
        self._invalidate_audio_cache(reset_enumerator=True)
        with self._smtc_lock:
            loop = self._smtc_loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(setattr, self, "_smtc_mgr", None)
            except Exception:
                pass

    def _invalidate_audio_cache(self, reset_enumerator: bool = False) -> None:
        self._com_tls.endpoint = None
        self._com_tls.endpoint_ts = 0.0
        if reset_enumerator:
            self._com_tls.enumerator = None

    def cleanup_thread_com(self) -> None:
        self._invalidate_audio_cache(reset_enumerator=True)

    def _get_endpoint(self, force_refresh: bool = False, use_cache: bool = True):
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        self._ensure_com_mta()
        now = time.monotonic()
        if use_cache and not force_refresh:
            cached = getattr(self._com_tls, "endpoint", None)
            if (
                cached is not None
                and getattr(self._com_tls, "endpoint_gen", -1) == self._audio_gen
                and (now - getattr(self._com_tls, "endpoint_ts", 0.0)) < 10.0
            ):
                return cached

        enum = self._get_enumerator() if use_cache else AudioUtilities.GetDeviceEnumerator()
        dev = enum.GetDefaultAudioEndpoint(0, 1)  # eRender, eMultimedia
        iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        ep = iface.QueryInterface(IAudioEndpointVolume)
        del iface
        del dev
        if not use_cache:
            del enum
            return ep

        self._com_tls.endpoint = ep
        self._com_tls.endpoint_gen = self._audio_gen
        self._com_tls.endpoint_ts = now
        return ep

    def _get_policy_interface(self):
        if self._policy_iface_cls is not None:
            return self._policy_iface_cls

        from ctypes import POINTER, c_int, c_uint, c_void_p, c_wchar_p
        from comtypes import COMMETHOD, GUID, IUnknown

        class IPolicyConfig(IUnknown):
            _iid_ = GUID("{f8679f50-850a-41cf-9c72-430f290290c8}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "GetMixFormat", (["in"], c_wchar_p, "d"), (["out"], POINTER(c_void_p), "f")),
                COMMETHOD([], ctypes.HRESULT, "GetDeviceFormat", (["in"], c_wchar_p, "d"), (["in"], c_int, "b"), (["out"], POINTER(c_void_p), "f")),
                COMMETHOD([], ctypes.HRESULT, "ResetDeviceFormat", (["in"], c_wchar_p, "d")),
                COMMETHOD([], ctypes.HRESULT, "SetDeviceFormat", (["in"], c_wchar_p, "d"), (["in"], c_void_p, "e"), (["in"], c_void_p, "m")),
                COMMETHOD([], ctypes.HRESULT, "GetProcessingPeriod", (["in"], c_wchar_p, "d"), (["in"], c_int, "b"), (["out"], c_void_p, "p1"), (["out"], c_void_p, "p2")),
                COMMETHOD([], ctypes.HRESULT, "SetProcessingPeriod", (["in"], c_wchar_p, "d"), (["in"], c_void_p, "p")),
                COMMETHOD([], ctypes.HRESULT, "GetShareMode", (["in"], c_wchar_p, "d"), (["out"], c_void_p, "m")),
                COMMETHOD([], ctypes.HRESULT, "SetShareMode", (["in"], c_wchar_p, "d"), (["in"], c_void_p, "m")),
                COMMETHOD([], ctypes.HRESULT, "GetPropertyValue", (["in"], c_wchar_p, "d"), (["in"], c_void_p, "k"), (["out"], c_void_p, "v")),
                COMMETHOD([], ctypes.HRESULT, "SetPropertyValue", (["in"], c_wchar_p, "d"), (["in"], c_void_p, "k"), (["in"], c_void_p, "v")),
                COMMETHOD([], ctypes.HRESULT, "SetDefaultEndpoint", (["in"], c_wchar_p, "wszDeviceId"), (["in"], c_uint, "role")),
                COMMETHOD([], ctypes.HRESULT, "SetEndpointVisibility", (["in"], c_wchar_p, "wszDeviceId"), (["in"], c_int, "bVisible")),
            ]

        self._policy_iface_cls = IPolicyConfig
        return IPolicyConfig

    @staticmethod
    def _ts_to_sec(ts) -> float | None:
        if ts is None:
            return None
        if isinstance(ts, timedelta):
            return ts.total_seconds()
        dur = getattr(ts, "duration", None)
        if dur is not None:
            return float(dur) / 10_000_000.0
        return None

    @staticmethod
    def _select_session(mgr, status_enum):
        sessions = list(mgr.get_sessions() or [])
        if not sessions:
            return None

        def _status(sess):
            try:
                return sess.get_playback_info().playback_status
            except Exception:
                return None

        for wanted in (status_enum.PLAYING, status_enum.CHANGING, status_enum.PAUSED):
            for s in sessions:
                if _status(s) == wanted:
                    return s
        try:
            cur = mgr.get_current_session()
            if cur is not None:
                return cur
        except Exception:
            pass
        return sessions[0]

    @staticmethod
    def _extract_timeline(target, info, st: str) -> tuple[float | None, float | None, float]:
        tl = target.get_timeline_properties()
        start_sec = WindowsBackend._ts_to_sec(tl.start_time) or 0.0
        end_sec = WindowsBackend._ts_to_sec(tl.end_time)
        raw_pos = WindowsBackend._ts_to_sec(tl.position)

        duration = None
        if end_sec is not None and end_sec > start_sec:
            dur = end_sec - start_sec
            if 0.0 < dur <= MAX_VALID_DURATION_SEC:
                duration = dur

        position = None
        if raw_pos is not None and (duration is not None or raw_pos > 0.0):
            pos = max(0.0, raw_pos - start_sec)
            lut = getattr(tl, "last_updated_time", None)
            if st == "playing" and isinstance(lut, datetime) and lut.year > 2000:
                if lut.tzinfo is None:
                    lut = lut.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - lut).total_seconds()
                if elapsed > 0:
                    rate = getattr(info, "playback_rate", None)
                    speed = float(rate) if (rate and rate > 0) else 1.0
                    pos += elapsed * speed
            if duration is not None:
                pos = min(pos, duration)
            position = max(0.0, pos)

        return duration, position, start_sec

    # --- Аудио и переключение выходов ---

    def get_audio(self) -> tuple[float, bool]:
        for attempt in range(2):
            try:
                ep = self._get_endpoint(force_refresh=(attempt == 1))
                return round(float(ep.GetMasterVolumeLevelScalar()), 2), bool(ep.GetMute())
            except Exception as exc:
                self._invalidate_audio_cache(reset_enumerator=(attempt == 1))
                if attempt == 1:
                    log.debug("Windows audio get error: %s", exc)
        return 0.0, False

    def set_volume(self, pct: int) -> None:
        val = max(0.0, min(1.0, pct / 100.0))
        for attempt in range(2):
            try:
                ep = self._get_endpoint(force_refresh=True, use_cache=False)
                try:
                    ep.SetMasterVolumeLevelScalar(val, None)
                finally:
                    del ep
                return
            except Exception as exc:
                self._invalidate_audio_cache(reset_enumerator=(attempt == 1))
                if attempt == 1:
                    log.debug("Windows audio set error: %s", exc)

    def step_volume(self, delta_pct: int) -> None:
        vol, _ = self.get_audio()
        self.set_volume(int(round(vol * 100)) + delta_pct)

    def set_mute(self, muted: bool) -> None:
        flag = 1 if muted else 0
        for attempt in range(2):
            try:
                ep = self._get_endpoint(force_refresh=True, use_cache=False)
                try:
                    ep.SetMute(flag, None)
                finally:
                    del ep
                return
            except Exception as exc:
                self._invalidate_audio_cache(reset_enumerator=(attempt == 1))
                if attempt == 1:
                    log.debug("Windows mute error: %s", exc)

    def get_audio_outputs(self) -> tuple[str | None, list[str]]:
        try:
            from pycaw.pycaw import AudioUtilities

            enumerator = self._get_enumerator()
            default_id = ""
            try:
                default_id = enumerator.GetDefaultAudioEndpoint(0, 1).GetId()
            except Exception:
                pass

            if default_id and default_id != self._last_default_audio_id:
                self._last_default_audio_id = default_id
                self._audio_gen += 1

            collection = enumerator.EnumAudioEndpoints(0, 1)
            count = collection.GetCount()
            mapping: dict[str, str] = {}
            names: list[str] = []
            current: str | None = None

            for i in range(count):
                raw_dev = collection.Item(i)
                dev = AudioUtilities.CreateDevice(raw_dev)
                if not dev or not dev.id:
                    continue
                fname = (dev.FriendlyName or dev.id).strip()
                label = fname
                idx = 2
                while label in mapping:
                    label = f"{fname} ({idx})"
                    idx += 1
                mapping[label] = dev.id
                names.append(label)
                if dev.id == default_id:
                    current = label
                    del dev, raw_dev

            del collection
            self._output_map = mapping
            return current, names
        except Exception as exc:
            self._invalidate_audio_cache(reset_enumerator=True)
            log.debug("Windows audio outputs error: %s", exc)
            return None, []

    def set_audio_output(self, label: str) -> None:
        if label not in self._output_map:
            self.get_audio_outputs()
        device_id = self._output_map.get(label)
        if not device_id:
            return
        try:
            from comtypes import CLSCTX_ALL, GUID, CoCreateInstance

            self._ensure_com_mta()
            clsid = GUID("{870af99c-171d-4f9e-af0d-e63df40c2bc9}")
            iface = self._get_policy_interface()
            policy = CoCreateInstance(clsid, interface=iface, clsctx=CLSCTX_ALL)
            for role in (0, 1, 2):
                policy.SetDefaultEndpoint(device_id, role)
            del policy
            self._audio_gen += 1
            self._invalidate_audio_cache(reset_enumerator=False)
        except Exception as exc:
            log.debug("Windows set audio output error: %s", exc)

    # --- Медиа и обложки ---

    @staticmethod
    async def _read_thumbnail(thumb) -> tuple[bytes | None, str, str]:
        if thumb is None:
            return None, "image/jpeg", ""
        try:
            from winrt.windows.storage.streams import DataReader

            stream = await thumb.open_read_async()
            size = int(stream.size)
            if size <= 0 or size > MAX_ARTWORK_BYTES:
                return None, "image/jpeg", ""
            reader = DataReader(stream)
            loaded = await reader.load_async(size)
            if loaded <= 0:
                return None, "image/jpeg", ""
            buf = bytearray(loaded)
            reader.read_bytes(buf)
            raw = bytes(buf)
            ct = _detect_image_mime(raw, getattr(stream, "content_type", "") or "image/jpeg")
            digest = hashlib.md5(raw).hexdigest()[:12]
            return raw, ct, digest
        except Exception as exc:
            log.debug("Windows SMTC thumbnail error: %s", exc)
            return None, "image/jpeg", ""

    async def _get_smtc_manager(self):
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager,
        )

        if self._smtc_mgr is None:
            self._smtc_mgr = await Manager.request_async()
        return self._smtc_mgr

    async def _query_smtc(self, fetch_artwork: bool = True) -> dict:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
        )

        empty = {
            "state": "idle",
            "title": "",
            "artist": "",
            "album": "",
            "app_name": "",
            "duration": None,
            "position": None,
            "artwork_bytes": None,
            "artwork_type": "image/jpeg",
            "artwork_hash": "",
        }
        try:
            mgr = await self._get_smtc_manager()
            target = WindowsBackend._select_session(mgr, Status)
        except Exception:
            self._smtc_mgr = None
            mgr = await self._get_smtc_manager()
            target = WindowsBackend._select_session(mgr, Status)

        if log.isEnabledFor(logging.DEBUG):
            try:
                sig = ", ".join(
                    f"{s.source_app_user_model_id}:{s.get_playback_info().playback_status}"
                    for s in mgr.get_sessions()
                )
            except Exception:
                sig = "err"
            if sig != self._last_smtc_debug:
                self._last_smtc_debug = sig
                log.debug("Windows SMTC sessions: %s", sig or "(empty)")

        if target is None:
            self._art_cache_key = None
            self._art_cache_data = (None, "image/jpeg", "")
            return empty

        info = target.get_playback_info()
        props = None
        try:
            props = await target.try_get_media_properties_async()
        except Exception as exc:
            log.debug("Windows SMTC properties error: %s", exc)
        st_map = {
            Status.PLAYING: "playing",
            Status.CHANGING: "playing",
            Status.PAUSED: "paused",
        }
        st = st_map.get(info.playback_status, "idle")

        duration = None
        position = None
        try:
            duration, position, _ = WindowsBackend._extract_timeline(target, info, st)
        except Exception as exc:
            log.debug("Windows SMTC timeline error: %s", exc)

        app_name = target.source_app_user_model_id or ""
        title = (getattr(props, "title", None) or "") if props is not None else ""
        artist = (getattr(props, "artist", None) or "") if props is not None else ""
        album = (getattr(props, "album_title", None) or "") if props is not None else ""
        track_key = (app_name, title, artist, album)

        art_bytes, art_type, art_hash = None, "image/jpeg", ""
        thumb = getattr(props, "thumbnail", None) if props is not None else None
        if fetch_artwork and st in ("playing", "paused") and any(track_key) and thumb is not None:
            if track_key == self._art_cache_key and self._art_cache_data[0] is not None:
                art_bytes, art_type, art_hash = self._art_cache_data
            else:
                art_bytes, art_type, art_hash = await self._read_thumbnail(thumb)
                self._art_cache_key = track_key
                self._art_cache_data = (art_bytes, art_type, art_hash)

        return {
            "state": st,
            "title": title,
            "artist": artist,
            "album": album,
            "app_name": app_name,
            "duration": round(duration, 1) if duration is not None else None,
            "position": round(position, 1) if position is not None else None,
            "artwork_bytes": art_bytes,
            "artwork_type": art_type,
            "artwork_hash": art_hash,
        }
    
    async def _seek_smtc(self, position_sec: float) -> None:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
        )

        mgr = await self._get_smtc_manager()
        target = WindowsBackend._select_session(mgr, Status)
        if target is None:
            return

        tl = target.get_timeline_properties()
        start_sec = WindowsBackend._ts_to_sec(tl.start_time) or 0.0
        end_sec = WindowsBackend._ts_to_sec(tl.end_time)
        req_sec = max(0.0, float(position_sec))
        if end_sec is not None and end_sec > start_sec:
            req_sec = min(req_sec, end_sec - start_sec)

        ticks = int(round((start_sec + req_sec) * 10_000_000))
        await target.try_change_playback_position_async(ticks)

    async def _seek_relative_smtc(self, delta_sec: float, fallback_pos: float | None = None) -> None:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
        )

        mgr = await self._get_smtc_manager()
        target = WindowsBackend._select_session(mgr, Status)
        if target is None:
            return

        info = target.get_playback_info()
        st = "playing" if info.playback_status in (Status.PLAYING, Status.CHANGING) else "paused"
        duration, pos, start_sec = WindowsBackend._extract_timeline(target, info, st)
        if pos is None:
            pos = fallback_pos
        if pos is None:
            return

        req_sec = max(0.0, pos + float(delta_sec))
        if duration is not None:
            req_sec = min(req_sec, duration)

        ticks = int(round((start_sec + req_sec) * 10_000_000))
        await target.try_change_playback_position_async(ticks)

    async def _cmd_smtc(self, action: str) -> tuple[bool, bool]:
        """Пытается выполнить команду через WinRT SMTC. Возвращает (handled, allow_vk_fallback)."""
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
        )

        mgr = await self._get_smtc_manager()
        target = WindowsBackend._select_session(mgr, Status)
        if target is None:
            return False, True

        try:
            pb_status = target.get_playback_info().playback_status
        except Exception:
            pb_status = None

        if action == "play" and pb_status == Status.PLAYING:
            return True, False
        if action == "pause" and pb_status == Status.PAUSED:
            return True, False

        coro_map = {
            "play": target.try_play_async,
            "pause": target.try_pause_async,
            "play_pause": target.try_toggle_play_pause_async,
            "stop": target.try_stop_async,
            "next": target.try_skip_next_async,
            "previous": target.try_skip_previous_async,
        }
        fn = coro_map.get(action)
        if fn is None:
            return False, True
        try:
            ok = bool(await fn())
            return ok, (not ok)
        except Exception as exc:
            log.debug("Windows SMTC command error (%s): %s", action, exc)
            return False, True

    async def _diagnose_smtc(self) -> list[str]:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager,
        )

        mgr = await Manager.request_async()
        self._smtc_mgr = mgr
        sessions = list(mgr.get_sessions() or [])
        if not sessions:
            return [
                "SMTC-сессии не обнаружены (0).",
                "Если музыка/видео играют в браузере (Chrome/Яндекс/Edge), включите флаг #hardware-media-key-handling -> Enabled и полностью перезапустите браузер (убедитесь, что в трее не остался фоновый процесс).",
                "Если играет отдельный плеер (например, AIMP/PotPlayer/VLC), убедитесь, что в нём включена интеграция с системным медиаплеером (SMTC / Windows Media Keys) и он не запущен от имени администратора.",
            ]
        out: list[str] = [f"Обнаружено SMTC-сессий: {len(sessions)}"]
        for idx, s in enumerate(sessions, 1):
            app_id = getattr(s, "source_app_user_model_id", "") or "(unknown)"
            try:
                st = s.get_playback_info().playback_status
                st_name = getattr(st, "name", str(st))
            except Exception as exc:
                st_name = f"err:{exc}"
            title = ""
            try:
                props = await s.try_get_media_properties_async()
                if props is not None:
                    title = f"{props.title or ''} — {props.artist or ''}".strip(" —")
            except Exception:
                pass
            out.append(f"  {idx}. {app_id} | статус={st_name} | трек={title or '(нет метаданных)'}")
        return out

    def _diagnose_wasapi_sessions(self) -> list[str]:
        lines: list[str] = []
        try:
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

            self._ensure_com_mta()
            sessions = AudioUtilities.GetAllSessions() or []
            titles_by_pid: dict[int, str] = {}
            try:
                def _enum_cb(hwnd, _lp):
                    if not self._user32.IsWindowVisible(hwnd):
                        return True
                    ln = self._user32.GetWindowTextLengthW(hwnd)
                    if ln <= 0:
                        return True
                    buf = ctypes.create_unicode_buffer(ln + 1)
                    self._user32.GetWindowTextW(hwnd, buf, ln + 1)
                    pid = wintypes.DWORD(0)
                    self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value and buf.value and pid.value not in titles_by_pid:
                        titles_by_pid[pid.value] = buf.value[:90]
                    return True

                self._user32.EnumWindows(_WNDENUMPROC(_enum_cb), 0)
            except Exception:
                pass

            rows: list[str] = []
            for s in sessions:
                proc = getattr(s, "Process", None)
                if proc is None:
                    continue
                try:
                    pname = proc.name()
                    pid = int(proc.pid)
                except Exception:
                    continue
                state = getattr(s, "State", None)
                peak = 0.0
                try:
                    meter = s._ctl.QueryInterface(IAudioMeterInformation)
                    peak = float(meter.GetPeakValue())
                except Exception:
                    pass
                if state == 1 or peak > 0.001:
                    title_hint = titles_by_pid.get(pid, "")
                    extra = f" | окно={title_hint!r}" if title_hint else ""
                    rows.append(f"  - {pname} (pid={pid}, state={state}, peak={peak:.3f}){extra}")
            if rows:
                lines.append(f"Активные WASAPI аудио-сессии ({len(rows)}):")
                lines.extend(rows[:12])
            else:
                lines.append("Активных WASAPI аудио-сессий со звуком сейчас нет.")
        except Exception as exc:
            lines.append(f"[ERR] Диагностика WASAPI: {exc}")
        return lines

    def get_media_diagnostics(self) -> str:
        lines = ["=== Медиаплеер (Windows SMTC и аудио) ==="]
        try:
            vol, muted = self.get_audio()
            cur_out, all_outs = self.get_audio_outputs()
            lines.append(f"Громкость: {int(round(vol * 100))}% (mute={muted})")
            lines.append(f"Текущий аудиовыход: {cur_out or '(не определён)'} (всего: {len(all_outs)})")
        except Exception as exc:
            lines.append(f"[ERR] Аудиовыходы/громкость: {exc}")

        try:
            smtc_lines = self._run_winrt(self._diagnose_smtc(), timeout=4.0)
            if smtc_lines is None:
                lines.append("[ERR] WinRT SMTC не ответил за 4 сек.")
            else:
                lines.extend(smtc_lines)
        except Exception as exc:
            lines.append(f"[ERR] Ошибка диагностики SMTC: {exc}")

        lines.extend(self._diagnose_wasapi_sessions())
        return "\n".join(lines)

    def get_media(self, fetch_artwork: bool = True) -> dict | None:
        return self._run_winrt(self._query_smtc(fetch_artwork=fetch_artwork), timeout=3.0)

    def media_cmd(self, action: str) -> None:
        res = self._run_winrt(self._cmd_smtc(action), timeout=2.5)
        if isinstance(res, tuple):
            handled, allow_vk = res
            if handled or not allow_vk:
                return
        vk_map = {
            "play": 0xB3,
            "pause": 0xB3,
            "play_pause": 0xB3,
            "stop": 0xB2,
            "next": 0xB0,
            "previous": 0xB1,
        }
        vk = vk_map.get(action)
        if vk:
            self._user32.keybd_event(vk, 0, 0, 0)
            self._user32.keybd_event(vk, 0, 2, 0)

    def media_seek(self, position_sec: float) -> None:
        self._run_winrt(self._seek_smtc(position_sec), timeout=3.0)

    def media_seek_relative(self, delta_sec: float, fallback_pos: float | None = None) -> None:
        self._run_winrt(self._seek_relative_smtc(delta_sec, fallback_pos=fallback_pos), timeout=3.0)

    # --- Питание и блокировка ---

    def lock_screen(self) -> None:
        try:
            self._user32.LockWorkStation()
        except Exception as exc:
            log.debug("Windows lock error: %s", exc)

    def power(self, action: str) -> None:
        if action == "lock":
            self.lock_screen()
            return
        if action == "shutdown":
            subprocess.Popen(["shutdown", "/s", "/t", "0"], creationflags=0x08000000)
        elif action == "reboot":
            subprocess.Popen(["shutdown", "/r", "/t", "0"], creationflags=0x08000000)
        elif action == "suspend":
            self._powrprof.SetSuspendState(False, True, False)

    # --- Простой, блокировка, микрофон, веб-камера, сайты, приложения, батарея ---

    def get_idle_seconds(self) -> float:
        try:
            lii = _LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
            if self._user32.GetLastInputInfo(ctypes.byref(lii)):
                elapsed_ms = (self._kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
                return float(elapsed_ms) / 1000.0
        except Exception as exc:
            log.debug("Windows idle error: %s", exc)
        return 0.0

    def is_screen_locked(self) -> bool:
        try:
            hdesk = self._user32.OpenInputDesktop(0, False, 0x0001)
            if not hdesk:
                return True
            try:
                buf = ctypes.create_unicode_buffer(256)
                needed = wintypes.DWORD(0)
                ok = self._user32.GetUserObjectInformationW(
                    hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)
                )
                if ok and buf.value:
                    return buf.value.lower() != "default"
                return False
            finally:
                self._user32.CloseDesktop(hdesk)
        except Exception as exc:
            log.debug("Windows lock check error: %s", exc)
            return False

    @staticmethod
    def _scan_consent_store(device_type: str, active_only: bool = True) -> list[str]:
        import winreg

        base = rf"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\{device_type}"
        apps: list[str] = []
        seen: set[str] = set()

        def _check_branch(key_path: str, non_packaged: bool) -> None:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as root:
                    count = winreg.QueryInfoKey(root)[0]
                    for i in range(count):
                        subname = winreg.EnumKey(root, i)
                        if not non_packaged and subname.lower() == "nonpackaged":
                            continue
                        try:
                            with winreg.OpenKey(root, subname) as sk:
                                if active_only:
                                    start_val, _ = winreg.QueryValueEx(sk, "LastUsedTimeStart")
                                    stop_val, _ = winreg.QueryValueEx(sk, "LastUsedTimeStop")
                                    if not (int(start_val) > 0 and int(stop_val) == 0):
                                        continue
                                label = subname.split("#")[-1] if non_packaged else subname.split("_")[0]
                                if label and label.lower() not in seen:
                                    seen.add(label.lower())
                                    apps.append(label)
                        except OSError:
                            continue
            except OSError:
                pass

        _check_branch(base, non_packaged=False)
        _check_branch(base + r"\NonPackaged", non_packaged=True)
        return apps

    def get_mic_apps(self) -> list[str]:
        try:
            return self._scan_consent_store("microphone", active_only=True)
        except Exception:
            return []

    def get_camera_apps(self) -> list[str]:
        try:
            return self._scan_consent_store("webcam", active_only=True)
        except Exception:
            return []

    def get_browser_window_sites(self) -> list[str]:
        sites: list[str] = []
        seen: set[str] = set()
        try:
            user32 = self._user32

            def _cb(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if not title:
                    return True

                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                is_br = False
                if psutil is not None and pid.value:
                    try:
                        is_br = is_browser_app(psutil.Process(pid.value).name())
                    except Exception:
                        pass
                if not is_br:
                    is_br = any(m in title.lower() for m in ("chrome", "firefox", "edge", "yandex", "яндекс", "brave", "opera", "vivaldi"))
                if is_br:
                    site = extract_site_from_title(title)
                    if site and site.lower() not in seen:
                        seen.add(site.lower())
                        sites.append(site)
                return True

            user32.EnumWindows(_WNDENUMPROC(_cb), 0)
        except Exception as exc:
            log.debug("Windows browser titles error: %s", exc)
        return sites

    def get_available_apps(self) -> list[str]:
        found: dict[str, str] = {}

        def _add(name: str) -> None:
            clean = name.strip()
            if clean and len(clean) >= 2 and clean.lower() not in found:
                found[clean.lower()] = clean

        for dev in ("microphone", "webcam"):
            try:
                for a in self._scan_consent_store(dev, active_only=False):
                    _add(a)
            except Exception:
                pass

        if psutil is not None:
            skip = {"svchost.exe", "system", "registry", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe", "conhost.exe", "dwm.exe", "explorer.exe"}
            for p in psutil.process_iter(["name"]):
                try:
                    n = p.info.get("name") or ""
                    if n and n.lower() not in skip:
                        _add(n)
                except Exception:
                    continue

        return sorted(found.values(), key=str.lower)

    def get_battery(self) -> dict | None:
        try:
            sps = _SYSTEM_POWER_STATUS()
            if not self._kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
                return None
            if (sps.BatteryFlag & 128) or sps.BatteryLifePercent > 100:
                return None
            plugged = sps.ACLineStatus == 1
            charging = bool(sps.BatteryFlag & 8) or (plugged and sps.BatteryLifePercent < 100)
            if charging:
                status = "charging"
            elif plugged:
                status = "full"
            else:
                status = "discharging"
            return {"level": int(sps.BatteryLifePercent), "charging": charging, "status": status}
        except Exception as exc:
            log.debug("Windows battery error: %s", exc)
            return None

    # --- Уведомления и автозапуск ---

    def play_sound(self) -> None:
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass

    async def _show_toast_winrt(
        self,
        title: str,
        message: str,
        urgency: str,
        url: str,
        actions: list[dict] | None,
        on_open,
        on_action,
        sound: bool,
    ) -> bool:
        try:
            from winrt.windows.data.xml.dom import XmlDocument
            from winrt.windows.ui.notifications import (
                ToastActivatedEventArgs,
                ToastNotification,
                ToastNotificationManager,
            )
        except Exception as exc:
            log.debug("WinRT notifications unavailable: %s", exc)
            return False

        try:
            norm_actions = [
                {
                    "action": str(a.get("action", "")).strip(),
                    "title": str(a.get("title") or a.get("action") or "").strip(),
                    "url": str(a.get("url", "")).strip(),
                }
                for a in (actions or [])
                if str(a.get("action", "")).strip()
            ]
            by_id = {a["action"]: a for a in norm_actions}

            def _attr(s: str) -> str:
                return xml_escape(s, {'"': "&quot;", "'": "&apos;"})

            scenario = ' scenario="reminder"' if urgency == "critical" else ""
            launch = f' launch="{_attr("open_url")}"' if url else ""
            audio_xml = "" if sound else '<audio silent="true"/>'

            logo_xml = ""
            if self._icon_path and self._icon_path.is_file():
                logo_uri = self._icon_path.resolve().as_uri()
                logo_xml = f'<image placement="appLogoOverride" src="{_attr(logo_uri)}"/>'

            actions_xml = ""
            if norm_actions:
                btns = "".join(
                    f'<action content="{_attr(a["title"])}" '
                    f'arguments="{_attr("act:" + a["action"])}" '
                    f'activationType="foreground"/>'
                    for a in norm_actions[:5]
                )
                actions_xml = f"<actions>{btns}</actions>"

            xml_str = (
                f"<toast{scenario}{launch}>"
                f'<visual><binding template="ToastGeneric">'
                f"{logo_xml}"
                f"<text>{xml_escape(title)}</text>"
                f"<text>{xml_escape(message)}</text>"
                f"</binding></visual>"
                f"{actions_xml}"
                f"{audio_xml}"
                f"</toast>"
            )

            doc = XmlDocument()
            doc.load_xml(xml_str)
            toast = ToastNotification(doc)

            def _cleanup(*_args) -> None:
                with self._toast_lock:
                    try:
                        self._active_toasts.remove(toast)
                    except ValueError:
                        pass

            def _on_activated(_sender, args) -> None:
                try:
                    raw_arg = getattr(args, "arguments", None)
                    if raw_arg is None:
                        raw_arg = ToastActivatedEventArgs._from(args).arguments
                    raw_arg = str(raw_arg or "")
                    if raw_arg.startswith("act:"):
                        aid = raw_arg[4:]
                        act = by_id.get(aid)
                        if act:
                            if on_action:
                                on_action(act["action"], act["title"])
                            if act["url"] and on_open:
                                on_open(act["url"])
                    elif url and on_open:
                        on_open(url)
                except Exception as exc:
                    log.debug("Windows toast callback error: %s", exc)
                finally:
                    _cleanup()

            toast.add_activated(_on_activated)
            toast.add_dismissed(_cleanup)
            toast.add_failed(_cleanup)

            with self._toast_lock:
                self._active_toasts.append(toast)
                if len(self._active_toasts) > 20:
                    self._active_toasts = self._active_toasts[-20:]

            notifier = ToastNotificationManager.create_toast_notifier(WINDOWS_APP_ID)
            notifier.show(toast)
            return True
        except Exception as exc:
            log.warning("Windows native toast error: %s", exc)
            return False

    def send_native_notify(
        self,
        title: str,
        message: str,
        urgency: str,
        url: str = "",
        actions: list[dict] | None = None,
        on_open=None,
        on_action=None,
        sound: bool = True,
    ) -> bool:
        return bool(
            self._run_winrt(
                self._show_toast_winrt(
                    title, message, urgency, url, actions, on_open, on_action, sound
                ),
                timeout=3.0,
            )
        )

    def set_autostart(self, enabled: bool) -> None:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                exe = (
                    f'"{sys.executable}"'
                    if getattr(sys, "frozen", False)
                    else f'"{sys.executable}" "{Path(__file__).with_name("main.py")}"'
                )
                winreg.SetValueEx(key, "HAPilot", 0, winreg.REG_SZ, exe)
            else:
                try:
                    winreg.DeleteValue(key, "HAPilot")
                except FileNotFoundError:
                    pass


def get_backend():
    return WindowsBackend() if IS_WINDOWS else LinuxBackend()
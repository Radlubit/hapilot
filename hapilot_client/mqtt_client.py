"""MQTT/MQTTS-клиент: медиа, обложки, выходы, активность, созвоны (приложения+сайты), телеметрия, права."""

import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse

import paho.mqtt.client as mqtt

from backends import is_browser_app

log = logging.getLogger("hapilot")

CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify(name: str) -> str:
    raw = "".join(CYR.get(c, c) for c in name.lower())
    return re.sub(r"[^a-z0-9]+", "_", raw).strip("_") or "desktop_pc"


def _norm(text: str) -> str:
    t = (text or "").lower().strip()
    t = re.sub(r"\.exe$", "", t)
    return re.sub(r"[^a-zа-яё0-9]+", "", t)


def _match_app(app_label: str, pattern: str) -> bool:
    low_a = (app_label or "").lower()
    low_p = (pattern or "").lower().strip()
    if not low_p:
        return False
    if low_p in low_a:
        return True
    na, np = _norm(app_label), _norm(pattern)
    if np and np in na:
        return True
    first = re.split(r"[\s\-_/()]+", low_p)[0]
    if len(first) >= 4 and first in low_a:
        return True
    return False


def _match_site(site: str, pattern: str) -> bool:
    s = (site or "").lower().strip()
    p = (pattern or "").lower().strip()
    p = re.sub(r"^https?://", "", p).split("/")[0]
    if not p:
        return False
    return p in s or s in p


def evaluate_av_sources(
    os_apps: list[str],
    browser_sites: list[str],
    ccfg: dict,
) -> tuple[bool, list[str], list[str]]:
    if not os_apps:
        return False, [], []

    app_en = bool(ccfg.get("app_filter_enabled", True))
    app_mode = str(ccfg.get("app_filter_mode", "exclude")).lower()
    app_list = [str(x).strip() for x in (ccfg.get("app_filter_list") or []) if str(x).strip()]

    site_en = bool(ccfg.get("site_filter_enabled", True))
    site_mode = str(ccfg.get("site_filter_mode", "exclude")).lower()
    site_list = [str(x).strip() for x in (ccfg.get("site_filter_list") or []) if str(x).strip()]

    non_browsers = [a for a in os_apps if not is_browser_app(a)]
    browsers = [a for a in os_apps if is_browser_app(a)]

    if app_en:
        if app_mode == "include":
            passed_non_browsers = [a for a in non_browsers if any(_match_app(a, p) for p in app_list)]
        else:
            passed_non_browsers = [a for a in non_browsers if not any(_match_app(a, p) for p in app_list)]
    else:
        passed_non_browsers = list(non_browsers)

    passed_browsers: list[str] = []
    passed_sites: list[str] = []

    if browsers:
        if app_en and app_mode == "exclude":
            browsers_after_app = [b for b in browsers if not any(_match_app(b, p) for p in app_list)]
        elif app_en and app_mode == "include":
            explicit_br = [b for b in browsers if any(_match_app(b, p) for p in app_list)]
            browsers_after_app = explicit_br if explicit_br else (browsers if site_en else [])
        else:
            browsers_after_app = list(browsers)

        if browsers_after_app:
            if not site_en:
                passed_browsers = browsers_after_app
                passed_sites = list(browser_sites)
            elif browser_sites:
                if site_mode == "include":
                    passed_sites = [s for s in browser_sites if any(_match_site(s, p) for p in site_list)]
                else:
                    passed_sites = [s for s in browser_sites if not any(_match_site(s, p) for p in site_list)]
                if passed_sites:
                    passed_browsers = browsers_after_app
            else:
                if site_mode == "exclude":
                    passed_browsers = browsers_after_app

    final_apps = passed_non_browsers + passed_browsers
    return bool(final_apps), final_apps, passed_sites


class DesktopMQTTClient:
    def __init__(self, cfg: dict, backend, site_bridge, version: str, on_status, on_notify, on_open_url):
        self.cfg = cfg
        self.backend = backend
        self.site_bridge = site_bridge
        self.version = version
        self.on_status = on_status
        self.on_notify = on_notify
        self.on_open_url = on_open_url

        self.prefix = cfg.get("mqtt", {}).get("prefix", "hapilot").strip("/") or "hapilot"
        self.slug = slugify(cfg.get("device_name") or socket.gethostname())
        self.avail_topic = f"{self.prefix}/{self.slug}/availability"
        self.announce_topic = f"{self.prefix}/{self.slug}/announce"
        self.media_topic = f"{self.prefix}/{self.slug}/media/state"
        self.artwork_topic = f"{self.prefix}/{self.slug}/media/artwork"
        self.system_topic = f"{self.prefix}/{self.slug}/system/state"
        self.cmd_topic = f"{self.prefix}/{self.slug}/cmd"
        self.cmd_all_topic = f"{self.prefix}/all/cmd"
        self.notify_topic = f"{self.prefix}/{self.slug}/notify"
        self.notify_all_topic = f"{self.prefix}/all/notify"
        self.event_topic = f"{self.prefix}/{self.slug}/event"

        self.client = None
        self._poll_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._refresh = threading.Event()
        self._lock = threading.Lock()

        self._last_media: dict | None = None
        self._last_meta: dict | None = None
        self._last_pos: float | None = None
        self._last_pub_ts: float = 0.0
        self._last_wall_ts: float = time.time()
        self._last_art_hash: str | None = None
        self._force_publish: bool = True

        self._last_outputs: tuple[str | None, list[str]] = (None, [])
        self._last_outputs_ts: float = 0.0
        self._last_telemetry: dict = {}
        self._last_telemetry_ts: float = 0.0
        self._last_sys_sig: dict | None = None
        self._was_media_playing: bool = False
        self._media_ended_ts: float = 0.0

        self._cached_track_key: tuple[str, str, str, str] | None = None
        self._cached_duration: float | None = None
        self._cached_pos: float | None = None
        self._cached_pos_ts: float = 0.0

    def _perms(self) -> dict:
        return self.cfg.get("permissions", {})

    @staticmethod
    def _build_ssl_context(insecure: bool) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx

        if ctx.cert_store_stats().get("x509_ca", 0) == 0:
            for ca_bundle in (
                "/etc/ssl/certs/ca-certificates.crt",
                "/etc/pki/tls/certs/ca-bundle.crt",
            ):
                if os.path.exists(ca_bundle):
                    ctx.load_verify_locations(cafile=ca_bundle)
                    break
        return ctx

    def start(self) -> None:
        mcfg = self.cfg.get("mqtt", {})
        host = str(mcfg.get("host", "")).strip()
        if not host:
            host = urllib.parse.urlparse(self.cfg.get("ha_url", "")).hostname or ""
        if not host:
            self.on_status("error")
            return

        use_tls = bool(mcfg.get("tls", False))
        tls_insecure = bool(mcfg.get("tls_insecure", False))
        port = int(mcfg.get("port", 8883 if use_tls else 1883))

        client_id = f"hapilot_{self.slug}_{os.getpid()}"
        if hasattr(mqtt, "CallbackAPIVersion"):
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        else:
            self.client = mqtt.Client(client_id=client_id)

        if mcfg.get("username"):
            self.client.username_pw_set(mcfg["username"], mcfg.get("password", ""))

        if use_tls:
            try:
                ctx = self._build_ssl_context(tls_insecure)
                self.client.tls_set_context(ctx)
            except Exception as exc:
                log.error("Ошибка инициализации TLS для MQTT: %s", exc)
                self.on_status("error")
                return

        self.client.will_set(self.avail_topic, "offline", qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(2, 30)

        proto = "mqtts" if use_tls else "mqtt"
        log.info("Подключение к %s://%s:%d (slug=%s)...", proto, host, port, self.slug)
        self.on_status("connecting")

        self._stop.clear()
        self._refresh.clear()

        try:
            self.client.connect_async(host, port, keepalive=30)
            self.client.loop_start()
        except Exception as exc:
            log.error("MQTT error: %s", exc)
            self.on_status("error")
            return

        t = threading.Thread(target=self._poll_loop, name="ha-poll-loop", daemon=True)
        self._poll_thread = t
        t.start()

    def stop(self) -> None:
        self._stop.set()
        self._refresh.set()

        client = self.client
        self.client = None
        if client is not None:
            try:
                client.on_connect = None
                client.on_disconnect = None
                client.on_message = None
                client.publish(self.avail_topic, "offline", qos=1, retain=True)
                client.disconnect()
                client.loop_stop()
            except Exception:
                pass

        poll_thread = self._poll_thread
        self._poll_thread = None
        if poll_thread is not None and poll_thread.is_alive() and poll_thread is not threading.current_thread():
            poll_thread.join(timeout=3.5)
            if poll_thread.is_alive():
                log.warning("Поток опроса ha-poll-loop не завершился за 3.5 сек")

    def publish_notification_action(self, action: str, title: str = "", tag: str = "") -> None:
        client = self.client
        if self._stop.is_set() or client is None:
            return
        payload = {
            "event": "notification_action",
            "action": action,
            "title": title,
            "tag": tag,
        }
        try:
            client.publish(self.event_topic, json.dumps(payload, ensure_ascii=False), qos=1)
        except Exception as exc:
            log.debug("Failed to publish notification event: %s", exc)

    def _on_connect(self, client, _ud, _flags, rc, *_args) -> None:
        if self._stop.is_set():
            return
        if getattr(rc, "value", rc) != 0:
            log.warning("MQTT отказал в подключении: %s", rc)
            self.on_status("error")
            return

        proto = "MQTTS" if self.cfg.get("mqtt", {}).get("tls", False) else "MQTT"
        log.info("%s подключен (slug=%s, prefix=%s)", proto, self.slug, self.prefix)
        self.on_status("connected")

        perms = self._perms()
        has_battery = bool(perms.get("allow_battery", True)) and (self.backend.get_battery() is not None)
        has_temp = bool(perms.get("allow_temp", True)) and (self.backend.get_cpu_temp() is not None)

        capabilities = {
            "battery": has_battery,
            "cpu": bool(perms.get("allow_cpu", True)),
            "ram": bool(perms.get("allow_ram", True)),
            "disk": bool(perms.get("allow_disk", True)),
            "temp": has_temp,
            "uptime": bool(perms.get("allow_uptime", True)),
        }

        announce = {
            "slug": self.slug,
            "name": self.cfg.get("device_name") or socket.gethostname(),
            "os": self.backend.os_name,
            "version": self.version,
            "has_battery": has_battery,
            "capabilities": capabilities,
        }
        client.publish(self.announce_topic, json.dumps(announce, ensure_ascii=False), qos=1, retain=True)
        client.publish(self.avail_topic, "online", qos=1, retain=True)

        client.subscribe(self.cmd_topic, qos=1)
        client.subscribe(self.cmd_all_topic, qos=1)
        client.subscribe(self.notify_topic, qos=1)
        client.subscribe(self.notify_all_topic, qos=1)

        with self._lock:
            self._last_meta = None
            self._last_pos = None
            self._last_art_hash = None
            self._last_sys_sig = None
            self._last_outputs_ts = 0.0
            self._last_telemetry_ts = 0.0
            self._force_publish = True
        self._refresh.set()

    def _on_disconnect(self, *_args) -> None:
        if not self._stop.is_set():
            log.warning("MQTT соединение потеряно, переподключение...")
            self.on_status("reconnecting")

    def _current_cached_pos(self, now: float) -> float | None:
        if self._cached_pos is None:
            return None
        was_playing = (self._last_meta or {}).get("state") == "playing"
        pos = self._cached_pos + (max(0.0, now - self._cached_pos_ts) if was_playing else 0.0)
        if self._cached_duration is not None:
            pos = min(pos, self._cached_duration)
        return round(max(0.0, pos), 1)

    def _on_message(self, client, _ud, msg) -> None:
        if self._stop.is_set():
            return
        try:
            self._handle_message(client, msg)
        except Exception:
            log.exception("Ошибка обработки MQTT-сообщения (%s)", getattr(msg, "topic", ""))

    def _handle_message(self, client, msg) -> None:
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="ignore"))
        except Exception:
            return

        perms = self._perms()

        if msg.topic in (self.notify_topic, self.notify_all_topic):
            if perms.get("allow_notifications", True):
                log.debug("Получено уведомление (%s): title=%r", msg.topic, data.get("title"))
                self.on_notify(data)
            return

        action = str(data.get("action", "")).lower()
        value = data.get("value")

        if msg.topic == self.cmd_all_topic:
            if action == "open_url" and value and perms.get("allow_open_url", True):
                self.on_open_url(str(value), bool(data.get("in_panel", False)))
            return

        if msg.topic != self.cmd_topic:
            return

        log.debug("Получена команда: action=%s, value=%r", action, value)

        if action == "open_url" and value:
            if perms.get("allow_open_url", True):
                self.on_open_url(str(value), bool(data.get("in_panel", False)))
            return

        if action == "lock":
            if perms.get("allow_lock", True):
                self.backend.lock_screen()
                time.sleep(0.3)
                self._refresh.set()
            return

        if action == "power":
            val = str(value).lower()
            if val == "lock":
                if perms.get("allow_lock", True):
                    self.backend.lock_screen()
                    time.sleep(0.3)
                    self._refresh.set()
                return
            perm_map = {
                "shutdown": "allow_shutdown",
                "reboot": "allow_reboot",
                "suspend": "allow_suspend",
            }
            pkey = perm_map.get(val)
            if pkey and perms.get(pkey, True):
                client.publish(self.avail_topic, "offline", qos=1, retain=True)
                self.backend.power(val)
            return

        if action in ("volume_set", "volume_up", "volume_down", "mute", "unmute"):
            if not perms.get("allow_volume_control", True):
                return
            if action == "volume_set" and value is not None:
                self.backend.set_volume(int(round(float(value))))
            elif action == "volume_up":
                self.backend.step_volume(5)
            elif action == "volume_down":
                self.backend.step_volume(-5)
            elif action == "mute":
                self.backend.set_mute(True)
            elif action == "unmute":
                self.backend.set_mute(False)
        elif action == "select_output" and value:
            if not perms.get("allow_output_switch", True):
                return
            self.backend.set_audio_output(str(value))
            with self._lock:
                self._last_outputs_ts = 0.0
        elif action == "seek" and value is not None:
            if not perms.get("allow_media_control", True):
                return
            target = max(0.0, float(value))
            with self._lock:
                if self._cached_duration is not None:
                    target = min(target, self._cached_duration)
                self._cached_pos = round(target, 1)
                self._cached_pos_ts = time.monotonic()
            self.backend.media_seek(target)
        elif action == "seek_relative" and value is not None:
            if not perms.get("allow_media_control", True):
                return
            delta = float(value)
            now = time.monotonic()
            with self._lock:
                est = self._current_cached_pos(now)
            self.backend.media_seek_relative(delta, fallback_pos=est)
            if est is not None:
                with self._lock:
                    new_pos = max(0.0, est + delta)
                    if self._cached_duration is not None:
                        new_pos = min(new_pos, self._cached_duration)
                    self._cached_pos = round(new_pos, 1)
                    self._cached_pos_ts = time.monotonic()
        else:
            if not perms.get("allow_media_control", True):
                return
            self.backend.media_cmd(action)

        time.sleep(0.25)
        with self._lock:
            self._force_publish = True
        self._refresh.set()

    def _stabilize_media(self, media: dict, now: float) -> dict:
        st = media.get("state", "idle")
        track_key = (
            media.get("app_name", ""),
            media.get("title", ""),
            media.get("artist", ""),
            media.get("album", ""),
        )
        has_track = any(track_key)

        if st == "idle" or not has_track:
            self._cached_track_key = None
            self._cached_duration = None
            self._cached_pos = None
            return media

        if track_key != self._cached_track_key:
            self._cached_track_key = track_key
            self._cached_duration = media.get("duration")
            self._cached_pos = media.get("position")
            self._cached_pos_ts = now
            return media

        if media.get("duration") is None and self._cached_duration is not None:
            media["duration"] = self._cached_duration
        elif media.get("duration") is not None:
            self._cached_duration = media["duration"]

        if media.get("position") is None and media.get("duration") is not None:
            est = self._current_cached_pos(now)
            if est is not None:
                media["position"] = est
                self._cached_pos = est
                self._cached_pos_ts = now
        elif media.get("position") is not None:
            if media.get("duration") is not None:
                media["position"] = round(max(0.0, min(media["position"], media["duration"])), 1)
            self._cached_pos = media["position"]
            self._cached_pos_ts = now

        return media

    def _should_publish_media(self, state: dict, now: float) -> bool:
        meta = {k: v for k, v in state.items() if k != "position"}
        pos = state.get("position")

        if self._force_publish or meta != self._last_meta:
            return True
        if pos is None:
            return self._last_pos is not None
        if self._last_pos is None:
            return True

        elapsed = now - self._last_pub_ts
        expected = self._last_pos + (elapsed if state.get("state") == "playing" else 0.0)
        if abs(pos - expected) >= 2.5:
            return True
        if state.get("state") == "playing" and elapsed >= 30.0:
            return True
        return False

    def _collect_system_state(self, media_playing: bool, now: float) -> dict:
        perms = self._perms()
        acfg = self.cfg.get("activity", {})
        ccfg = self.cfg.get("calls", {})

        state: dict = {
            "permissions": {
                "allow_shutdown": bool(perms.get("allow_shutdown", True)),
                "allow_reboot": bool(perms.get("allow_reboot", True)),
                "allow_suspend": bool(perms.get("allow_suspend", True)),
                "allow_lock": bool(perms.get("allow_lock", True)),
                "allow_media_control": bool(perms.get("allow_media_control", True)),
                "allow_volume_control": bool(perms.get("allow_volume_control", True)),
                "allow_output_switch": bool(perms.get("allow_output_switch", True)),
                "allow_open_url": bool(perms.get("allow_open_url", True)),
                "allow_notifications": bool(perms.get("allow_notifications", True)),
            }
        }

        need_lock = bool(perms.get("allow_lock_state", True))
        need_act = bool(perms.get("allow_activity", True))
        locked = self.backend.is_screen_locked() if (need_lock or need_act) else False

        if need_lock:
            state["locked"] = locked
        else:
            state["locked"] = None

        if need_act:
            idle_sec = round(self.backend.get_idle_seconds(), 1)
            if self._was_media_playing and not media_playing:
                self._media_ended_ts = now
            self._was_media_playing = media_playing

            timeout_sec = max(10, int(acfg.get("idle_timeout_sec", 300)))
            ignore_media = bool(acfg.get("ignore_while_media_playing", True))
            reset_after_media = bool(acfg.get("reset_timer_after_media", True))
            inactive_locked = bool(acfg.get("inactive_when_locked", True))

            effective_idle = idle_sec
            if reset_after_media and self._media_ended_ts > 0.0 and not media_playing:
                effective_idle = min(idle_sec, max(0.0, now - self._media_ended_ts))

            media_override = False
            if locked and inactive_locked:
                active = False
            elif media_playing and ignore_media:
                active = True
                media_override = idle_sec >= timeout_sec
            else:
                active = effective_idle < timeout_sec

            state["active"] = active
            state["idle_sec"] = int(round(idle_sec))
            state["media_override"] = media_override
        else:
            state["active"] = None

        mon_mic = bool(perms.get("allow_mic_state", True)) and bool(ccfg.get("monitor_mic", True))
        mon_cam = bool(perms.get("allow_cam_state", True)) and bool(ccfg.get("monitor_camera", True))

        ext_mic_sites, ext_cam_sites, ext_fresh = (
            self.site_bridge.get_active_sites() if self.site_bridge else ([], [], False)
        )
        win_sites_cache: list[str] | None = None

        def _get_sites(kind: str, os_apps: list[str]) -> list[str]:
            nonlocal win_sites_cache
            if not any(is_browser_app(a) for a in os_apps):
                return []
            if ext_fresh:
                return ext_mic_sites if kind == "mic" else ext_cam_sites
            if win_sites_cache is None:
                win_sites_cache = self.backend.get_browser_window_sites()
            return win_sites_cache

        if mon_mic:
            mic_all = self.backend.get_mic_apps()
            mic_sites_raw = _get_sites("mic", mic_all)
            mic_active, mic_apps, mic_sites = evaluate_av_sources(mic_all, mic_sites_raw, ccfg)
            state["mic_active"] = mic_active
            state["mic_apps"] = mic_apps
            state["mic_all_apps"] = mic_all
            state["mic_sites"] = mic_sites
        else:
            mic_active = False
            state["mic_active"] = None

        if mon_cam:
            cam_all = self.backend.get_camera_apps()
            cam_sites_raw = _get_sites("cam", cam_all)
            cam_active, cam_apps, cam_sites = evaluate_av_sources(cam_all, cam_sites_raw, ccfg)
            state["cam_active"] = cam_active
            state["cam_apps"] = cam_apps
            state["cam_all_apps"] = cam_all
            state["cam_sites"] = cam_sites
        else:
            cam_active = False
            state["cam_active"] = None

        if mon_mic or mon_cam:
            state["call_active"] = bool(mic_active or cam_active)
        else:
            state["call_active"] = None

        if perms.get("allow_battery", True):
            bat = self.backend.get_battery()
            if bat is not None:
                state["battery_level"] = bat["level"]
                state["battery_charging"] = bat["charging"]
                state["battery_status"] = bat["status"]
        else:
            state["battery_level"] = None
            state["battery_charging"] = None

        tel_interval = max(5, int(perms.get("telemetry_interval_sec", 15)))
        if now - self._last_telemetry_ts >= tel_interval:
            self._last_telemetry = self.backend.get_telemetry(perms)
            self._last_telemetry_ts = now
        state.update(self._last_telemetry)

        for key, pkey in (
            ("cpu_percent", "allow_cpu"),
            ("ram_percent", "allow_ram"),
            ("disk_percent", "allow_disk"),
            ("cpu_temp", "allow_temp"),
            ("uptime_hours", "allow_uptime"),
        ):
            if not perms.get(pkey, True):
                state[key] = None

        return state

    def _poll_once(self) -> None:
        client = self.client
        if self._stop.is_set() or client is None:
            return

        wall_now = time.time()
        if wall_now - self._last_wall_ts > 30.0:
            if hasattr(self.backend, "reset_after_sleep"):
                self.backend.reset_after_sleep()
            self._last_outputs_ts = 0.0
            self._last_telemetry_ts = 0.0
            self._force_publish = True
        self._last_wall_ts = wall_now

        now = time.monotonic()
        perms = self._perms()
        media_playing = False

        if perms.get("allow_media_state", True):
            vol, muted = self.backend.get_audio()
            if perms.get("allow_audio_outputs", True):
                if now - self._last_outputs_ts >= 6.0:
                    self._last_outputs = self.backend.get_audio_outputs()
                    self._last_outputs_ts = now
                cur_out, all_outs = self._last_outputs
            else:
                cur_out, all_outs = None, []

            fetch_art = bool(perms.get("allow_artwork", True))
            raw_media = self.backend.get_media(fetch_artwork=fetch_art)
            art_bytes_to_pub: bytes | None = None
            pub_art = False
            should_pub_media = False
            media_payload: dict | None = None

            with self._lock:
                if raw_media is None:
                    if self._last_media is not None:
                        media = dict(self._last_media)
                        if media.get("duration") is not None:
                            est = self._current_cached_pos(now)
                            if est is not None:
                                media["position"] = est
                    else:
                        media = None
                else:
                    art_bytes = raw_media.pop("artwork_bytes", None)
                    if not fetch_art:
                        raw_media["artwork_hash"] = ""
                        art_bytes = None
                    media = self._stabilize_media(dict(raw_media), now)
                    self._last_media = dict(media)
                    art_hash = media.get("artwork_hash", "")
                    if art_hash != self._last_art_hash:
                        self._last_art_hash = art_hash
                        art_bytes_to_pub = art_bytes if art_hash and art_bytes else b""
                        pub_art = True

                if media is not None:
                    media_playing = media.get("state") == "playing"
                    media_payload = {
                        "volume": vol,
                        "muted": muted,
                        "audio_output": cur_out,
                        "audio_outputs": all_outs,
                        **media,
                    }
                    should_pub_media = self._should_publish_media(media_payload, now)
                    if should_pub_media:
                        self._last_meta = {k: v for k, v in media_payload.items() if k != "position"}
                        self._last_pos = media_payload.get("position")
                        self._last_pub_ts = now
                        self._force_publish = False

            if self._stop.is_set() or self.client is not client:
                return

            if pub_art and art_bytes_to_pub is not None:
                try:
                    client.publish(self.artwork_topic, art_bytes_to_pub, retain=True)
                except Exception:
                    pass

            if should_pub_media and media_payload is not None:
                try:
                    client.publish(
                        self.media_topic,
                        json.dumps(media_payload, ensure_ascii=False),
                        retain=True,
                    )
                except Exception:
                    pass
        else:
            if perms.get("allow_activity", True) and self.cfg.get("activity", {}).get("ignore_while_media_playing", True):
                raw_media = self.backend.get_media(fetch_artwork=False)
                if raw_media:
                    media_playing = raw_media.get("state") == "playing"

        if self._stop.is_set() or self.client is not client:
            return

        sys_state = self._collect_system_state(media_playing, now)
        sys_sig = {k: v for k, v in sys_state.items() if k != "idle_sec"}
        if sys_sig != self._last_sys_sig:
            self._last_sys_sig = sys_sig
            try:
                client.publish(
                    self.system_topic,
                    json.dumps(sys_state, ensure_ascii=False),
                    retain=True,
                )
            except Exception:
                pass

    def _poll_loop(self) -> None:
        try:
            while not self._stop.is_set():
                self._refresh.wait(timeout=2.0)
                self._refresh.clear()
                if self._stop.is_set() or self.client is None:
                    break
                try:
                    self._poll_once()
                except Exception:
                    log.exception("Ошибка в цикле опроса состояния ПК")
        finally:
            if hasattr(self.backend, "cleanup_thread_com"):
                self.backend.cleanup_thread_com()
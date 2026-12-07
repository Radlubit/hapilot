"""Локальный мост 127.0.0.1:47821 для приёма активных сайтов с микрофоном/камерой из браузера."""

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("hapilot")

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 47821
SITE_TTL_SEC = 18.0


class _ReuseServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class BrowserSiteBridge:
    def __init__(self, port: int = BRIDGE_PORT) -> None:
        self.port = port
        self._lock = threading.Lock()
        self._mic_sites: list[str] = []
        self._cam_sites: list[str] = []
        self._last_update: float = 0.0
        self._ever_connected: bool = False
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> None:
        if self._server is not None:
            return
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args) -> None:
                pass

            def _send_json(self, code: int, body: dict) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_OPTIONS(self) -> None:
                self._send_json(200, {"ok": True})

            def do_GET(self) -> None:
                if self.path.startswith("/ping"):
                    self._send_json(200, {"ok": True, "service": "hapilot"})
                else:
                    self._send_json(404, {"ok": False})

            def do_POST(self) -> None:
                if not self.path.startswith("/av-sites"):
                    self._send_json(404, {"ok": False})
                    return
                try:
                    length = min(int(self.headers.get("Content-Length", "0")), 65536)
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    data = json.loads(raw.decode("utf-8", errors="ignore"))
                    mic = [str(x).strip().lower() for x in (data.get("mic_sites") or []) if str(x).strip()]
                    cam = [str(x).strip().lower() for x in (data.get("cam_sites") or []) if str(x).strip()]
                    bridge._update(mic, cam)
                    self._send_json(200, {"ok": True})
                except Exception:
                    self._send_json(400, {"ok": False})

        try:
            self._server = _ReuseServer((BRIDGE_HOST, self.port), Handler)
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
            log.info("Мост расширений браузера запущен на http://%s:%d", BRIDGE_HOST, self.port)
        except OSError as exc:
            log.warning("Не удалось запустить мост расширений на порту %d: %s", self.port, exc)
            self._server = None

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None

    def _update(self, mic_sites: list[str], cam_sites: list[str]) -> None:
        with self._lock:
            self._mic_sites = sorted(set(mic_sites))
            self._cam_sites = sorted(set(cam_sites))
            self._last_update = time.monotonic()
            self._ever_connected = True

    def is_running(self) -> bool:
        return self._server is not None

    def is_extension_fresh(self) -> bool:
        with self._lock:
            return self._last_update > 0.0 and (time.monotonic() - self._last_update) <= SITE_TTL_SEC

    def has_extension_connected(self) -> bool:
        with self._lock:
            return self._ever_connected

    def get_active_sites(self) -> tuple[list[str], list[str], bool]:
        with self._lock:
            fresh = self._last_update > 0.0 and (time.monotonic() - self._last_update) <= SITE_TTL_SEC
            if not fresh:
                return [], [], False
            return list(self._mic_sites), list(self._cam_sites), True
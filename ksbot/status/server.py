"""A tiny HTTP server: /  (the page), /api/status (the same data as JSON), /screen.png, and
POST /control (stop | start | restart | play [minutes] | resume: writes a request file; the supervisor
acts on it)."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from ksbot import control
from ksbot.config import Config
from ksbot.procutil import NO_WINDOW
from ksbot.status.collect import cached, collect
from ksbot.status.render import render


def _jsonable(o):
    if isinstance(o, datetime):
        return o.isoformat()
    return str(o)


def capture_screen(config: Config) -> bytes | None:
    """One read-only `adb exec-out screencap`; never a tap."""
    out = subprocess.run([config.adb.path, "-s", config.adb.serial, "exec-out", "screencap", "-p"],
                         capture_output=True, timeout=10, creationflags=NO_WINDOW)
    return out.stdout if out.returncode == 0 and out.stdout[:4] == b"\x89PNG" else None


def make_handler(config: Config):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            try:
                if path in ("/", "/index.html"):
                    self._send(200, render(collect(config)).encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/api/status":
                    body = json.dumps(collect(config), default=_jsonable, indent=1).encode("utf-8")
                    self._send(200, body, "application/json")
                elif path == "/screen.png":
                    png = cached("screen", 10, lambda: capture_screen(config))
                    if png:
                        self._send(200, png, "image/png")
                    else:
                        self._send(404, b"no screen capture available", "text/plain")
                else:
                    self._send(404, b"not found", "text/plain")
            except Exception as e:  # noqa: BLE001 - a page error must never kill the server
                self._send(500, f"status page error: {type(e).__name__}: {e}".encode(), "text/plain")

        def do_POST(self):  # noqa: N802
            """The only write: ask the supervisor to stop / start / restart (it does the work)."""
            path = self.path.split("?", 1)[0]
            try:
                if path != "/control":
                    self._send(404, b"not found", "text/plain")
                    return
                size = min(int(self.headers.get("Content-Length") or 0), 200)
                form = parse_qs(self.rfile.read(size).decode("ascii", errors="replace"))
                action = (form.get("action") or [""])[0]
                if action not in control.ACTIONS:
                    self._send(400, b"unknown action", "text/plain")
                    return
                minutes = None
                if action == "play":  # a missing or non-numeric value means the default; the range is clamped
                    minutes = control.clamp_minutes((form.get("minutes") or [""])[0])
                control.request(config.root, action, minutes)
                self.send_response(303)  # back to the page, which shows the request pending
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            except Exception as e:  # noqa: BLE001
                self._send(500, f"control error: {type(e).__name__}: {e}".encode(), "text/plain")

        def log_message(self, *a):  # keep the console quiet
            pass

    return Handler


def serve(config: Config, host: str, port: int) -> None:
    ThreadingHTTPServer((host, port), make_handler(config)).serve_forever()

"""Local HTTP server for the AI Usage & Resets web dashboard."""

from __future__ import annotations

import http.server
import json
import urllib.parse
from pathlib import Path
from typing import Any

from .providers import PROVIDERS, fetch_all_usage, invalidate_cache
from .providers.alibaba import (
    complete_alibaba_oauth_callback,
    disconnect_alibaba_oauth,
    get_alibaba_oauth_status,
    start_alibaba_oauth,
)
from .providers.tencent import fetch_tencent_usage

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    server_version = "AIUsageDashboard/0.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self.send_response(404)
            self.end_headers()
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 65536:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return
        if parsed.path == "/api/health":
            self._send_json(200, {"ok": True})
            return
        if parsed.path == "/api/usage":
            qs = urllib.parse.parse_qs(parsed.query)
            refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self._send_json(200, fetch_all_usage(refresh=refresh))
            return
        if parsed.path == "/api/codexbar/tencent":
            self._send_json(200, _to_codexbar_snapshot(fetch_tencent_usage().to_dict()))
            return
        if parsed.path.startswith("/api/providers/"):
            pid = parsed.path.removeprefix("/api/providers/").strip("/")
            provider_map = dict(PROVIDERS)
            if pid not in provider_map:
                self._send_json(404, {"error": f"Unknown provider: {pid}"})
                return
            self._send_json(200, provider_map[pid]().to_dict())
            return
        if parsed.path == "/api/oauth/alibaba/status":
            self._send_json(200, get_alibaba_oauth_status())
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/oauth/alibaba/start":
            try:
                res = start_alibaba_oauth()
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        if parsed.path == "/api/oauth/alibaba/callback":
            body = self._read_json_body()
            cb_url = str(body.get("callback_url") or "").strip()
            if not cb_url:
                self._send_json(400, {"error": "callback_url is required"})
                return
            try:
                res = complete_alibaba_oauth_callback(cb_url)
                invalidate_cache()
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return
        if parsed.path == "/api/oauth/alibaba/disconnect":
            disconnect_alibaba_oauth()
            invalidate_cache()
            self._send_json(200, {"connected": False})
            return
        self.send_response(404)
        self.end_headers()


def _to_codexbar_snapshot(provider: dict[str, Any]) -> dict[str, Any]:
    """Convert normalized ProviderStatus dict into CodexBar plugin snapshot shape."""
    if provider.get("status") not in ("ok", "partial") or not provider.get("windows"):
        return {
            "error": provider.get("error") or f"Provider status: {provider.get('status')}",
        }
    windows = provider["windows"]
    primary = windows[0]
    snapshot: dict[str, Any] = {
        "primary": {
            "usedPercent": primary.get("used_percent") or 0.0,
            "resetsAt": primary.get("resets_at"),
            "windowMinutes": int((primary.get("window_seconds") or 2592000) / 60),
        },
        "loginMethod": provider.get("plan") or "Token Plan",
    }
    if provider.get("account"):
        snapshot["accountEmail"] = provider["account"]
    if len(windows) > 1:
        sec = windows[1]
        snapshot["secondary"] = {
            "usedPercent": sec.get("used_percent") or 0.0,
            "resetsAt": sec.get("resets_at"),
            "windowMinutes": int((sec.get("window_seconds") or 604800) / 60),
        }
    rows = [{"label": d["label"], "value": d["value"]} for d in provider.get("details", [])]
    if primary.get("used_amount") is not None and primary.get("total_amount") is not None:
        rows.insert(
            0,
            {
                "label": "Credits",
                "value": f"{primary['used_amount']:g} / {primary['total_amount']:g} {primary.get('unit', '')}".strip(),
            },
        )
    if rows:
        snapshot["details"] = [{"title": provider.get("name", "Usage"), "rows": rows}]
    return snapshot


def run_server(host: str = "127.0.0.1", port: int = 8788) -> None:
    server = http.server.ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"AI Usage Dashboard listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

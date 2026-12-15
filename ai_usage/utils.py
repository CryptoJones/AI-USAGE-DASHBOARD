"""Shared utilities: pass lookups, timestamps, formatting, and secure file storage."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def config_dir() -> Path:
    base = os.environ.get("AI_USAGE_CONFIG_DIR")
    path = Path(base).expanduser() if base else Path.home() / ".config" / "ai-usage-dashboard"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def write_secret_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_timestamp_utc(value: Any, *, naive_tz: timezone = timezone.utc) -> str | None:
    """Parse ISO strings, naive 'YYYY-MM-DD HH:MM:SS', or epoch sec/ms into UTC ISO-8601 Z."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.isdigit():
            return parse_timestamp_utc(int(raw), naive_tz=naive_tz)
        normalized = raw.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    dt = None
            if dt is None:
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=naive_tz)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return None


def read_pass(entry: str, timeout: float = 5.0) -> str | None:
    """Read the first non-empty line from `pass show <entry>` without raising on missing entries."""
    try:
        proc = subprocess.run(
            ["pass", "show", entry],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    first = proc.stdout.splitlines()[0].strip()
    return first or None


def read_secret(env_var: str, pass_entry: str, timeout: float = 5.0) -> str | None:
    """Read a credential from environment variable first, then fall back to `pass`."""
    env_val = os.environ.get(env_var, "").strip()
    if env_val:
        return env_val
    return read_pass(pass_entry, timeout=timeout)


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            body = {"raw": raw[:500]}
        return exc.code, body


def clamp_percent(value: float) -> float:
    return round(min(100.0, max(0.0, value)), 2)


def format_countdown(iso_ts: str | None, now: datetime | None = None) -> str:
    if not iso_ts:
        return "—"
    parsed = parse_timestamp_utc(iso_ts)
    if not parsed:
        return "—"
    target = datetime.fromisoformat(parsed.replace("Z", "+00:00"))
    ref = now or datetime.now(timezone.utc)
    delta = int((target - ref).total_seconds())
    if delta <= 0:
        return "now"
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)

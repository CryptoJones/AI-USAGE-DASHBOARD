"""Google provider: Antigravity (`agy`) quota + Gemini API key probe."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from ..models import DetailItem, ProviderStatus, QuotaWindow
from ..utils import clamp_percent, http_json, parse_timestamp_utc, read_secret, utc_now_iso

AGY_USAGE_ARGS = [
    "-p",
    "/usage",
    "--output-format",
    "json",
    "--print-timeout",
    "20s",
]

WINDOW_SECONDS = {
    "5h": 5 * 3600,
    "weekly": 7 * 86400,
}


def parse_agy_usage_stdout(stdout: str) -> dict[str, Any] | None:
    """Extract the `usage` command payload from `agy -p /usage --output-format json`."""
    for line in stdout.splitlines():
        trimmed = line.strip()
        if not trimmed.startswith("{"):
            continue
        try:
            obj = json.loads(trimmed)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("status") != "SUCCESS":
            continue
        cmd = obj.get("command")
        if isinstance(cmd, dict) and cmd.get("name") == "usage" and isinstance(cmd.get("data"), dict):
            return cmd["data"]
    return None


def parse_agy_error_stdout(stdout: str) -> str | None:
    for line in stdout.splitlines():
        trimmed = line.strip()
        if not trimmed.startswith("{"):
            continue
        try:
            obj = json.loads(trimmed)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("status") == "ERROR" and isinstance(obj.get("error"), str):
            return obj["error"].strip()
    return None


def _parse_agy_buckets(data: dict[str, Any]) -> tuple[list[QuotaWindow], list[DetailItem]]:
    windows: list[QuotaWindow] = []
    details: list[DetailItem] = []
    groups = data.get("groups")
    if not isinstance(groups, list):
        return windows, details

    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = group.get("name") or "Antigravity"
        group_desc = group.get("description")
        if isinstance(group_desc, str) and group_desc.strip():
            details.append(DetailItem(label=str(group_name), value=group_desc.strip()))
        raw_buckets = group.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        enabled = [b for b in raw_buckets if isinstance(b, dict) and b.get("disabled") is not True]
        for b in enabled:
            frac = b.get("remaining_fraction")
            if not isinstance(frac, (int, float)):
                continue
            rem_pct = clamp_percent(float(frac) * 100.0)
            used_pct = clamp_percent(100.0 - rem_pct)
            win_key = b.get("window") if isinstance(b.get("window"), str) else ""
            b_name = b.get("name") if isinstance(b.get("name"), str) else win_key or "Quota"
            label = f"{group_name} · {b_name}" if len(enabled) > 1 else str(group_name)
            windows.append(
                QuotaWindow(
                    id=str(b.get("id") or f"agy-{win_key or len(windows)}"),
                    label=label,
                    used_percent=used_pct,
                    remaining_percent=rem_pct,
                    unit="%",
                    resets_at=parse_timestamp_utc(b.get("reset_time")),
                    window_seconds=WINDOW_SECONDS.get(win_key),
                )
            )
    return windows, details


def _probe_gemini_api() -> DetailItem:
    key = read_secret("GEMINI_API_KEY", "google/gemini-api-key")
    if not key:
        return DetailItem(label="Gemini API", value="No key in GEMINI_API_KEY or pass (google/gemini-api-key)")
    status, body = http_json(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100",
        headers={"x-goog-api-key": key, "Accept": "application/json"},
        timeout=8.0,
    )
    if status == 200:
        models = body.get("models") if isinstance(body, dict) else None
        count = len(models) if isinstance(models, list) else "?"
        return DetailItem(label="Gemini API Key", value=f"Active (HTTP 200, {count} models visible; no REST quota endpoint)")
    err_msg = ""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err_msg = str(body["error"].get("message") or "")
    detail = f"HTTP {status}" + (f" ({err_msg[:80]})" if err_msg else "")
    return DetailItem(label="Gemini API Key", value=detail)


def fetch_google_usage() -> ProviderStatus:
    updated_at = utc_now_iso()
    agy_bin = shutil.which("agy")
    windows: list[QuotaWindow] = []
    details: list[DetailItem] = []
    agy_error: str | None = None
    agy_ok = False

    if not agy_bin:
        agy_error = "`agy` CLI not found in PATH"
    else:
        env = dict(os.environ)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        try:
            proc = subprocess.run(
                [agy_bin, *AGY_USAGE_ARGS],
                capture_output=True,
                text=True,
                env=env,
                timeout=28,
                check=False,
            )
            data = parse_agy_usage_stdout(proc.stdout)
            if data is not None:
                windows, details = _parse_agy_buckets(data)
                agy_ok = bool(windows)
                if not windows:
                    agy_error = "agy returned no active quota buckets"
            else:
                agy_error = parse_agy_error_stdout(proc.stdout)
                if not agy_error:
                    combined = (proc.stderr or proc.stdout or "").strip()
                    agy_error = combined.splitlines()[-1][:200] if combined else f"agy exited {proc.returncode}"
        except subprocess.TimeoutExpired:
            agy_error = "agy /usage timed out"
        except OSError as exc:
            agy_error = f"Failed to run agy: {exc}"

    gemini_detail = _probe_gemini_api()
    details.append(gemini_detail)

    plan = "Antigravity (`agy`) + Gemini API"
    if agy_ok:
        status = "ok"
    elif "Active" in gemini_detail.value:
        status = "partial"
    else:
        status = "error" if agy_bin else "unavailable"

    return ProviderStatus(
        id="google",
        name="Google (Antigravity + Gemini)",
        status=status,
        updated_at=updated_at,
        plan=plan,
        account="agy CLI + pass google/gemini-api-key",
        windows=windows,
        details=details,
        error=agy_error,
    )

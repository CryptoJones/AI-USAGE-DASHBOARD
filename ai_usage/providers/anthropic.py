"""Anthropic (Claude Code OAuth + API key) usage & reset fetcher."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ..models import DetailItem, ProviderStatus, QuotaWindow
from ..utils import clamp_percent, parse_timestamp_utc, read_pass, utc_now_iso

OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
MODELS_URL = "https://api.anthropic.com/v1/models"
ANTHROPIC_BETA_OAUTH = "oauth-2025-04-20"
CLAUDE_USER_AGENT = "claude-code/2.1.0"

SESSION_SECONDS = 5 * 3600
WEEKLY_SECONDS = 7 * 86400
MONTHLY_SECONDS = 30 * 86400
REJECTED_TOKEN_HOLD_SECONDS = 3600

_HOLD_LOCK = threading.Lock()
_REJECTED_HOLD: dict[str, Any] | None = None


def _claude_credentials_path() -> Path:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(cfg).expanduser() if cfg else Path.home() / ".claude"
    return base / ".credentials.json"


def _format_plan_type(sub_type: Any, rate_tier: Any) -> str | None:
    sub = str(sub_type).strip() if isinstance(sub_type, str) and sub_type.strip() else ""
    tier = str(rate_tier).strip() if isinstance(rate_tier, str) and rate_tier.strip() else ""
    if not sub:
        return None
    if sub.lower() == "max":
        m = re.search(r"(?:^|_)max_(\d+x)$", tier, re.IGNORECASE)
        if m:
            return f"Claude Max ({m.group(1).lower()})"
        return "Claude Max"
    if sub.lower() == "pro":
        return "Claude Pro"
    return f"Claude {sub.title()}"


def _money_to_major(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if not isinstance(val, dict):
        return None
    minor = val.get("amount_minor")
    if not isinstance(minor, (int, float)) or isinstance(minor, bool):
        return None
    exp = val.get("exponent", 2)
    if not isinstance(exp, int) or exp < 0 or exp > 6:
        return None
    return float(minor) / (10**exp)


def _parse_window(raw: Any, *, wid: str, label: str, window_seconds: int) -> QuotaWindow | None:
    if not isinstance(raw, dict):
        return None
    pct = raw.get("utilization")
    if not isinstance(pct, (int, float)) or isinstance(pct, bool):
        pct = raw.get("used_percentage")
    if not isinstance(pct, (int, float)) or isinstance(pct, bool):
        return None
    used_pct = clamp_percent(float(pct))
    return QuotaWindow(
        id=wid,
        label=label,
        used_percent=used_pct,
        remaining_percent=clamp_percent(100.0 - used_pct),
        unit="%",
        resets_at=parse_timestamp_utc(raw.get("resets_at")),
        window_seconds=window_seconds,
    )


def _extract_scoped_weekly(data: dict[str, Any]) -> list[QuotaWindow]:
    out: list[QuotaWindow] = []
    limits = data.get("limits")
    if isinstance(limits, list):
        for idx, item in enumerate(limits):
            if not isinstance(item, dict) or item.get("kind") != "weekly_scoped":
                continue
            pct = item.get("percent")
            if not isinstance(pct, (int, float)) or isinstance(pct, bool):
                continue
            scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
            model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            model_name = str(model.get("display_name") or f"Model {idx + 1}").strip()
            used_pct = clamp_percent(float(pct))
            out.append(
                QuotaWindow(
                    id=f"anthropic-weekly-scoped-{idx}",
                    label=f"Weekly ({model_name})",
                    used_percent=used_pct,
                    remaining_percent=clamp_percent(100.0 - used_pct),
                    unit="%",
                    resets_at=parse_timestamp_utc(item.get("resets_at")),
                    window_seconds=WEEKLY_SECONDS,
                )
            )
    if not out:
        for key, label in (
            ("seven_day_sonnet", "Weekly (Sonnet)"),
            ("seven_day_opus", "Weekly (Opus)"),
            ("fable_weekly", "Weekly (Model Scoped)"),
            ("fable_seven_day", "Weekly (Model Scoped)"),
            ("seven_day_fable", "Weekly (Model Scoped)"),
        ):
            win = _parse_window(data.get(key), wid=f"anthropic-{key}", label=label, window_seconds=WEEKLY_SECONDS)
            if win is not None:
                out.append(win)
    return out


def _extract_extra_usage(data: dict[str, Any]) -> tuple[QuotaWindow | None, DetailItem | None]:
    spend = data.get("spend")
    if isinstance(spend, dict):
        spent = _money_to_major(spend.get("used"))
        limit = _money_to_major(spend.get("limit"))
        if limit is None and isinstance(spend.get("cap"), dict):
            limit = _money_to_major(spend["cap"].get("money"))
        balance = _money_to_major(spend.get("balance"))
        currency = (
            (spend.get("used") or {}).get("currency")
            or (spend.get("limit") or {}).get("currency")
            or "USD"
        )
        pct = spend.get("percent")
        if not isinstance(pct, (int, float)) and limit and limit > 0 and spent is not None:
            pct = (spent / limit) * 100.0
        if limit and limit > 0 and isinstance(pct, (int, float)):
            used_pct = clamp_percent(float(pct))
            win = QuotaWindow(
                id="anthropic-monthly-spend",
                label="Monthly Spend Limit",
                used_percent=used_pct,
                remaining_percent=clamp_percent(100.0 - used_pct),
                used_amount=round(spent, 2) if spent is not None else None,
                total_amount=round(limit, 2),
                unit=str(currency),
                window_seconds=MONTHLY_SECONDS,
            )
            detail = DetailItem(
                label="Extra Usage",
                value=(
                    f"{spent:.2f} / {limit:.2f} {currency}"
                    + (f" (balance {balance:.2f} {currency})" if balance is not None else "")
                    if spent is not None
                    else f"Limit {limit:.2f} {currency}"
                ),
            )
            return win, detail
        if balance is not None:
            return None, DetailItem(label="Prepaid Balance", value=f"{balance:.2f} {currency}")

    extra = data.get("extra_usage")
    if isinstance(extra, dict):
        exp = extra.get("decimal_places") if isinstance(extra.get("decimal_places"), int) else 2
        limit = _money_to_major({"amount_minor": extra.get("monthly_limit"), "exponent": exp})
        spent = _money_to_major({"amount_minor": extra.get("used_credits"), "exponent": exp})
        currency = str(extra.get("currency") or "USD").strip() or "USD"
        if limit and limit > 0 and spent is not None:
            used_pct = clamp_percent((spent / limit) * 100.0)
            win = QuotaWindow(
                id="anthropic-extra-usage",
                label="Extra Usage",
                used_percent=used_pct,
                remaining_percent=clamp_percent(100.0 - used_pct),
                used_amount=round(spent, 2),
                total_amount=round(limit, 2),
                unit=currency,
                window_seconds=MONTHLY_SECONDS,
            )
            return win, DetailItem(label="Extra Usage", value=f"{spent:.2f} / {limit:.2f} {currency}")
    return None, None


def parse_anthropic_oauth_usage(
    data: dict[str, Any],
    *,
    plan_label: str | None = None,
    account_label: str | None = None,
    extra_details: list[DetailItem] | None = None,
    updated_at: str | None = None,
) -> ProviderStatus:
    ts = updated_at or utc_now_iso()
    windows: list[QuotaWindow] = []
    details: list[DetailItem] = list(extra_details or [])

    session_win = _parse_window(
        data.get("five_hour"),
        wid="anthropic-5h",
        label="5-Hour Session",
        window_seconds=SESSION_SECONDS,
    )
    if session_win is not None:
        windows.append(session_win)

    weekly_win = _parse_window(
        data.get("seven_day"),
        wid="anthropic-weekly",
        label="Weekly Limit",
        window_seconds=WEEKLY_SECONDS,
    )
    if weekly_win is not None:
        windows.append(weekly_win)

    windows.extend(_extract_scoped_weekly(data))

    spend_win, spend_detail = _extract_extra_usage(data)
    if not windows and spend_win is not None:
        windows.append(spend_win)
    elif spend_detail is not None:
        details.append(spend_detail)

    return ProviderStatus(
        id="anthropic",
        name="Anthropic (Claude)",
        status="ok" if windows else "partial",
        updated_at=ts,
        plan=plan_label or "Claude OAuth",
        account=account_label or "claude.ai OAuth",
        windows=windows,
        details=details,
        error=None if windows else "Anthropic OAuth response returned no active quota windows",
    )


def _probe_anthropic_api_key() -> tuple[DetailItem | None, bool]:
    env_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    candidates: list[tuple[str, str]] = []
    if env_key:
        candidates.append(("ANTHROPIC_API_KEY", env_key))
    for entry in ("anthropic/api-key", "claude/api-key"):
        val = read_pass(entry)
        if val:
            candidates.append((f"pass {entry}", val))

    if not candidates:
        return None, False

    source_label, key = candidates[0]
    req = urllib.request.Request(
        MODELS_URL,
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            models = body.get("data") if isinstance(body, dict) else None
            count = len(models) if isinstance(models, list) else "?"
            return DetailItem(label="API Key", value=f"Active ({source_label}, HTTP 200, {count} models)"), True
    except urllib.error.HTTPError as exc:
        return DetailItem(label="API Key", value=f"{source_label}: HTTP {exc.code} (invalid/expired key)"), False
    except Exception as exc:
        return DetailItem(label="API Key", value=f"{source_label}: {exc}"), False


def _read_claude_oauth() -> tuple[dict[str, Any] | None, float]:
    path = _claude_credentials_path()
    if not path.exists():
        return None, 0.0
    try:
        mtime = path.stat().st_mtime
        data = json.loads(path.read_text(encoding="utf-8"))
        oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
        return (oauth if isinstance(oauth, dict) else None), mtime
    except (OSError, json.JSONDecodeError):
        return None, 0.0


def fetch_anthropic_usage() -> ProviderStatus:
    updated_at = utc_now_iso()
    oauth, cred_mtime = _read_claude_oauth()
    api_detail, api_ok = _probe_anthropic_api_key()
    extra_details = [api_detail] if api_detail is not None else []

    if not oauth:
        return ProviderStatus(
            id="anthropic",
            name="Anthropic (Claude)",
            status="partial" if api_ok else "needs_auth",
            updated_at=updated_at,
            plan="API Key" if api_ok else "Claude Code OAuth",
            account="~/.claude/.credentials.json",
            details=extra_details,
            error=None if api_ok else "Not signed in to Claude Code — run `claude auth login` (or set ANTHROPIC_API_KEY)",
        )

    plan_label = _format_plan_type(oauth.get("subscriptionType"), oauth.get("rateLimitTier"))
    token = str(oauth.get("accessToken") or "").strip()
    if not token:
        reason = str(oauth.get("loginEnded") or "").strip()
        extra_msg = f" ({reason})" if reason else ""
        return ProviderStatus(
            id="anthropic",
            name="Anthropic (Claude)",
            status="partial" if api_ok else "needs_auth",
            updated_at=updated_at,
            plan=plan_label or "Claude OAuth",
            account="~/.claude/.credentials.json",
            details=extra_details,
            error=None if api_ok else f"Claude OAuth signed out{extra_msg} — run `claude auth login` to refresh",
        )

    token_fp = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now_mono = time.monotonic()
    with _HOLD_LOCK:
        if (
            _REJECTED_HOLD is not None
            and _REJECTED_HOLD["fp"] == token_fp
            and _REJECTED_HOLD["mtime"] == cred_mtime
            and now_mono < _REJECTED_HOLD["until"]
        ):
            return ProviderStatus(
                id="anthropic",
                name="Anthropic (Claude)",
                status="partial" if api_ok else "needs_auth",
                updated_at=updated_at,
                plan=plan_label or "Claude OAuth",
                account="~/.claude/.credentials.json",
                details=extra_details,
                error=_REJECTED_HOLD["error"],
            )

    req = urllib.request.Request(
        OAUTH_USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": ANTHROPIC_BETA_OAUTH,
            "User-Agent": CLAUDE_USER_AGENT,
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            raise ValueError("Unexpected Anthropic OAuth usage payload")
        return parse_anthropic_oauth_usage(
            data,
            plan_label=plan_label,
            account_label="claude.ai OAuth",
            extra_details=extra_details,
            updated_at=updated_at,
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 429):
            retry_after = exc.headers.get("Retry-After")
            hold_sec = REJECTED_TOKEN_HOLD_SECONDS
            if retry_after and retry_after.isdigit():
                hold_sec = max(60, min(REJECTED_TOKEN_HOLD_SECONDS, int(retry_after)))
            err_msg = (
                "Anthropic usage rate-limited (HTTP 429) — backing off"
                if exc.code == 429
                else f"Claude OAuth token expired/unauthorized (HTTP {exc.code}) — run `claude` to refresh"
            )
            _set_rejected_hold(token_fp, cred_mtime, now_mono + hold_sec, err_msg)
            return ProviderStatus(
                id="anthropic",
                name="Anthropic (Claude)",
                status="partial" if api_ok else ("error" if exc.code == 429 else "needs_auth"),
                updated_at=updated_at,
                plan=plan_label or "Claude OAuth",
                account="~/.claude/.credentials.json",
                details=extra_details,
                error=err_msg,
            )
        return ProviderStatus(
            id="anthropic",
            name="Anthropic (Claude)",
            status="error",
            updated_at=updated_at,
            plan=plan_label or "Claude OAuth",
            account="~/.claude/.credentials.json",
            details=extra_details,
            error=f"Anthropic usage request failed (HTTP {exc.code})",
        )
    except Exception as exc:
        return ProviderStatus(
            id="anthropic",
            name="Anthropic (Claude)",
            status="error",
            updated_at=updated_at,
            plan=plan_label or "Claude OAuth",
            account="~/.claude/.credentials.json",
            details=extra_details,
            error=f"Anthropic usage request failed: {exc}",
        )


def _set_rejected_hold(fp: str, mtime: float, until: float, error: str) -> None:
    global _REJECTED_HOLD
    with _HOLD_LOCK:
        _REJECTED_HOLD = {"fp": fp, "mtime": mtime, "until": until, "error": error}

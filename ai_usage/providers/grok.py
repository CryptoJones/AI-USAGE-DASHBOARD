"""Grok (xAI SuperGrok CLI) usage & reset fetcher."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import DetailItem, ProviderStatus, QuotaWindow
from ..utils import clamp_percent, http_json, parse_timestamp_utc, utc_now_iso

DEFAULT_PROXY_BASE = "https://cli-chat-proxy.grok.com/v1"
PREFERRED_ISSUER = "https://auth.x.ai"
CURSOR_AUTH_KEY = "cursor::session"
WEEKLY_SECONDS = 7 * 86400
MONTHLY_SECONDS = 30 * 86400


def _grok_auth_path() -> Path:
    grok_home = os.environ.get("GROK_HOME")
    if grok_home:
        return Path(grok_home).expanduser() / "auth.json"
    return Path.home() / ".grok" / "auth.json"


def _parse_money(val: Any) -> float | None:
    if not isinstance(val, dict):
        return None
    raw = val.get("val")
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        try:
            return float(raw)
        except ValueError:
            return None
    return None


def _select_grok_session(auth_data: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    preferred_seen = False
    expired_preferred: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    now_ts = datetime.now(timezone.utc).timestamp()

    for key, entry in auth_data.items():
        if key == CURSOR_AUTH_KEY or not isinstance(entry, dict):
            continue
        token = entry.get("key")
        if not isinstance(token, str) or not token.strip():
            continue
        is_pref = key == PREFERRED_ISSUER or key.startswith(f"{PREFERRED_ISSUER}::")
        if is_pref:
            preferred_seen = True
            exp = parse_timestamp_utc(entry.get("expires_at"))
            fresh = True
            if exp:
                exp_ts = datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp()
                fresh = exp_ts - now_ts > 300
            if fresh:
                return entry, None
            expired_preferred = expired_preferred or entry
        elif fallback is None:
            fallback = entry

    chosen = expired_preferred or (None if preferred_seen else fallback)
    if chosen is None:
        return None, "Not signed in to Grok — run `grok` to authenticate"
    exp = parse_timestamp_utc(chosen.get("expires_at"))
    if exp:
        exp_ts = datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp()
        if exp_ts - now_ts <= 300:
            return None, "Grok OAuth session expired — run `grok` to refresh"
    return chosen, None


def parse_grok_billing(
    credits_data: dict[str, Any],
    fallback_data: dict[str, Any] | None = None,
    *,
    account_label: str | None = None,
    updated_at: str | None = None,
) -> ProviderStatus:
    ts = updated_at or utc_now_iso()
    cfg = credits_data.get("config") if isinstance(credits_data.get("config"), dict) else credits_data
    if not isinstance(cfg, dict) or not cfg:
        return ProviderStatus(
            id="grok",
            name="Grok (xAI)",
            status="error",
            updated_at=ts,
            account=account_label,
            error="Grok billing response did not include config",
        )

    windows: list[QuotaWindow] = []
    details: list[DetailItem] = []

    period = cfg.get("currentPeriod") if isinstance(cfg.get("currentPeriod"), dict) else {}
    period_end = period.get("end") or cfg.get("billingPeriodEnd")
    resets_at = parse_timestamp_utc(period_end)

    pct = cfg.get("creditUsagePercent")
    if isinstance(pct, (int, float)):
        used_pct = clamp_percent(float(pct))
        period_type = str(period.get("type") or "")
        is_weekly = "WEEKLY" in period_type or not period_type
        windows.append(
            QuotaWindow(
                id="grok-weekly" if is_weekly else "grok-period",
                label="Weekly Credits" if is_weekly else "Period Credits",
                used_percent=used_pct,
                remaining_percent=clamp_percent(100.0 - used_pct),
                unit="%",
                resets_at=resets_at,
                window_seconds=WEEKLY_SECONDS if is_weekly else None,
            )
        )

    # Monthly budget / billing cycle if reported in credits or default /billing payload
    fb_cfg = (
        (fallback_data or {}).get("config")
        if isinstance((fallback_data or {}).get("config"), dict)
        else (fallback_data or {})
    )
    monthly_added = False
    for source in (cfg, fb_cfg):
        if not isinstance(source, dict):
            continue
        limit_val = _parse_money(source.get("monthlyLimit"))
        used_val = _parse_money(source.get("used"))
        period_end_str = source.get("billingPeriodEnd") or (
            source.get("currentPeriod", {}).get("end")
            if isinstance(source.get("currentPeriod"), dict)
            else None
        )
        m_reset = parse_timestamp_utc(period_end_str)
        if limit_val and limit_val > 0 and used_val is not None:
            m_pct = clamp_percent((used_val / limit_val) * 100.0)
            windows.append(
                QuotaWindow(
                    id="grok-monthly",
                    label="Monthly Limit",
                    used_percent=m_pct,
                    remaining_percent=clamp_percent(100.0 - m_pct),
                    used_amount=round(used_val, 2),
                    total_amount=round(limit_val, 2),
                    unit="USD",
                    resets_at=m_reset,
                    window_seconds=MONTHLY_SECONDS,
                )
            )
            monthly_added = True
            break

    if not monthly_added and isinstance(fb_cfg, dict):
        fb_reset = parse_timestamp_utc(fb_cfg.get("billingPeriodEnd"))
        fb_used = _parse_money(fb_cfg.get("used"))
        fb_cap = _parse_money(fb_cfg.get("onDemandCap"))
        if fb_reset is not None and (fb_used is not None or fb_cap is not None):
            windows.append(
                QuotaWindow(
                    id="grok-monthly-cycle",
                    label="Monthly Billing Cycle",
                    used_percent=None,
                    remaining_percent=None,
                    used_amount=round(fb_used, 2) if fb_used is not None else None,
                    total_amount=round(fb_cap, 2) if fb_cap and fb_cap > 0 else None,
                    unit="USD",
                    resets_at=fb_reset,
                    window_seconds=MONTHLY_SECONDS,
                    note="Uncapped" if not (fb_cap and fb_cap > 0) else None,
                )
            )

    product_usage = cfg.get("productUsage")
    if isinstance(product_usage, list):
        parts = []
        for item in product_usage:
            if isinstance(item, dict) and item.get("product") is not None:
                p_pct = item.get("usagePercent")
                if isinstance(p_pct, (int, float)):
                    parts.append(f"{item['product']}: {p_pct:.1f}%")
        if parts:
            details.append(DetailItem(label="Product Breakdown", value=", ".join(parts)))

    prepaid = _parse_money(cfg.get("prepaidBalance"))
    if prepaid is not None:
        details.append(DetailItem(label="Prepaid Balance", value=f"${prepaid:.2f}"))

    add_limit = cfg.get("additionalUsageLimit")
    if isinstance(add_limit, dict) and add_limit.get("resetsAt"):
        spent = _parse_money(add_limit.get("spent"))
        add_reset = parse_timestamp_utc(add_limit.get("resetsAt"))
        state = str(add_limit.get("state") or "NONE").replace("STATE_", "")
        val = f"{state}" + (f" (${spent:.2f} spent)" if spent is not None else "")
        if add_reset:
            val += f" · resets {add_reset}"
        details.append(DetailItem(label="Additional Usage", value=val))

    tier = cfg.get("subscriptionTier")
    plan = str(tier).strip() if isinstance(tier, str) and tier.strip() else (
        "Unified Billing" if cfg.get("isUnifiedBillingUser") else "SuperGrok"
    )

    return ProviderStatus(
        id="grok",
        name="Grok (xAI)",
        status="ok" if windows else "partial",
        updated_at=ts,
        plan=plan,
        account=account_label,
        windows=windows,
        details=details,
        error=None if windows else "Grok billing response did not report usage percentage",
    )


def fetch_grok_usage() -> ProviderStatus:
    updated_at = utc_now_iso()
    auth_path = _grok_auth_path()
    if not auth_path.exists():
        return ProviderStatus(
            id="grok",
            name="Grok (xAI)",
            status="needs_auth",
            updated_at=updated_at,
            error="Not signed in to Grok — run `grok`",
        )
    try:
        raw = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return ProviderStatus(
            id="grok",
            name="Grok (xAI)",
            status="error",
            updated_at=updated_at,
            error=f"Unable to read Grok auth: {exc}",
        )
    if not isinstance(raw, dict):
        return ProviderStatus(
            id="grok",
            name="Grok (xAI)",
            status="error",
            updated_at=updated_at,
            error="Invalid Grok auth.json structure",
        )

    session, err = _select_grok_session(raw)
    if not session:
        return ProviderStatus(
            id="grok",
            name="Grok (xAI)",
            status="needs_auth",
            updated_at=updated_at,
            error=err,
        )

    account_label = str(session.get("email") or session.get("user_id") or "Grok account")
    base = (os.environ.get("GROK_CLI_CHAT_PROXY_BASE_URL") or DEFAULT_PROXY_BASE).strip().rstrip("/")
    headers = {
        "Authorization": f"Bearer {session['key']}",
        "X-XAI-Token-Auth": "xai-grok-cli",
        "Accept": "application/json",
    }
    if session.get("user_id"):
        headers["x-userid"] = str(session["user_id"])

    status_code, credits_data = http_json(f"{base}/billing?format=credits", headers=headers, timeout=10.0)
    if status_code in (401, 403):
        return ProviderStatus(
            id="grok",
            name="Grok (xAI)",
            status="needs_auth",
            updated_at=updated_at,
            account=account_label,
            error=f"Grok usage unauthorized (HTTP {status_code}) — run `grok` to refresh",
        )
    if status_code >= 400:
        return ProviderStatus(
            id="grok",
            name="Grok (xAI)",
            status="error",
            updated_at=updated_at,
            account=account_label,
            error=f"Grok billing failed (HTTP {status_code})",
        )

    fb_code, fb_data = http_json(f"{base}/billing", headers=headers, timeout=10.0)
    fallback_payload = fb_data if fb_code == 200 else None
    return parse_grok_billing(
        credits_data,
        fallback_payload,
        account_label=account_label,
        updated_at=updated_at,
    )

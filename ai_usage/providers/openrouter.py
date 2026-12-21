"""OpenRouter provider: account credit balance + per-key budget limits.

Uses the OpenRouter API with a key from $OPENROUTER_API_KEY or the
`openrouter/management-key` pass entry (falling back to
`openrouter/opencode`). A management key unlocks `/api/v1/credits`
(account-wide balance); plain inference keys only expose `/api/v1/auth/key`
(per-key usage, limit, and budgets).
"""

from __future__ import annotations

from typing import Any

from ..models import DetailItem, ProviderStatus, QuotaWindow
from ..utils import clamp_percent, http_json, parse_timestamp_utc, read_pass, read_secret, utc_now_iso

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
PASS_ENTRY_CANDIDATES = ("openrouter/management-key", "openrouter/opencode")


def get_api_key() -> str | None:
    key = read_secret("OPENROUTER_API_KEY", PASS_ENTRY_CANDIDATES[0])
    if key:
        return key
    for entry in PASS_ENTRY_CANDIDATES[1:]:
        key = read_pass(entry)
        if key:
            return key
    return None


def _auth_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def parse_credits(payload: dict[str, Any]) -> QuotaWindow | None:
    """Parse /api/v1/credits: account-wide purchased credits vs spend."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    total = data.get("total_credits")
    used = data.get("total_usage")
    if isinstance(total, bool) or not isinstance(total, (int, float)) or total <= 0:
        return None
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    used = max(0.0, float(used))
    used_pct = clamp_percent((used / float(total)) * 100.0)
    return QuotaWindow(
        id="openrouter-credits",
        label="Account Credits",
        used_percent=used_pct,
        remaining_percent=clamp_percent(100.0 - used_pct),
        used_amount=round(used, 2),
        total_amount=round(float(total), 2),
        unit="USD",
        note="Purchased credits. Balance does not refill.",
    )


def parse_key_info(payload: dict[str, Any]) -> tuple[QuotaWindow | None, list[DetailItem]]:
    """Parse /api/v1/auth/key: per-key usage against its spend limit."""
    if not isinstance(payload, dict):
        return None, []
    data = payload.get("data")
    if not isinstance(data, dict):
        return None, []

    details: list[DetailItem] = []
    label = data.get("label")
    if label:
        details.append(DetailItem(label="Key", value=str(label)))
    if data.get("is_management_key"):
        details.append(DetailItem(label="Key Type", value="Management key"))
    elif data.get("is_provisioning_key"):
        details.append(DetailItem(label="Key Type", value="Provisioning key"))
    if data.get("is_free_tier"):
        details.append(DetailItem(label="Tier", value="Free"))

    limit = data.get("limit")
    usage = data.get("usage")
    if isinstance(usage, (int, float)) and not isinstance(usage, bool):
        details.append(DetailItem(label="Key Spend", value=f"${float(usage):.2f}"))

    window: QuotaWindow | None = None
    if isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0:
        used = float(usage) if isinstance(usage, (int, float)) and not isinstance(usage, bool) else 0.0
        used_pct = clamp_percent((used / float(limit)) * 100.0)
        resets_at = parse_timestamp_utc(data.get("limit_reset")) or None
        if resets_at is None:
            budgets = data.get("budgets")
            if isinstance(budgets, list):
                for b in budgets:
                    if isinstance(b, dict) and b.get("resets_at"):
                        resets_at = parse_timestamp_utc(b["resets_at"])
                        if resets_at:
                            break
        window = QuotaWindow(
            id="openrouter-key-limit",
            label="Key Spend Limit",
            used_percent=used_pct,
            remaining_percent=clamp_percent(100.0 - used_pct),
            used_amount=round(used, 2),
            total_amount=round(float(limit), 2),
            unit="USD",
            resets_at=resets_at,
            note="Per-key spend limit set on the API key in use.",
        )
    return window, details


def fetch_openrouter_usage() -> ProviderStatus:
    api_key = get_api_key()
    if not api_key:
        return ProviderStatus(
            id="openrouter",
            name="OpenRouter",
            status="needs_auth",
            updated_at=utc_now_iso(),
            error="No OpenRouter API key found (set OPENROUTER_API_KEY or store pass entry openrouter/management-key)",
        )

    headers = _auth_headers(api_key)
    windows: list[QuotaWindow] = []
    details: list[DetailItem] = []
    errors: list[str] = []
    status = "ok"

    try:
        code, body = http_json(f"{OPENROUTER_BASE}/credits", headers=headers)
        if code == 200:
            win = parse_credits(body)
            if win is not None:
                windows.append(win)
        elif code == 403:
            status = "partial"
            details.append(
                DetailItem(label="Credits", value="Account balance needs a management key")
            )
        else:
            errors.append(f"credits HTTP {code}")
    except Exception as exc:
        errors.append(f"credits: {exc}")

    try:
        code, body = http_json(f"{OPENROUTER_BASE}/auth/key", headers=headers)
        if code == 200:
            key_win, key_details = parse_key_info(body)
            details.extend(key_details)
            if key_win is not None:
                windows.append(key_win)
        else:
            errors.append(f"key HTTP {code}")
    except Exception as exc:
        errors.append(f"key: {exc}")

    if not windows and errors:
        status = "error"
    elif not windows and status == "ok":
        status = "partial"

    return ProviderStatus(
        id="openrouter",
        name="OpenRouter",
        status=status,
        updated_at=utc_now_iso(),
        plan="API Credits",
        account="openrouter.ai",
        windows=windows,
        details=details,
        error="; ".join(errors) if errors and status == "error" else None,
    )

"""Tencent Cloud TokenHub Personal Token Plan fetcher (TC3-HMAC-SHA256)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from typing import Any

from ..models import DetailItem, ProviderStatus, QuotaWindow
from ..utils import clamp_percent, http_json, parse_timestamp_utc, read_secret, utc_now_iso

TENCENT_HOST = "tokenhub.intl.tencentcloudapi.com"
TENCENT_SERVICE = "tokenhub"
TENCENT_VERSION = "2026-03-22"
TENCENT_REGION = "ap-singapore"


def build_tc3_headers(
    *,
    secret_id: str,
    secret_key: str,
    action: str,
    payload: str,
    host: str = TENCENT_HOST,
    service: str = TENCENT_SERVICE,
    version: str = TENCENT_VERSION,
    region: str = TENCENT_REGION,
    timestamp: int | None = None,
) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    content_type = "application/json; charset=utf-8"
    canonical_headers = f"content-type:{content_type}\nhost:{host}\nx-tc-action:{action.lower()}\n"
    signed_headers = "content-type;host;x-tc-action"
    hashed_payload = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    canonical_request = (
        f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{hashed_payload}"
    )
    credential_scope = f"{date_str}/{service}/tc3_request"
    hashed_canonical = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = f"TC3-HMAC-SHA256\n{ts}\n{credential_scope}\n{hashed_canonical}"

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(("TC3" + secret_key).encode("utf-8"), date_str)
    k_service = _sign(k_date, service)
    k_signing = _sign(k_service, "tc3_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    return {
        "Authorization": f"TC3-HMAC-SHA256 Credential={secret_id}/{credential_scope}, SignedHeaders={signed_headers}, Signature={signature}",
        "Content-Type": content_type,
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(ts),
        "X-TC-Version": version,
        "X-TC-Region": region,
    }


def _to_float(val: Any) -> float | None:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val.strip())
        except ValueError:
            return None
    return None


def _fmt_tokens(count: Any) -> str:
    if not isinstance(count, (int, float)):
        return "0"
    n = float(count)
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(int(n))


def parse_tencent_package(
    body: dict[str, Any],
    *,
    updated_at: str | None = None,
) -> ProviderStatus:
    ts = updated_at or utc_now_iso()
    resp = body.get("Response")
    if not isinstance(resp, dict):
        return ProviderStatus(
            id="tencent",
            name="Tencent TokenHub",
            status="error",
            updated_at=ts,
            error="Unexpected Tencent API response",
        )
    if isinstance(resp.get("Error"), dict):
        err = resp["Error"]
        return ProviderStatus(
            id="tencent",
            name="Tencent TokenHub",
            status="error",
            updated_at=ts,
            error=f"{err.get('Code', 'Error')}: {err.get('Message', 'Unknown error')}",
        )

    pkg_status = str(resp.get("PackageStatus") or "UNKNOWN")
    if pkg_status == "UNPURCHASED":
        return ProviderStatus(
            id="tencent",
            name="Tencent TokenHub",
            status="unavailable",
            updated_at=ts,
            error="No personal TokenHub package purchased",
        )

    total_credits = _to_float(resp.get("CycleCredits")) or _to_float(resp.get("TotalCredits"))
    used_credits = _to_float(resp.get("TotalUsed"))
    used_pct: float | None = None
    rem_pct: float | None = None
    if total_credits and total_credits > 0 and used_credits is not None:
        used_pct = clamp_percent((used_credits / total_credits) * 100.0)
        rem_pct = clamp_percent(100.0 - used_pct)

    resets_at = parse_timestamp_utc(resp.get("ExpireTime")) or parse_timestamp_utc(resp.get("PeriodEndDate"))

    windows = [
        QuotaWindow(
            id="tencent-cycle-credits",
            label="Monthly Cycle Credits",
            used_percent=used_pct,
            remaining_percent=rem_pct,
            used_amount=round(used_credits, 2) if used_credits is not None else None,
            total_amount=round(total_credits, 2) if total_credits is not None else None,
            unit="credits",
            resets_at=resets_at,
            window_seconds=30 * 86400,
        )
    ]

    plan_key = str(resp.get("PrepayInquiryKey") or resp.get("ProductType") or "Personal Token Plan")
    auto_renew = "On" if resp.get("AutoRenewFlag") == 1 else "Off"
    details = [
        DetailItem(label="Package Status", value=f"{pkg_status} (Auto-Renew: {auto_renew})"),
        DetailItem(
            label="Token Volume",
            value=(
                f"In: {_fmt_tokens(resp.get('InputToken'))} · "
                f"Out: {_fmt_tokens(resp.get('OutputToken'))} · "
                f"Cache: {_fmt_tokens(resp.get('CacheToken'))}"
            ),
        ),
    ]
    if resp.get("StartTime") and resp.get("ExpireTime"):
        details.append(DetailItem(label="Billing Cycle", value=f"{resp['StartTime']} → {resp['ExpireTime']} UTC"))

    return ProviderStatus(
        id="tencent",
        name="Tencent TokenHub",
        status="ok" if pkg_status in ("ACTIVE", "USED_UP") else "partial",
        updated_at=ts,
        plan=plan_key,
        account=str(resp.get("ResourceId") or "ap-singapore"),
        windows=windows,
        details=details,
    )


def fetch_tencent_usage() -> ProviderStatus:
    updated_at = utc_now_iso()
    secret_id = read_secret("TENCENT_SECRET_ID", "tencent/secret-id")
    secret_key = read_secret("TENCENT_SECRET_KEY", "tencent/secret-key")
    if not secret_id or not secret_key:
        has_api_key = bool(read_secret("TENCENT_API_KEY", "tencent/api-key"))
        return ProviderStatus(
            id="tencent",
            name="Tencent TokenHub",
            status="needs_auth",
            updated_at=updated_at,
            details=[DetailItem(label="Inference Key", value="Configured" if has_api_key else "Missing")],
            error="Set TENCENT_SECRET_ID + TENCENT_SECRET_KEY or pass tencent/secret-id + tencent/secret-key",
        )

    payload = json.dumps({"ProductType": "personal"})
    headers = build_tc3_headers(
        secret_id=secret_id,
        secret_key=secret_key,
        action="DescribeTokenPlanPersonalPackage",
        payload=payload,
    )
    code, body = http_json(f"https://{TENCENT_HOST}", method="POST", headers=headers, data=payload.encode("utf-8"), timeout=10.0)
    if code >= 400 and "Response" not in body:
        return ProviderStatus(
            id="tencent",
            name="Tencent TokenHub",
            status="error",
            updated_at=updated_at,
            error=f"Tencent Cloud API failed (HTTP {code})",
        )
    return parse_tencent_package(body, updated_at=updated_at)

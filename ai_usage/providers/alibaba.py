"""Alibaba Cloud Model Studio Token Plan fetcher + built-in OAuth PKCE flow."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import http.server
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import ActionItem, DetailItem, ProviderStatus, QuotaWindow
from ..utils import (
    clamp_percent,
    config_dir,
    http_json,
    parse_timestamp_utc,
    read_secret,
    utc_now_iso,
    write_secret_json,
)

INTL_CLIENT_ID = "4102369295402391842"
ALIYUN_SCOPE = "openid /internal/bailian/cli"
INTL_AUTH_URL = "https://signin.alibabacloud.com/oauth2/v1/auth"
INTL_OAUTH_BASE = "https://oauth.alibabacloud.com"
INTL_MODELSTUDIO_HOST = "modelstudio.ap-southeast-1.aliyuncs.com"
INTL_CONSOLE_GATEWAY = "https://bailian-singapore-cs.alibabacloud.com"
INTL_GATEWAY_ACTION = "IntlBroadScopeAspnGateway"
INTL_REGION = "ap-southeast-1"
INTL_SITE = "international"

TOKEN_PLAN_USAGE_API = "zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/usage"
TOKEN_PLAN_ADDON_SUMMARY_API = "zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/addon/summary"
CODING_PLAN_USAGE_API = "zeldaEasy.broadscope-bailian.codingPlan.queryCodingPlanInstanceInfoV2"
LOGIN_INFO_API = "zeldaEasy.cornerstone-portal.cs-console.loginInfo"

WINDOW_FIELD_RE = re.compile(
    r"^per(\d+)(Hour|Day|Week|Month)(Percentage|ResetTime|UsedCredits|TotalCredits)$"
)
UNIT_SECONDS = {
    "Hour": 3600,
    "Day": 86400,
    "Week": 7 * 86400,
    "Month": 30 * 86400,
}

_OAUTH_LOCK = threading.Lock()
_PENDING_FLOW: dict[str, Any] | None = None


def oauth_store_path() -> Path:
    return config_dir() / "alibaba-oauth.json"


def _load_oauth_store() -> dict[str, Any] | None:
    path = oauth_store_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _save_oauth_store(data: dict[str, Any]) -> None:
    write_secret_json(oauth_store_path(), data)


def disconnect_alibaba_oauth() -> None:
    path = oauth_store_path()
    if path.exists():
        path.unlink()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def create_pkce_pair() -> tuple[str, str, str]:
    state = _b64url(secrets.token_bytes(32))
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return state, verifier, challenge


def build_authorization_url(redirect_uri: str, state: str, challenge: str) -> str:
    qs = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": INTL_CLIENT_ID,
            "scope": ALIYUN_SCOPE,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{INTL_AUTH_URL}?{qs}"


def _encode_rfc3986(value: str) -> str:
    return urllib.parse.quote(value, safe="-_.~")


def sign_acs3_request(
    *,
    access_key_id: str,
    access_key_secret: str,
    security_token: str | None,
    action: str,
    version: str,
    host: str,
    pathname: str,
    body: str = "",
    method: str = "POST",
    query_string: str = "",
    date_iso: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    dt_str = date_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig_nonce = nonce or str(uuid.uuid4())
    hashed_body = hashlib.sha256(body.encode("utf-8")).hexdigest()
    headers: dict[str, str] = {
        "host": host,
        "x-acs-action": action,
        "x-acs-version": version,
        "x-acs-date": dt_str,
        "x-acs-signature-nonce": sig_nonce,
        "x-acs-content-sha256": hashed_body,
        "content-type": "application/json",
    }
    if security_token:
        headers["x-acs-security-token"] = security_token

    signed_keys = sorted(k for k in headers if k == "host" or k == "content-type" or k.startswith("x-acs-"))
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
    signed_headers_str = ";".join(signed_keys)
    canonical_req = "\n".join(
        [method, pathname, query_string, canonical_headers, signed_headers_str, hashed_body]
    )
    hashed_canonical = hashlib.sha256(canonical_req.encode("utf-8")).hexdigest()
    string_to_sign = f"ACS3-HMAC-SHA256\n{hashed_canonical}"
    signature = hmac.new(
        access_key_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    headers["authorization"] = (
        f"ACS3-HMAC-SHA256 Credential={access_key_id},SignedHeaders={signed_headers_str},Signature={signature}"
    )
    return headers


def _post_form(url: str, form: dict[str, str]) -> dict[str, Any]:
    encoded = urllib.parse.urlencode(form).encode("utf-8")
    code, body = http_json(
        url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        data=encoded,
        timeout=15.0,
    )
    if code >= 400 or body.get("error"):
        msg = body.get("error_description") or body.get("Message") or body.get("error") or f"HTTP {code}"
        raise RuntimeError(f"Alibaba OAuth error: {msg}")
    return body


def _exchange_code_for_session(code: str, verifier: str, redirect_uri: str) -> dict[str, Any]:
    token_data = _post_form(
        f"{INTL_OAUTH_BASE}/v1/token",
        {
            "grant_type": "authorization_code",
            "client_id": INTL_CLIENT_ID,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    access_token = str(token_data.get("access_token") or "").strip()
    refresh_token = str(token_data.get("refresh_token") or "").strip()
    expires_in = float(token_data.get("expires_in") or 3600)
    if not access_token or not refresh_token:
        raise RuntimeError("Alibaba OAuth response missing access_token or refresh_token")

    store: dict[str, Any] = {
        "client_id": INTL_CLIENT_ID,
        "site": INTL_SITE,
        "region": INTL_REGION,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "access_token_expires_at": int(time.time() + expires_in),
        "updated_at": utc_now_iso(),
    }
    _refresh_cli_token_in_store(store)
    _save_oauth_store(store)
    return store


def _refresh_oauth_access_token(store: dict[str, Any]) -> dict[str, Any]:
    refresh_token = str(store.get("refresh_token") or "").strip()
    if not refresh_token:
        raise RuntimeError("Missing Alibaba refresh_token — please reconnect")
    token_data = _post_form(
        f"{INTL_OAUTH_BASE}/v1/token",
        {
            "grant_type": "refresh_token",
            "client_id": INTL_CLIENT_ID,
            "refresh_token": refresh_token,
        },
    )
    access_token = str(token_data.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError("Alibaba OAuth refresh returned no access_token")
    expires_in = float(token_data.get("expires_in") or 3600)
    store["access_token"] = access_token
    if token_data.get("refresh_token"):
        store["refresh_token"] = str(token_data["refresh_token"]).strip()
    store["access_token_expires_at"] = int(time.time() + expires_in)
    store["updated_at"] = utc_now_iso()
    return store


def _exchange_sts(access_token: str) -> dict[str, str]:
    code, data = http_json(
        f"{INTL_OAUTH_BASE}/v1/exchange",
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        timeout=15.0,
    )
    if code >= 400 or data.get("error"):
        msg = data.get("error_description") or data.get("Message") or data.get("error") or f"HTTP {code}"
        raise RuntimeError(f"Alibaba STS exchange failed: {msg}")
    ak = str(data.get("AccessKeyId") or data.get("accessKeyId") or "").strip()
    sk = str(data.get("AccessKeySecret") or data.get("accessKeySecret") or "").strip()
    st = str(data.get("SecurityToken") or data.get("securityToken") or "").strip()
    if not ak or not sk or not st:
        raise RuntimeError("Alibaba STS exchange did not return valid credentials")
    return {"access_key_id": ak, "access_key_secret": sk, "security_token": st}


def _generate_cli_access_token(sts: dict[str, str]) -> str:
    pathname = "/modelstudio/cli/generateAccessToken"
    headers = sign_acs3_request(
        access_key_id=sts["access_key_id"],
        access_key_secret=sts["access_key_secret"],
        security_token=sts["security_token"],
        action="GenerateCLIAccessToken",
        version="2026-02-10",
        host=INTL_MODELSTUDIO_HOST,
        pathname=pathname,
        body="",
        method="POST",
    )
    code, data = http_json(
        f"https://{INTL_MODELSTUDIO_HOST}{pathname}",
        method="POST",
        headers=headers,
        timeout=15.0,
    )
    if code >= 400 or data.get("Success") is False:
        msg = data.get("Message") or data.get("Code") or f"HTTP {code}"
        raise RuntimeError(f"GenerateCLIAccessToken failed: {msg}")
    token = str(data.get("cliAccessToken") or "").strip()
    if not token:
        raise RuntimeError("GenerateCLIAccessToken returned empty token")
    return token


def _refresh_cli_token_in_store(store: dict[str, Any]) -> str:
    exp = int(store.get("access_token_expires_at") or 0)
    if exp - int(time.time()) <= 300 or not store.get("access_token"):
        _refresh_oauth_access_token(store)
    try:
        sts = _exchange_sts(str(store["access_token"]))
    except RuntimeError:
        _refresh_oauth_access_token(store)
        sts = _exchange_sts(str(store["access_token"]))
    cli_token = _generate_cli_access_token(sts)
    store["cli_access_token"] = cli_token
    store["updated_at"] = utc_now_iso()

    # Best-effort account UID lookup
    try:
        login_res = _call_console_gateway(LOGIN_INFO_API, {}, cli_token)
        uid = _extract_account_id(login_res)
        if uid:
            store["account_id"] = uid
    except Exception:
        pass
    _save_oauth_store(store)
    return cli_token


def _extract_account_id(raw: dict[str, Any]) -> str | None:
    try:
        aliyun = raw["data"]["DataV2"]["data"]["data"]["aliyun"]
        uid = aliyun.get("parentUid") or aliyun.get("uid")
        return str(uid) if uid else None
    except (KeyError, TypeError):
        return None


def _call_console_gateway(api: str, data: dict[str, Any], cli_token: str) -> dict[str, Any]:
    params = json.dumps(
        {
            "Api": api,
            "V": "1.0",
            "Data": {
                **data,
                "cornerstoneParam": {
                    "protocol": "V2",
                    "console": "ONE_CONSOLE",
                    "productCode": "p_efm",
                    "switchUserType": 3,
                    "consoleSite": "BAILIAN_ALIYUN",
                },
            },
        }
    )
    body = urllib.parse.urlencode({"params": params, "region": INTL_REGION}).encode("utf-8")
    url = (
        f"{INTL_CONSOLE_GATEWAY}/cli/api.json"
        f"?action={INTL_GATEWAY_ACTION}&product=sfm_bailian&api={urllib.parse.quote(api, safe='')}"
    )
    code, resp = http_json(
        url,
        method="POST",
        headers={
            "Authorization": f"Bearer {cli_token}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "*/*",
        },
        data=body,
        timeout=15.0,
    )
    if code >= 400:
        raise RuntimeError(f"Console gateway HTTP {code}")
    return resp


def _is_not_logined(resp: dict[str, Any]) -> bool:
    outer = resp.get("data")
    if isinstance(outer, dict) and outer.get("success") is False:
        err_code = str(outer.get("errorCode") or "")
        if err_code == "NotLogined" or err_code.endswith(".NotLogined"):
            return True
    return False


def _unwrap_console_response(resp: dict[str, Any]) -> dict[str, Any]:
    """Unwrap nested Bailian console gateway response envelopes."""
    cur: Any = resp
    for path in (
        ("data", "DataV2", "data", "data"),
        ("data", "DataV2", "data"),
        ("data", "data"),
        ("data",),
    ):
        node = cur
        for key in path:
            if isinstance(node, dict) and key in node:
                node = node[key]
            else:
                node = None
                break
        if isinstance(node, dict):
            return node
    return resp if isinstance(resp, dict) else {}


def parse_token_plan_windows(payload: dict[str, Any]) -> list[QuotaWindow]:
    """Parse `per<N><Unit>Percentage`, `*UsedCredits`, `*TotalCredits`, and `*ResetTime` fields."""
    grouped: dict[str, dict[str, Any]] = {}
    for field, val in payload.items():
        match = WINDOW_FIELD_RE.match(field)
        if not match or not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        count_str, unit, kind = match.groups()
        key = f"per{count_str}{unit}"
        entry = grouped.setdefault(key, {"count": int(count_str), "unit": unit})
        entry[kind] = float(val)

    ordered = sorted(grouped.items(), key=lambda kv: kv[1]["count"] * UNIT_SECONDS.get(kv[1]["unit"], 1))
    windows: list[QuotaWindow] = []
    for key, info in ordered:
        used_credits = info.get("UsedCredits")
        total_credits = info.get("TotalCredits")
        raw_pct = info.get("Percentage")
        if raw_pct is None and used_credits is not None and total_credits and total_credits > 0:
            raw_pct = used_credits / total_credits
        if raw_pct is None:
            continue
        # bailian-cli stores percentage as ratio [0, 1] (or >1 if already percent).
        used_pct = clamp_percent(raw_pct * 100.0 if raw_pct <= 1.0 else raw_pct)
        rem_pct = clamp_percent(100.0 - used_pct)
        count = info["count"]
        unit = info["unit"]
        label = "Monthly Quota" if (count == 1 and unit == "Month") else f"{count}-{unit} Quota"
        has_credits = used_credits is not None and total_credits is not None and total_credits > 0
        windows.append(
            QuotaWindow(
                id=f"alibaba-{key}",
                label=label,
                used_percent=used_pct,
                remaining_percent=rem_pct,
                used_amount=round(used_credits, 2) if has_credits else None,
                total_amount=round(total_credits, 2) if has_credits else None,
                unit="credits" if has_credits else "%",
                resets_at=parse_timestamp_utc(info.get("ResetTime")),
                window_seconds=count * UNIT_SECONDS.get(unit, 3600),
            )
        )
    return windows


def parse_addon_summary(payload: dict[str, Any]) -> QuotaWindow | None:
    """Parse purchased usage-pack credits. These sit outside the monthly plan quota."""
    if not isinstance(payload, dict):
        return None
    remaining = payload.get("remainingCredits")
    total = payload.get("totalCredits")
    active = payload.get("activeCount")
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        return None
    if isinstance(total, bool) or not isinstance(total, (int, float)) or total <= 0:
        return None
    if isinstance(active, bool):
        active = None
    if isinstance(active, (int, float)) and active <= 0 and remaining <= 0:
        return None
    used = max(0.0, float(total) - float(remaining))
    used_pct = clamp_percent((used / float(total)) * 100.0)
    packs = int(active) if isinstance(active, (int, float)) else None
    if packs and packs > 0:
        noun = "pack" if packs == 1 else "packs"
        note = f"{packs} usage {noun}. Unused credits expire and do not refill."
    else:
        note = "Purchased usage packs. Unused credits expire and do not refill."
    return QuotaWindow(
        id="alibaba-extra-credits",
        label="Extra Credits",
        used_percent=used_pct,
        remaining_percent=clamp_percent(100.0 - used_pct),
        used_amount=round(used, 2),
        total_amount=round(float(total), 2),
        unit="credits",
        resets_at=parse_timestamp_utc(payload.get("nearestExpireTime")),
        note=note,
    )


def _fetch_addon_window(store: dict[str, Any]) -> QuotaWindow | None:
    try:
        raw = _query_with_auto_refresh(TOKEN_PLAN_ADDON_SUMMARY_API, {}, store)
        return parse_addon_summary(_unwrap_console_response(raw))
    except Exception:
        return None


def parse_coding_plan_windows(payload: dict[str, Any]) -> tuple[list[QuotaWindow], str | None]:
    instances = payload.get("codingPlanInstanceInfos")
    if not isinstance(instances, list):
        return [], None
    valid = next((i for i in instances if isinstance(i, dict) and i.get("status") == "VALID"), None)
    if not valid:
        return [], None
    quota_info = valid.get("codingPlanQuotaInfo")
    if not isinstance(quota_info, dict):
        return [], None

    mapping = [
        ("per5Hour", "5-Hour Quota", 5 * 3600),
        ("perWeek", "Weekly Quota", 7 * 86400),
        ("perBillMonth", "Monthly Quota", 30 * 86400),
    ]
    windows: list[QuotaWindow] = []
    for prefix, label, secs in mapping:
        used = quota_info.get(f"{prefix}UsedQuota")
        total = quota_info.get(f"{prefix}TotalQuota")
        reset = quota_info.get(f"{prefix}QuotaNextRefreshTime")
        if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
            used_pct = clamp_percent((float(used) / float(total)) * 100.0)
            windows.append(
                QuotaWindow(
                    id=f"alibaba-cp-{prefix}",
                    label=label,
                    used_percent=used_pct,
                    remaining_percent=clamp_percent(100.0 - used_pct),
                    used_amount=float(used),
                    total_amount=float(total),
                    unit="reqs",
                    resets_at=parse_timestamp_utc(reset),
                    window_seconds=secs,
                )
            )
    inst_type = valid.get("instanceType")
    return windows, str(inst_type) if isinstance(inst_type, str) and inst_type else None


def _probe_inference_key() -> DetailItem:
    key = read_secret("ALIBABA_API_KEY", "alibaba-cloud/api-key")
    if not key:
        return DetailItem(label="Inference API Key", value="Missing in ALIBABA_API_KEY or pass (alibaba-cloud/api-key)")
    code, body = http_json(
        "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1/models",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        timeout=8.0,
    )
    if code == 200:
        data = body.get("data") if isinstance(body, dict) else None
        count = len(data) if isinstance(data, list) else "?"
        return DetailItem(label="Inference API Key", value=f"Active (HTTP 200, {count} models on ap-southeast-1)")
    return DetailItem(label="Inference API Key", value=f"HTTP {code} on token-plan endpoint")


def _stop_pending_server(flow: dict[str, Any] | None) -> None:
    if not flow:
        return
    srv = flow.get("server")
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        flow["server"] = None


def start_alibaba_oauth(timeout_seconds: int = 900) -> dict[str, Any]:
    """Start a temporary loopback OAuth PKCE server and return the Alibaba Cloud login URL."""
    global _PENDING_FLOW
    with _OAUTH_LOCK:
        _stop_pending_server(_PENDING_FLOW)
        state, verifier, challenge = create_pkce_pair()

        class CallbackHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/oauth/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                if qs.get("state", [""])[0] != state:
                    self._send_html(400, "Invalid OAuth state. Please retry from the dashboard.")
                    return
                if "error" in qs:
                    err_desc = qs.get("error_description", qs["error"])[0]
                    with _OAUTH_LOCK:
                        if _PENDING_FLOW and _PENDING_FLOW.get("state") == state:
                            _PENDING_FLOW["status"] = "error"
                            _PENDING_FLOW["error"] = f"Authorization denied: {err_desc}"
                    self._send_html(400, f"Authorization denied: {html.escape(err_desc)}")
                    threading.Thread(target=_stop_pending_server, args=(_PENDING_FLOW,), daemon=True).start()
                    return
                code_val = qs.get("code", [""])[0].strip()
                if not code_val:
                    self._send_html(400, "Missing authorization code.")
                    return
                try:
                    store = _exchange_code_for_session(code_val, verifier, redirect_uri)
                    with _OAUTH_LOCK:
                        if _PENDING_FLOW and _PENDING_FLOW.get("state") == state:
                            _PENDING_FLOW["status"] = "connected"
                            _PENDING_FLOW["account_id"] = store.get("account_id")
                            _PENDING_FLOW["error"] = None
                    self._send_html(
                        200,
                        "Alibaba Cloud connected! You can close this tab and return to the AI Usage Dashboard.",
                    )
                except Exception as exc:
                    with _OAUTH_LOCK:
                        if _PENDING_FLOW and _PENDING_FLOW.get("state") == state:
                            _PENDING_FLOW["status"] = "error"
                            _PENDING_FLOW["error"] = str(exc)
                    self._send_html(500, f"Token exchange failed: {html.escape(str(exc))}")
                finally:
                    threading.Thread(target=_stop_pending_server, args=(_PENDING_FLOW,), daemon=True).start()

            def _send_html(self, status_code: int, message: str) -> None:
                body = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    "<title>Alibaba Cloud Auth</title>"
                    "<style>body{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;"
                    "display:grid;place-items:center;height:100vh;margin:0}"
                    ".card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:24px 28px;max-width:460px;text-align:center}"
                    "</style></head><body><div class='card'><h2>Alibaba Cloud OAuth</h2>"
                    f"<p>{message}</p></div></body></html>"
                ).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CallbackHandler)
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/oauth/callback"
        auth_url = build_authorization_url(redirect_uri, state, challenge)

        flow = {
            "status": "pending",
            "state": state,
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "auth_url": auth_url,
            "started_at": time.time(),
            "expires_at": time.time() + timeout_seconds,
            "server": server,
            "account_id": None,
            "error": None,
        }
        _PENDING_FLOW = flow

        threading.Thread(target=server.serve_forever, daemon=True).start()

        def _expire() -> None:
            time.sleep(timeout_seconds)
            with _OAUTH_LOCK:
                if _PENDING_FLOW is flow and flow["status"] == "pending":
                    flow["status"] = "expired"
                    flow["error"] = "OAuth login timed out"
                    _stop_pending_server(flow)

        threading.Thread(target=_expire, daemon=True).start()
        return {
            "status": "pending",
            "auth_url": auth_url,
            "redirect_uri": redirect_uri,
        }


def complete_alibaba_oauth_callback(callback_url: str) -> dict[str, Any]:
    """Complete a pending OAuth flow from a manually pasted callback URL."""
    global _PENDING_FLOW
    parsed = urllib.parse.urlparse(callback_url.strip())
    qs = urllib.parse.parse_qs(parsed.query)
    with _OAUTH_LOCK:
        flow = _PENDING_FLOW
        if not flow or flow.get("status") != "pending":
            raise RuntimeError("No pending Alibaba OAuth session — start login first")
        state = flow["state"]
        verifier = flow["verifier"]
        redirect_uri = flow["redirect_uri"]

    if qs.get("state", [""])[0] != state:
        raise RuntimeError("Callback URL state does not match active login attempt")
    if "error" in qs:
        raise RuntimeError(f"OAuth denied: {qs.get('error_description', qs['error'])[0]}")
    code_val = qs.get("code", [""])[0].strip()
    if not code_val:
        raise RuntimeError("Callback URL missing `code` parameter")

    store = _exchange_code_for_session(code_val, verifier, redirect_uri)
    with _OAUTH_LOCK:
        if _PENDING_FLOW is flow:
            flow["status"] = "connected"
            flow["account_id"] = store.get("account_id")
            _stop_pending_server(flow)
    return {"status": "connected", "account_id": store.get("account_id")}


def get_alibaba_oauth_status() -> dict[str, Any]:
    store = _load_oauth_store()
    with _OAUTH_LOCK:
        flow = _PENDING_FLOW
        pending_info = (
            {
                "flow_status": flow["status"],
                "auth_url": flow["auth_url"],
                "redirect_uri": flow["redirect_uri"],
                "flow_error": flow["error"],
            }
            if flow
            else {"flow_status": "idle", "auth_url": None, "redirect_uri": None, "flow_error": None}
        )
    return {
        "connected": bool(store and store.get("refresh_token")),
        "account_id": store.get("account_id") if store else None,
        **pending_info,
    }


def _query_with_auto_refresh(api: str, data: dict[str, Any], store: dict[str, Any]) -> dict[str, Any]:
    cli_token = str(store.get("cli_access_token") or "").strip()
    if not cli_token:
        cli_token = _refresh_cli_token_in_store(store)
    resp = _call_console_gateway(api, data, cli_token)
    if _is_not_logined(resp):
        cli_token = _refresh_cli_token_in_store(store)
        resp = _call_console_gateway(api, data, cli_token)
    return resp


def _fetch_via_bailian_cli() -> tuple[list[QuotaWindow], str] | None:
    """Fallback: read Alibaba Token/Coding Plan usage via installed `bl` (bailian-cli) if configured."""
    bl_bin = shutil.which("bl")
    if not bl_bin:
        return None

    site = os.environ.get("ALIBABA_CONSOLE_SITE", "international")
    region = os.environ.get("ALIBABA_CONSOLE_REGION", INTL_REGION)
    common_flags = ["--console-site", site, "--console-region", region, "--output", "json"]

    for subcmd, parser_kind, plan_label in (
        (["usage", "token-plan"], "token-plan", f"Token Plan ({region} via bl CLI)"),
        (["usage", "coding-plan"], "coding-plan", f"Coding Plan ({region} via bl CLI)"),
    ):
        try:
            proc = subprocess.run(
                [bl_bin, *subcmd, *common_flags],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0 or not proc.stdout.strip():
            continue
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        if parser_kind == "token-plan":
            windows = parse_token_plan_windows(payload)
            if windows:
                return windows, plan_label
        else:
            windows, inst = parse_coding_plan_windows(payload)
            if windows:
                return windows, f"Coding Plan ({inst} via bl CLI)" if inst else plan_label
    return None


def fetch_alibaba_usage() -> ProviderStatus:
    updated_at = utc_now_iso()
    api_detail = _probe_inference_key()
    store = _load_oauth_store()

    if not store or not store.get("refresh_token"):
        bl_result = _fetch_via_bailian_cli()
        if bl_result is not None:
            windows, plan_name = bl_result
            return ProviderStatus(
                id="alibaba",
                name="Alibaba Model Studio",
                status="ok",
                updated_at=updated_at,
                plan=plan_name,
                account="bailian-cli (`bl`)",
                windows=windows,
                details=[api_detail],
            )
        return ProviderStatus(
            id="alibaba",
            name="Alibaba Model Studio",
            status="needs_auth",
            updated_at=updated_at,
            plan="Token Plan (ap-southeast-1)",
            account="OAuth not connected",
            windows=[],
            details=[
                api_detail,
                DetailItem(
                    label="Quota Scope",
                    value="sk-sp- key only covers inference; connect Alibaba Cloud OAuth (or `bl auth login`) for Token Plan usage & resets",
                ),
            ],
            actions=[ActionItem(id="connect_alibaba", label="Connect Alibaba Cloud", kind="oauth")],
            error="Alibaba Cloud console OAuth not connected yet",
        )

    try:
        raw_tp = _query_with_auto_refresh(TOKEN_PLAN_USAGE_API, {}, store)
        if _is_not_logined(raw_tp):
            raise RuntimeError("Alibaba console session expired — reconnect Alibaba Cloud OAuth")
        unwrapped_tp = _unwrap_console_response(raw_tp)
        windows = parse_token_plan_windows(unwrapped_tp)
        plan_name = "Token Plan Personal (ap-southeast-1)"

        if not windows:
            raw_cp = _query_with_auto_refresh(
                CODING_PLAN_USAGE_API,
                {
                    "queryCodingPlanInstanceInfoRequest": {
                        "commodityCode": "sfm_codingplan_public_intl",
                        "onlyLatestOne": True,
                    }
                },
                store,
            )
            cp_windows, inst_type = parse_coding_plan_windows(_unwrap_console_response(raw_cp))
            if cp_windows:
                windows = cp_windows
                plan_name = f"Coding Plan ({inst_type})" if inst_type else "Coding Plan (ap-southeast-1)"

        addon_window = _fetch_addon_window(store)
        if addon_window is not None:
            windows.append(addon_window)

        details = [api_detail]
        if not windows:
            details.append(
                DetailItem(
                    label="Console Response",
                    value="Connected, but no active metered windows returned (plan may be unlimited or not yet issued)",
                )
            )
        return ProviderStatus(
            id="alibaba",
            name="Alibaba Model Studio",
            status="ok" if windows else "partial",
            updated_at=updated_at,
            plan=plan_name,
            account=str(store.get("account_id") or "alibabacloud.com (OAuth)"),
            windows=windows,
            details=details,
            actions=[ActionItem(id="disconnect_alibaba", label="Disconnect OAuth", kind="danger")],
        )
    except Exception as exc:
        return ProviderStatus(
            id="alibaba",
            name="Alibaba Model Studio",
            status="error",
            updated_at=updated_at,
            plan="Token Plan (ap-southeast-1)",
            account=str(store.get("account_id") or "alibabacloud.com"),
            details=[api_detail],
            actions=[ActionItem(id="connect_alibaba", label="Reconnect Alibaba Cloud", kind="oauth")],
            error=str(exc),
        )

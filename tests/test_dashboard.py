"""Unit tests for provider parsers, cryptographic signers, and dashboard API routes."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from ai_usage.providers.openrouter import (
    parse_credits,
    parse_key_info,
    parse_keys_list,
)

from ai_usage.providers.alibaba import (
    parse_addon_summary,
    build_authorization_url,
    create_pkce_pair,
    parse_coding_plan_windows,
    parse_token_plan_windows,
    sign_acs3_request,
)
from ai_usage.providers.anthropic import _format_plan_type, parse_anthropic_oauth_usage
from ai_usage.providers.google import _parse_agy_buckets, parse_agy_usage_stdout
from ai_usage.providers.grok import _select_grok_session, parse_grok_billing
from ai_usage.providers.tencent import build_tc3_headers, parse_tencent_package
from ai_usage.server import DashboardHandler, _to_codexbar_snapshot
from ai_usage.utils import parse_timestamp_utc, read_secret


class UtilsTests(unittest.TestCase):
    def test_parse_timestamps(self) -> None:
        self.assertEqual(parse_timestamp_utc("2026-12-20T00:20:00Z"), "2026-12-20T00:20:00Z")
        self.assertEqual(parse_timestamp_utc("2027-01-03 05:56:46"), "2027-01-03T05:56:46Z")
        self.assertEqual(parse_timestamp_utc(1797347400000), "2026-12-15T15:10:00Z")
        self.assertIsNone(parse_timestamp_utc(None))

    def test_read_secret_prefers_env(self) -> None:
        with patch.dict(os.environ, {"TEST_SECRET_VAR": "env-val"}):
            with patch("ai_usage.utils.read_pass") as mock_pass:
                self.assertEqual(read_secret("TEST_SECRET_VAR", "some/pass"), "env-val")
                mock_pass.assert_not_called()


class GoogleTests(unittest.TestCase):
    def test_parse_agy_usage_stdout(self) -> None:
        sample = (
            "debug line\n"
            + json.dumps(
                {
                    "status": "SUCCESS",
                    "command": {
                        "name": "usage",
                        "data": {
                            "groups": [
                                {
                                    "name": "Gemini Models",
                                    "description": "Models: Gemini 4",
                                    "buckets": [
                                        {
                                            "id": "gemini-weekly",
                                            "name": "Weekly Limit Remaining",
                                            "window": "weekly",
                                            "remaining_fraction": 0.75,
                                            "reset_time": "2026-12-20T00:20:00Z",
                                        },
                                        {
                                            "id": "gemini-5h",
                                            "name": "Five Hour Limit Remaining",
                                            "window": "5h",
                                            "remaining_fraction": 0.98,
                                            "reset_time": "2026-12-15T20:05:34Z",
                                        },
                                    ],
                                }
                            ]
                        },
                    },
                }
            )
        )
        data = parse_agy_usage_stdout(sample)
        self.assertIsNotNone(data)
        windows, details = _parse_agy_buckets(data)
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0].remaining_percent, 75.0)
        self.assertEqual(windows[0].used_percent, 25.0)
        self.assertEqual(windows[1].window_seconds, 18000)
        self.assertEqual(details[0].value, "Models: Gemini 4")


class GrokTests(unittest.TestCase):
    def test_parse_grok_billing(self) -> None:
        payload = {
            "config": {
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "start": "2026-12-10T19:33:00+00:00",
                    "end": "2026-12-17T19:33:00+00:00",
                },
                "creditUsagePercent": 38.0,
                "productUsage": [
                    {"product": "GrokBuild", "usagePercent": 33.0},
                    {"product": "Cursor", "usagePercent": 5.0},
                ],
                "isUnifiedBillingUser": True,
                "prepaidBalance": {"val": 0},
            }
        }
        fallback = {
            "config": {
                "monthlyLimit": {"val": 0},
                "used": {"val": 2},
                "onDemandCap": {"val": 0},
                "billingPeriodEnd": "2027-01-01T00:00:00+00:00",
            }
        }
        status = parse_grok_billing(payload, fallback, account_label="user@example.com")
        self.assertEqual(status.status, "ok")
        self.assertEqual(len(status.windows), 2)
        self.assertEqual(status.windows[0].used_percent, 38.0)
        self.assertEqual(status.windows[0].remaining_percent, 62.0)
        self.assertEqual(status.windows[0].resets_at, "2026-12-17T19:33:00Z")
        self.assertEqual(status.windows[1].label, "Monthly Billing Cycle")
        self.assertEqual(status.windows[1].used_amount, 2.0)
        self.assertEqual(status.windows[1].resets_at, "2027-01-01T00:00:00Z")
        self.assertEqual(status.windows[1].note, "Uncapped")
        self.assertIn("GrokBuild: 33.0%", status.details[0].value)

    def test_select_grok_session_skips_cursor(self) -> None:
        auth = {
            "cursor::session": {"key": "bad-tok"},
            "https://auth.x.ai::123": {"key": "good-tok", "expires_at": "2099-01-01T00:00:00Z"},
        }
        session, err = _select_grok_session(auth)
        self.assertIsNone(err)
        self.assertEqual(session["key"], "good-tok")


class TencentTests(unittest.TestCase):
    def test_tc3_signature_deterministic(self) -> None:
        headers = build_tc3_headers(
            secret_id="AKIDTEST",
            secret_key="SECRETKEYTEST",
            action="DescribeTokenPlanPersonalPackage",
            payload='{"ProductType":"personal"}',
            timestamp=1700000000,
        )
        self.assertEqual(headers["X-TC-Action"], "DescribeTokenPlanPersonalPackage")
        self.assertEqual(headers["X-TC-Region"], "ap-singapore")
        self.assertTrue(headers["Authorization"].startswith("TC3-HMAC-SHA256 Credential=AKIDTEST/2023-11-14/tokenhub/tc3_request"))

    def test_parse_tencent_package(self) -> None:
        body = {
            "Response": {
                "ProductType": "personal",
                "PackageStatus": "ACTIVE",
                "ResourceId": "pre-tp-sg-test",
                "TotalCredits": "7900",
                "TotalUsed": "4747.25",
                "CycleCredits": "7900",
                "StartTime": "2026-12-03 05:56:47",
                "ExpireTime": "2027-01-03 05:56:46",
                "AutoRenewFlag": 1,
                "PrepayInquiryKey": "sv_lmp_tokenplan_eh_pro",
                "InputToken": 30000000,
                "OutputToken": 5000000,
                "CacheToken": 720000000,
            }
        }
        status = parse_tencent_package(body)
        self.assertEqual(status.status, "ok")
        self.assertEqual(status.windows[0].used_amount, 4747.25)
        self.assertEqual(status.windows[0].total_amount, 7900.0)
        self.assertAlmostEqual(status.windows[0].used_percent, 60.09, places=2)
        self.assertEqual(status.windows[0].resets_at, "2027-01-03T05:56:46Z")


class AlibabaTests(unittest.TestCase):
    def test_pkce_and_auth_url(self) -> None:
        state, verifier, challenge = create_pkce_pair()
        self.assertTrue(len(state) > 20)
        self.assertTrue(len(verifier) > 20)
        url = build_authorization_url("http://127.0.0.1:9999/oauth/callback", state, challenge)
        self.assertIn("signin.alibabacloud.com/oauth2/v1/auth", url)
        self.assertIn("code_challenge_method=S256", url)

    def test_acs3_signature_headers(self) -> None:
        headers = sign_acs3_request(
            access_key_id="STS.TESTID",
            access_key_secret="TESTSECRET",
            security_token="SECTOK",
            action="GenerateCLIAccessToken",
            version="2026-02-10",
            host="modelstudio.ap-southeast-1.aliyuncs.com",
            pathname="/modelstudio/cli/generateAccessToken",
            date_iso="2026-12-15T15:00:00Z",
            nonce="nonce-123",
        )
        self.assertEqual(headers["x-acs-security-token"], "SECTOK")
        self.assertTrue(headers["authorization"].startswith("ACS3-HMAC-SHA256 Credential=STS.TESTID"))

    def test_parse_token_plan_and_coding_plan(self) -> None:
        tp = parse_token_plan_windows(
            {
                "per5HourPercentage": 0.25,
                "per5HourResetTime": 1797360000000,
                "per1MonthPercentage": 0.40,
                "per1MonthUsedCredits": 80000.0,
                "per1MonthTotalCredits": 200000.0,
                "per1MonthResetTime": 1798761600000,
            }
        )
        self.assertEqual([w.label for w in tp], ["5-Hour Quota", "Monthly Quota"])
        self.assertEqual(tp[0].used_percent, 25.0)
        self.assertIsNone(tp[0].total_amount)
        self.assertEqual(tp[1].used_percent, 40.0)
        self.assertEqual(tp[1].used_amount, 80000.0)
        self.assertEqual(tp[1].total_amount, 200000.0)
        self.assertEqual(tp[1].unit, "credits")

        cp, inst = parse_coding_plan_windows(
            {
                "codingPlanInstanceInfos": [
                    {
                        "status": "VALID",
                        "instanceType": "Pro",
                        "codingPlanQuotaInfo": {
                            "per5HourUsedQuota": 10,
                            "per5HourTotalQuota": 100,
                            "per5HourQuotaNextRefreshTime": 1797360000000,
                        },
                    }
                ]
            }
        )
        self.assertEqual(inst, "Pro")
        self.assertEqual(len(cp), 1)
        self.assertEqual(cp[0].used_percent, 10.0)

    def test_parse_addon_summary(self) -> None:
        win = parse_addon_summary(
            {
                "remainingCredits": 40000.0,
                "activeCount": 2,
                "totalCredits": 40000.0,
                "nearestExpireTime": 1800115200000,
            }
        )
        self.assertIsNotNone(win)
        assert win is not None
        self.assertEqual(win.id, "alibaba-extra-credits")
        self.assertEqual(win.label, "Extra Credits")
        self.assertEqual(win.used_amount, 0.0)
        self.assertEqual(win.total_amount, 40000.0)
        self.assertEqual(win.used_percent, 0.0)
        self.assertEqual(win.remaining_percent, 100.0)
        self.assertEqual(win.resets_at, parse_timestamp_utc(1800115200000))
        self.assertIn("2 usage packs", win.note or "")
        self.assertIsNone(parse_addon_summary({}))
        self.assertIsNone(
            parse_addon_summary({"remainingCredits": 0, "totalCredits": 0, "activeCount": 0})
        )


class OpenRouterTests(unittest.TestCase):
    def test_parse_credits(self) -> None:
        win = parse_credits({"data": {"total_credits": 294, "total_usage": 290.252934235}})
        self.assertIsNotNone(win)
        assert win is not None
        self.assertEqual(win.id, "openrouter-credits")
        self.assertEqual(win.total_amount, 294.0)
        self.assertEqual(win.used_amount, 290.25)
        self.assertEqual(win.used_percent, 98.73)
        self.assertEqual(win.unit, "USD")
        self.assertIsNone(win.resets_at)
        self.assertIsNone(parse_credits({}))
        self.assertIsNone(parse_credits({"data": {"total_credits": 0, "total_usage": 0}}))
        self.assertIsNone(parse_credits({"error": {"code": 403}}))

    def test_parse_key_info_with_limit(self) -> None:
        win, details = parse_key_info(
            {
                "data": {
                    "label": "sk-or-v1-abc...def",
                    "limit": 10,
                    "usage": 10.003,
                    "is_free_tier": False,
                }
            }
        )
        self.assertIsNotNone(win)
        assert win is not None
        self.assertEqual(win.id, "openrouter-key-limit")
        self.assertEqual(win.total_amount, 10.0)
        self.assertEqual(win.used_amount, 10.0)
        self.assertEqual(win.used_percent, 100.0)
        labels = {d.label for d in details}
        self.assertIn("Key", labels)
        self.assertIn("Key Spend", labels)

    def test_parse_key_info_management_key(self) -> None:
        win, details = parse_key_info(
            {"data": {"label": "mgmt", "is_management_key": True, "limit": None, "usage": 0}}
        )
        self.assertIsNone(win)
        self.assertIn("Key Type", {d.label for d in details})
        self.assertEqual([d.value for d in details if d.label == "Key Type"], ["Management key"])


    def test_parse_keys_list(self) -> None:
        wins = parse_keys_list(
            {
                "data": [
                    {"name": "opencode", "usage": 10.003, "limit": 10, "limit_reset": None, "disabled": False},
                    {"name": "cerebex", "usage": 17.17, "limit": 5, "disabled": False},
                    {"name": "tempkey", "usage": 4.6, "limit": 25, "disabled": True},
                    {"name": "unlimited", "usage": 1.25, "limit": None, "disabled": False},
                ]
            }
        )
        self.assertEqual(len(wins), 4)
        # sorted by utilization desc; opencode and cerebex both clamp to 100 (tie keeps input order)
        self.assertEqual([w.id for w in wins[:2]], ["openrouter-key-opencode", "openrouter-key-cerebex"])
        self.assertEqual(wins[1].used_percent, 100.0)
        self.assertIn("OVER LIMIT", wins[1].note or "")
        self.assertIn("OVER LIMIT", wins[0].note or "")  # 10.003 > 10
        by_id = {w.id: w for w in wins}
        self.assertIn("[disabled]", by_id["openrouter-key-tempkey"].note or "")
        self.assertIsNone(by_id["openrouter-key-unlimited"].total_amount)
        self.assertIsNone(by_id["openrouter-key-unlimited"].used_percent)
        self.assertEqual(by_id["openrouter-key-unlimited"].used_amount, 1.25)
        self.assertEqual(parse_keys_list({}), [])
        self.assertEqual(parse_keys_list({"data": "nope"}), [])


class AnthropicTests(unittest.TestCase):
    def test_format_plan_type(self) -> None:
        self.assertEqual(_format_plan_type("max", "default_claude_max_20x"), "Claude Max (20x)")
        self.assertEqual(_format_plan_type("pro", None), "Claude Pro")
        self.assertIsNone(_format_plan_type(None, None))

    def test_parse_anthropic_oauth_usage(self) -> None:
        payload = {
            "five_hour": {"utilization": 22.5, "resets_at": "2026-12-15T19:00:00Z"},
            "seven_day": {"utilization": 41.0, "resets_at": "2026-12-20T00:00:00Z"},
            "limits": [
                {
                    "kind": "weekly_scoped",
                    "percent": 15.0,
                    "resets_at": "2026-12-20T00:00:00Z",
                    "scope": {"model": {"display_name": "Sonnet"}},
                }
            ],
            "spend": {
                "used": {"amount_minor": 1250, "currency": "USD", "exponent": 2},
                "limit": {"amount_minor": 5000, "currency": "USD", "exponent": 2},
                "percent": 25.0,
            },
        }
        status = parse_anthropic_oauth_usage(payload, plan_label="Claude Max (20x)")
        self.assertEqual(status.status, "ok")
        self.assertEqual(status.plan, "Claude Max (20x)")
        self.assertEqual(
            [w.label for w in status.windows],
            ["5-Hour Session", "Weekly Limit", "Weekly (Sonnet)", "Monthly Spend Limit"],
        )
        self.assertEqual(status.windows[0].used_percent, 22.5)
        self.assertEqual(status.windows[1].remaining_percent, 59.0)
        self.assertEqual(status.windows[3].used_percent, 25.0)
        self.assertEqual(status.windows[3].used_amount, 12.50)
        self.assertEqual(status.windows[3].total_amount, 50.00)
        self.assertEqual(status.details[0].label, "Extra Usage")
        self.assertIn("12.50 / 50.00 USD", status.details[0].value)

    def test_parse_anthropic_enterprise_spend_only(self) -> None:
        payload = {
            "extra_usage": {
                "is_enabled": True,
                "monthly_limit": 10000,
                "used_credits": 3000,
                "currency": "USD",
                "decimal_places": 2,
            }
        }
        status = parse_anthropic_oauth_usage(payload)
        self.assertEqual(status.status, "ok")
        self.assertEqual(len(status.windows), 1)
        self.assertEqual(status.windows[0].used_percent, 30.0)
        self.assertEqual(status.windows[0].used_amount, 30.0)
        self.assertEqual(status.windows[0].total_amount, 100.0)


class ServerAndCodexBarTests(unittest.TestCase):
    def test_codexbar_snapshot_conversion(self) -> None:
        snap = _to_codexbar_snapshot(
            {
                "name": "Tencent TokenHub",
                "status": "ok",
                "plan": "sv_lmp_tokenplan_eh_pro",
                "account": "pkg-123",
                "windows": [
                    {
                        "used_percent": 60.1,
                        "resets_at": "2027-01-03T05:56:46Z",
                        "window_seconds": 2592000,
                        "used_amount": 4747.25,
                        "total_amount": 7900,
                        "unit": "credits",
                    }
                ],
                "details": [{"label": "Package Status", "value": "ACTIVE"}],
            }
        )
        self.assertEqual(snap["primary"]["usedPercent"], 60.1)
        self.assertEqual(snap["primary"]["windowMinutes"], 43200)
        self.assertEqual(snap["accountEmail"], "pkg-123")

    def test_http_health_and_codexbar_route(self) -> None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), DashboardHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                self.assertEqual(json.loads(r.read().decode()), {"ok": True})
            with patch(
                "ai_usage.server.fetch_tencent_usage",
                return_value=parse_tencent_package(
                    {
                        "Response": {
                            "PackageStatus": "ACTIVE",
                            "TotalCredits": "100",
                            "TotalUsed": "25",
                            "ExpireTime": "2027-01-03 05:56:46",
                        }
                    }
                ),
            ):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/codexbar/tencent", timeout=5) as r:
                    data = json.loads(r.read().decode())
                    self.assertEqual(data["primary"]["usedPercent"], 25.0)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                html_body = r.read().decode()
                self.assertIn("summaryDotColor", html_body)
                self.assertIn("reorderProviderIds", html_body)
        finally:
            srv.shutdown()
            srv.server_close()

    def _extract_dashboard_js_helpers(self) -> str:
        with open(
            os.path.join(os.path.dirname(__file__), "..", "static", "index.html"),
            encoding="utf-8",
        ) as f:
            html_body = f.read()
        match = re.search(r"<script>([\s\S]*?)</script>", html_body)
        self.assertIsNotNone(match)
        script = match.group(1)
        return script[script.index("const ORDER_STORAGE_KEY") : script.index("function renderWindow")]

    def test_summary_traffic_light_colors(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not installed")

        fn_block = self._extract_dashboard_js_helpers()

        js_harness = f"""
let capturedHtml = "";
const document = {{ getElementById: () => ({{ set innerHTML(v) {{ capturedHtml = v; }} }}) }};
const window = {{ localStorage: {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }} }};
{fn_block}
renderSummary([
  {{ id: "alibaba", name: "Alibaba Model Studio", status: "ok", windows: [{{ used_percent: 100.0, resets_at: "2027-01-11T16:00:00Z" }}] }},
  {{ id: "tencent", name: "Tencent TokenHub", status: "ok", windows: [{{ used_percent: 60.21, resets_at: "2027-01-03T05:56:46Z" }}] }},
  {{ id: "google", name: "Google", status: "ok", windows: [{{ used_percent: 36.7 }}, {{ used_percent: 47.23 }}] }},
  {{ id: "anthropic", name: "Anthropic (Claude)", status: "ok", windows: [{{ used_percent: 0.0 }}] }},
  {{ id: "partial_no_win", name: "Partial", status: "partial", windows: [] }},
  {{ id: "auth_err", name: "Auth", status: "needs_auth", windows: [] }},
  {{ id: "broken", name: "Broken", status: "error", windows: [] }},
]);
process.stdout.write(JSON.stringify({{
  html: capturedHtml,
  errDot: summaryDotColor({{ status: "error" }}, 0),
  unavailDot: summaryDotColor({{ status: "unavailable" }}, 0),
  under33: barColor(67.1),
  at33: barColor(67.0),
  under66: barColor(34.1),
  above66: barColor(33.9),
}}));
"""
        proc = subprocess.run([node, "-e", js_harness], capture_output=True, text=True, check=True)
        result = json.loads(proc.stdout)
        pills = re.findall(
            r'<span class="dot" style="background:([^"]+)"></span>\s*<span class="summary-name">([^<]+)</span>',
            result["html"],
        )
        self.assertEqual(
            pills,
            [
                ("var(--danger)", "Alibaba Model Studio"),
                ("var(--warn)", "Tencent TokenHub"),
                ("var(--warn)", "Google"),
                ("var(--ok)", "Anthropic (Claude)"),
                ("var(--info)", "Partial"),
                ("var(--warn)", "Auth"),
                ("var(--danger)", "Broken"),
            ],
        )
        self.assertEqual(result["errDot"], "var(--danger)")
        self.assertEqual(result["unavailDot"], "var(--danger)")
        self.assertEqual(result["under33"], "var(--danger)")
        self.assertEqual(result["at33"], "var(--warn)")
        self.assertEqual(result["under66"], "var(--warn)")
        self.assertEqual(result["above66"], "var(--ok)")

    def test_provider_reorder_helpers(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not installed")

        fn_block = self._extract_dashboard_js_helpers()

        js_harness = f"""
const store = new Map();
const document = {{ getElementById: () => ({{ set innerHTML(v) {{}} }}) }};
const window = {{
  localStorage: {{
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  }},
}};
{fn_block}
const base = [
  {{ id: "alibaba" }},
  {{ id: "tencent" }},
  {{ id: "google" }},
  {{ id: "grok" }},
  {{ id: "anthropic" }},
];
const movedDown = reorderProviderIds(base.map((p) => p.id), "alibaba", "anthropic");
const movedUp = reorderProviderIds(movedDown, "anthropic", "tencent");
const stepped = stepProviderOrder(movedUp, "grok", -1);
const steppedFirstBoundary = stepProviderOrder(stepped, "anthropic", -1);
const steppedLastBoundary = stepProviderOrder(stepped, "alibaba", 1);
saveOrder(stepped);
const withNewProvider = getOrderedProviders([...base, {{ id: "openai" }}]);
clearSavedOrder();
const afterClear = getOrderedProviders(base);
process.stdout.write(JSON.stringify({{
  movedDown,
  movedUp,
  stepped,
  steppedFirstBoundary,
  steppedLastBoundary,
  withNewProvider: withNewProvider.map((p) => p.id),
  afterClear: afterClear.map((p) => p.id),
}}));
"""
        proc = subprocess.run([node, "-e", js_harness], capture_output=True, text=True, check=True)
        result = json.loads(proc.stdout)
        self.assertEqual(result["movedDown"], ["tencent", "google", "grok", "anthropic", "alibaba"])
        self.assertEqual(result["movedUp"], ["anthropic", "tencent", "google", "grok", "alibaba"])
        self.assertEqual(result["stepped"], ["anthropic", "tencent", "grok", "google", "alibaba"])
        self.assertEqual(result["steppedFirstBoundary"], result["stepped"])
        self.assertEqual(result["steppedLastBoundary"], result["stepped"])
        self.assertEqual(
            result["withNewProvider"],
            ["anthropic", "tencent", "grok", "google", "alibaba", "openai"],
        )
        self.assertEqual(result["afterClear"], ["alibaba", "tencent", "google", "grok", "anthropic"])


if __name__ == "__main__":
    unittest.main()

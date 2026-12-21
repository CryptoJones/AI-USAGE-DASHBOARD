"""CLI entry point for AI Usage & Resets."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import webbrowser
from datetime import datetime
from typing import Any

from .providers import fetch_all_usage
from .providers.alibaba import (
    complete_alibaba_oauth_callback,
    disconnect_alibaba_oauth,
    get_alibaba_oauth_status,
    start_alibaba_oauth,
)
from .server import run_server
from .utils import format_countdown

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def _bar(used_pct: float | None, width: int = 22) -> str:
    if used_pct is None:
        return "[" + "-" * width + "]"
    clamped = min(100.0, max(0.0, used_pct))
    filled = int(round((clamped / 100.0) * width))
    fill_char = "█"
    empty_char = "░"
    raw = fill_char * filled + empty_char * (width - filled)
    rem = 100.0 - clamped
    color = "31" if rem < 33 else ("33" if rem < 66 else "32")
    return f"[{_c(color, raw)}]"


def _fmt_local(iso_ts: str | None) -> str:
    if not iso_ts:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%a %b %d %H:%M")
    except ValueError:
        return iso_ts


def render_table(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(_c("1;36", "AI Usage & Resets") + f"  (updated {_fmt_local(payload.get('generated_at'))})")
    lines.append("=" * 78)

    for p in payload.get("providers", []):
        status = str(p.get("status") or "unknown")
        badge_color = {
            "ok": "32",
            "partial": "36",
            "needs_auth": "33",
            "unavailable": "31",
            "error": "31",
        }.get(status, "37")
        badge = _c(badge_color, f"[{status.upper()}]")
        plan = f" · {p['plan']}" if p.get("plan") else ""
        lines.append(f"{_c('1', p['name'])} {badge}{plan}")

        for w in p.get("windows", []):
            used = w.get("used_percent")
            rem = w.get("remaining_percent")
            if used is not None and rem is not None:
                pct_str = f"{used:5.1f}% used ({rem:5.1f}% left)"
            elif w.get("note"):
                pct_str = str(w["note"])
            else:
                pct_str = "—"
            amt = ""
            if w.get("used_amount") is not None and w.get("total_amount") is not None:
                amt = f"  [{w['used_amount']:g}/{w['total_amount']:g} {w.get('unit', '')}]"
            elif w.get("used_amount") is not None:
                amt = f"  [{w['used_amount']:g} {w.get('unit', '')} spent]".replace("  [", " [")
            reset_str = ""
            if w.get("resets_at"):
                when = "expires in" if w.get("id") == "alibaba-extra-credits" else "resets in"
                reset_str = f"  {when} {_c('1', format_countdown(w['resets_at']))} ({_fmt_local(w['resets_at'])})"
            lines.append(f"  {w['label']:<28} {_bar(used)} {pct_str}{amt}")
            if reset_str:
                lines.append(f"  {'':<28}{reset_str}")

        if p.get("error"):
            lines.append(f"  {_c('33' if status == 'needs_auth' else '31', 'Note: ' + p['error'])}")

        for d in p.get("details", []):
            lines.append(f"  {_c('2', d['label'] + ':')} {d['value']}")

        lines.append("-" * 78)
    return "\n".join(lines)


def _cmd_status(args: argparse.Namespace) -> int:
    if args.watch and args.watch > 0:
        try:
            while True:
                payload = fetch_all_usage(refresh=True)
                if args.json:
                    print(json.dumps(payload, indent=2), flush=True)
                else:
                    if sys.stdout.isatty():
                        sys.stdout.write("\033[2J\033[H")
                    print(render_table(payload), flush=True)
                time.sleep(args.watch)
        except KeyboardInterrupt:
            return 0

    payload = fetch_all_usage(refresh=True)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(render_table(payload))
    return 0


def _cmd_login(args: argparse.Namespace) -> int:
    if args.provider != "alibaba":
        print(f"Unsupported login provider: {args.provider}", file=sys.stderr)
        return 2

    flow = start_alibaba_oauth()
    print("Open this URL in your browser to connect Alibaba Cloud Model Studio:\n")
    print(flow["auth_url"])
    print()

    if not args.no_browser:
        try:
            webbrowser.open(flow["auth_url"], new=2)
        except Exception:
            pass
        print("Waiting for OAuth callback on", flow["redirect_uri"], "(Ctrl+C to cancel)...")
        try:
            while True:
                st = get_alibaba_oauth_status()
                if st.get("connected") or st.get("flow_status") == "connected":
                    print(f"Alibaba Cloud connected (account: {st.get('account_id') or 'ok'}).")
                    return 0
                if st.get("flow_status") in ("error", "expired"):
                    print(f"Login failed: {st.get('flow_error')}", file=sys.stderr)
                    return 1
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\nCancelled.", file=sys.stderr)
            return 130
    else:
        cb = input("Paste the full callback URL after authorizing: ").strip()
        try:
            res = complete_alibaba_oauth_callback(cb)
            print(f"Alibaba Cloud connected (account: {res.get('account_id') or 'ok'}).")
            return 0
        except Exception as exc:
            print(f"Login failed: {exc}", file=sys.stderr)
            return 1


def _cmd_logout(args: argparse.Namespace) -> int:
    if args.provider != "alibaba":
        print(f"Unsupported logout provider: {args.provider}", file=sys.stderr)
        return 2
    disconnect_alibaba_oauth()
    print("Disconnected Alibaba Cloud OAuth.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai-usage",
        description="Monitor Alibaba, Tencent, Google, Grok, and Anthropic AI usage & resets.",
    )
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="Show current usage & reset countdowns (default)")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.add_argument("--watch", type=int, nargs="?", const=60, default=0, help="Refresh every N seconds")

    p_serve = sub.add_parser("serve", help="Run the web dashboard HTTP server")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=2828)

    p_login = sub.add_parser("login", help="Authenticate a provider (alibaba)")
    p_login.add_argument("provider", choices=["alibaba"])
    p_login.add_argument("--no-browser", action="store_true", help="Print URL and prompt for callback URL")

    p_logout = sub.add_parser("logout", help="Disconnect stored OAuth credentials (alibaba)")
    p_logout.add_argument("provider", choices=["alibaba"])

    p_open = sub.add_parser("open", help="Open the local web dashboard in your browser")
    p_open.add_argument("--url", default="http://127.0.0.1:2828")

    # Allow top-level --json / --watch shorthand
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--watch", type=int, nargs="?", const=60, default=0, help="Refresh every N seconds")

    args = parser.parse_args(argv)
    if args.command in (None, "status"):
        return _cmd_status(args)
    if args.command == "serve":
        run_server(host=args.host, port=args.port)
        return 0
    if args.command == "login":
        return _cmd_login(args)
    if args.command == "logout":
        return _cmd_logout(args)
    if args.command == "open":
        webbrowser.open(args.url, new=2)
        print(f"Opened {args.url}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

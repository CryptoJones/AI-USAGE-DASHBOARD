# AI Usage Dashboard

A lightweight, zero-dependency Python web dashboard and CLI (`ai-usage`) for monitoring quotas, credit usage, and reset countdowns across **Alibaba**, **Tencent**, **Google**, **Grok**, and **Anthropic** — plus a drop-in **CodexBar** plugin bridge for Tencent TokenHub.

## Providers Supported

| Provider | What It Tracks | Auth Source |
| --- | --- | --- |
| **Alibaba Model Studio** | Token Plan / Coding Plan windows (`5h`, `1w`, `1m`) & resets + `sk-sp-` inference key check | Built-in Alibaba Cloud OAuth PKCE (`signin.alibabacloud.com`), `bl` (`bailian-cli`) auto-fallback, or `ALIBABA_API_KEY` / `pass alibaba-cloud/api-key` |
| **Tencent TokenHub** | Personal Token Plan credits used/remaining, cycle reset, and input/output/cache token totals (`DescribeTokenPlanPersonalPackage`) | `TENCENT_SECRET_ID` + `TENCENT_SECRET_KEY` (or `pass tencent/secret-id` + `tencent/secret-key`) |
| **Google** | Antigravity (`agy -p /usage`) 5-hour & weekly pools + resets, alongside Gemini API key health | Signed-in `agy` CLI + `GEMINI_API_KEY` (or `pass google/gemini-api-key`) |
| **Grok (xAI)** | SuperGrok / Unified Billing credit %, `GrokBuild` vs `Cursor` breakdown, and weekly reset | `~/.grok/auth.json` (`GROK_HOME` supported) |
| **Anthropic (Claude)** | 5-hour session, weekly, model-scoped weekly, and extra-usage/spend limits + API key health | `~/.claude/.credentials.json` (`CLAUDE_CONFIG_DIR` supported) + optional `ANTHROPIC_API_KEY` / `pass anthropic/api-key` / `claude/api-key` |

## Quick Start

```sh
git clone --depth 1 --single-branch https://github.com/CryptoJones/AI-USAGE-DASHBOARD.git
cd AI-USAGE-DASHBOARD

# Install CLI (or run directly with python3 -m ai_usage.cli)
pip install -e .

# Terminal view
ai-usage
ai-usage --json
ai-usage --watch 60

# Start the web dashboard (listens on 0.0.0.0:2828; open http://127.0.0.1:2828)
ai-usage serve
```

## Alibaba Cloud OAuth Setup

Alibaba's `sk-sp-` inference API key only authorizes model inference; Token Plan usage and reset windows come from the Alibaba Cloud console gateway.

- **Web UI**: Click **Connect Alibaba Cloud** on the Alibaba card to sign in via browser OAuth PKCE (tokens stored locally at `~/.config/ai-usage-dashboard/alibaba-oauth.json` with `0600` permissions and auto-refreshed).
- **CLI**: Run `ai-usage login alibaba` (or `--no-browser` for headless/SSH machines).
- **Bailian CLI (`bl`)**: If you already use [`bailian-cli`](https://github.com/modelstudioai/cli) (`bl auth login`), `ai-usage` detects it automatically when OAuth is not separately connected.

## Credentials

Every key lookup checks environment variables first and falls back to `pass` (`password-store`):

| Provider | Env Vars | `pass` Entries |
| --- | --- | --- |
| Tencent | `TENCENT_SECRET_ID`, `TENCENT_SECRET_KEY` | `tencent/secret-id`, `tencent/secret-key` |
| Alibaba (optional key check) | `ALIBABA_API_KEY` | `alibaba-cloud/api-key` |
| Google Gemini API (optional check) | `GEMINI_API_KEY` | `google/gemini-api-key` |
| Anthropic API (optional check) | `ANTHROPIC_API_KEY` | `anthropic/api-key` or `claude/api-key` |

Google Antigravity uses the `agy` CLI session directly, Grok reads `~/.grok/auth.json`, and Anthropic Claude OAuth reads `~/.claude/.credentials.json`.

## CodexBar Integration (Tencent TokenHub Plugin)

[`steipete/CodexBar`](https://github.com/steipete/CodexBar) already includes built-in providers for Alibaba Token Plan, Antigravity, Gemini, and Grok, **but does not ship Tencent TokenHub** (and CodexBar's plugin sandbox forbids subprocesses and dynamic TC3-HMAC-SHA256 signing).

With `ai-usage serve` listening on `0.0.0.0:2828`, you can bridge Tencent TokenHub directly into CodexBar:

```sh
mkdir -p ~/.config/codexbar/providers
cp contrib/codexbar/tencent-tokenhub.js ~/.config/codexbar/providers/
```

Set `BASE_URL` in CodexBar plugin settings to `http://127.0.0.1:2828` (defaults to `127.0.0.1:2828`), approve the loopback endpoint in CodexBar, and Tencent TokenHub appears alongside your other CodexBar providers via `/api/codexbar/tencent`.

## Systemd User Service (Linux)

```ini
[Unit]
Description=AI Usage & Resets Dashboard on http://0.0.0.0:2828
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/path/to/AI-USAGE-DASHBOARD
ExecStart=/usr/bin/python3 -m ai_usage.cli serve --host 0.0.0.0 --port 2828
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

## License

MIT

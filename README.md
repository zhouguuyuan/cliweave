# ![CliWeave](docs/images/wordmark.svg)

**Keep your coding frontend. Connect it to native model sessions.**

A local protocol bridge for Claude Code, Codex, and Antigravity, with caller-owned tools and approvals.

[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)

[Quick start](#quick-start) · [How it works](#how-it-works) · [Plugin marketplace](docs/marketplace.md) · [Integration API](docs/plugins.md) · [Contributing](CONTRIBUTING.md)

CliWeave connects compatible coding frontends and applications to locally installed, unmodified official CLIs. It exposes Anthropic Messages, OpenAI Responses, and Chat Completions interfaces for text and client-side tools, while the calling frontend continues to approve and execute its own tools.

## Why CliWeave?

- **Choose a backend without replacing your frontend.** Route model aliases to registered Claude Code, Codex, or `agy` sessions.
- **Keep tools where you use them.** Tool requests return to the caller for approval and execution, then continue in the same native process.
- **Stream across protocol boundaries.** Incremental events become JSON or SSE responses, with tool IDs, ordered history, reported usage, and failures preserved.
- **Manage connections locally.** A Web console brings account directories, routes, available quota observations, and aggregate usage together.
- **Embed only what you need.** Use the standalone server, the [backend API](docs/plugins.md), or the optional Orchestra integration.

## Console preview

Follow each ribbon from a model alias to the account that handled it. Thicker ribbons represent more turns. Select an alias or account to inspect matching usage records. Open **Usage** to filter by account, alias or outcome and regroup the chart.

![Turn flows from aliases to accounts and token reporting coverage](docs/images/console.png)

*Preview with synthetic data. [View the dark theme](docs/images/console-alternate.png) · [Mobile layout](docs/images/console-mobile.png)*

<details>
<summary>Terminal lettering</summary>

Run `cliweave --help` in a wide UTF-8 terminal to see the wordmark. Redirected help stays plain.

```text
                  ___
    ╲  ╱     ____/ (_)      _____  ____ __   _____
  ───╳───   / __/ / / | /| / / _ \/ __  / | / / _ \
    ╱  ╲   / /_/ / /| |/ |/ /  __/ /_/ /| |/ /  __/
  ──    ── \__/_/_/ |__/|__/\___/\__,_/ |___/\___/
```

</details>

## Quick start

**Rust is required for bounded incremental SSE framing.** A compatible wheel includes the [native extension](native/README.md). To build from source, put stable [Rust and Cargo](https://rustup.rs/) and a C linker on `PATH` before installing. There is no separate kernel install or Python fallback.

Requires **Python 3.11+, POSIX/Linux**, and a separately installed official CLI for the backend you want to use. Install with [uv](https://docs.astral.sh/uv/) in an isolated tool environment:

```bash
git clone https://github.com/zhouguuyuan/cliweave.git
cd cliweave
uv tool install '.[server]'
cliweave --version
cliweave serve --host 127.0.0.1 --port 47321
```

For a persistent Linux user service, use `cliweave service install` instead of `cliweave serve`, then `cliweave doctor` and `cliweave open`. See the [deployment guide](docs/deployment.md) for upgrades, rollback, and SSH access.

In another terminal:

```bash
curl -4 http://127.0.0.1:47321/health
cliweave account list
cliweave route list
```

Open **http://127.0.0.1:47321/** and connect using the local `management.key` file reported at startup. Management and inference use separate keys; the console does not persist them in browser storage.

The health check confirms the local server is responding. Before generating, register or select a native account, complete official login if needed, and inspect that account's model catalog. Health, authentication, quota, and successful generation are separate checks.

### Connect a frontend

For example, register a new Codex profile and inspect its models:

```bash
cliweave account add work-codex --provider codex --isolated
cliweave account login work-codex
cliweave account models work-codex --register
cliweave route list
```

Then choose an alias actually listed by `route list`:

```bash
cliweave front --client claude --model YOUR_REGISTERED_ALIAS --cwd /path/to/project
```

Replace both placeholders before running. This launches a real frontend and may consume the selected account's model allowance. Official clients own authentication and provider requests; the calling frontend owns business-tool execution and approvals.

## How it works

```text
Your frontend / application
          ↕  Messages · Responses · Chat Completions
      CliWeave route
          ↕  Native session + tool relay
 Official CLI → Official provider

Tool request → Caller approval → Caller execution → Same native session
```

| Interface | Endpoint | Supported surface |
| --- | --- | --- |
| Anthropic Messages | `POST /v1/messages` | Text, client tools, JSON/SSE |
| OpenAI Responses | `POST /v1/responses` | Text, client tools, incremental SSE |
| Chat Completions | `POST /v1/chat/completions` | Text, function tools, JSON/SSE |
| Model catalog | `GET /v1/models` | Registered aliases with enabled accounts |

See the [interoperability guide](docs/interoperability.md) for protocol fidelity and the [Chinese operations reference](docs/usage.zh-CN.md) for account management, routing, session recovery, and verification notes. Gemini CLI currently supports native terminal connection only; `agy` is a backend, with no private frontend-protocol compatibility claim.

## Boundaries that matter

- **Local deployment.** Bind to loopback. Public TLS and multi-tenant isolation are outside the current deployment model.
- **Native authentication.** CliWeave registers profile directories; it does not extract or copy subscription tokens. Official permissions, hooks, and organization policies remain authoritative.
- **Honest limits.** The native Claude plugin accepts [inline user images](docs/usage.md#session-boundaries-and-recovery). Direct document, audio, and video histories remain unsupported. Codex/agy output-token limits are advisory, not hard spending caps.
- **Session continuity.** Active tool turns require the same server instance. Restarting loses live sessions; missing native completion evidence is reported as failure.
- **Explicit execution.** An already-started request is not silently replayed through another account. Quota observations depend on each CLI; unknown usage stays unknown.

CliWeave is independently maintained. Vendor terms and organization policies apply; verify that your intended use is permitted. Compatibility tests are not a guarantee of every account, model, or CLI version. Detailed validation scope is recorded in the [verification reference](docs/usage.md#performance-and-verification).

## Contribute

A small protocol fixture can make a useful first contribution: an ordered tool turn, an explicit error, or a documented capability boundary. Start with [Contributing](CONTRIBUTING.md) and the [community guide](docs/community.md). [Report issues](https://github.com/zhouguuyuan/cliweave/issues/new/choose) with sanitized CLI versions and reproduction steps, never credentials or private profiles.

## License and credits

[MIT](LICENSE). Code extracted from Orchestra retains its original attribution in [NOTICE](NOTICE). Official clients, accounts, models, and trademarks retain their respective ownership.

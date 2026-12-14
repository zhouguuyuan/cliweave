# Build with CliWeave

Help developers connect a real frontend to a native backend without losing tool ownership or truthful protocol results.

## Suggested first contributions

These are starting-point proposals, not created or assigned issues. Check the issue tracker and follow [Contributing](../CONTRIBUTING.md).

| Outcome | Relevant files | Acceptance |
| --- | --- | --- |
| Explain a complete local setup | `README.md`, `README.zh-CN.md`, `cliweave/cli.py` | Include clone, install, health, account catalog, and route selection; separate non-generating checks from real requests |
| Add an ordered-tool regression fixture | `tests/test_protocol_tools.py`, `tests/test_protocol_fidelity.py` | A synthetic turn preserves tool IDs, ordering, and error status without official credentials |
| Improve a backend integration example | `docs/plugins.md`, `tests/test_plugin_contract.py` | Use the public backend interface and demonstrate one declared capability and one unsupported case |

Public reports should contain synthetic events or sanitized errors, never native account directories, keys, or private prompt histories.

## Share at the integration boundary

| Candidate channel | A useful contribution |
| --- | --- |
| [MCP community](https://github.com/modelcontextprotocol) | Discuss a concrete tool-relay interoperability case in the appropriate venue; do not claim certification |
| [DEV Community](https://dev.to/) | Walk through a text/tool round trip and show where the caller approves and executes the tool |
| [Show HN](https://news.ycombinator.com/showhn.html) | Consider a launch only when readers can run a documented example; disclose CLI and account prerequisites |

### Short introduction drafts

**English:** CliWeave connects compatible coding frontends to local official CLI sessions through Messages, Responses, and Chat Completions interfaces. Tools stay with the calling frontend, while native clients handle authentication and provider requests. Current support focuses on text and client-side tools.

**中文：** CliWeave 连接熟悉的编程前端与原生模型会话，提供 Messages、Responses 和 Chat Completions 文本及客户端工具接口。认证沿用官方客户端，工具审批与执行留在调用方。

These are drafts, not published announcements. Follow vendor terms and venue rules, disclose maintainership, and never solicit coordinated votes.

## A practical first month

1. **Week 1:** Have a fresh reader reach local health and inspect routes; repair missing steps.
2. **Week 2:** Share one reproducible synthetic tool round trip, with protocol limits beside the example.
3. **Week 3:** Convert real compatibility reports into minimal fixtures and scoped issues.
4. **Week 4:** Review aggregate referral traffic, successful integration reports, and repeat feedback; prefer working integrations over star counts.

Use [GitHub Traffic](https://docs.github.com/en/repositories/viewing-activity-and-data-for-your-repository/viewing-traffic-to-a-repository) within its reporting window. Do not collect users' prompts or credentials as adoption telemetry.

Suggested repository description: `Connect coding frontends to native CLI model sessions, with protocol translation and caller-owned tools and approvals.`

Suggested topics: `developer-tools`, `cli`, `protocol-bridge`, `mcp`, `model-routing`, `python`. These are proposed metadata, not applied settings.

## Editorial references

[uv](https://github.com/astral-sh/uv) provides a useful value → install → example pattern; [FastAPI](https://github.com/fastapi/fastapi) makes the expected first result explicit. We reuse those editorial principles, not performance claims. [Finding users](https://opensource.guide/finding-users/) informs the integration-first outreach approach.

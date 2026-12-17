# Plugin integration

To add behavior **to** CliWeave, use the [open-source plugin marketplace](marketplace.md). The API below is for embedding CliWeave **in another host**.

CliWeave can run as a standalone loopback HTTP upstream or an in-process model backend. In-process use requires neither FastAPI, uvicorn, httpx, nor Orchestra. The base package depends only on protocol validation libraries and installed native clients.

## API 1 contract

Use `cliweave.plugin.create_session`, or load `claude`, `codex`, and `agy` through `cliweave.model_backends` entry points. `describe()` reports ownership boundaries for authentication, routing, tool execution, spending, and history import. Importing a plugin does not establish inference acceptance.

```python
from types import SimpleNamespace
from cliweave.plugin import create_session

# target.model must be a native model available to this account; example models may not be visible.
target = SimpleNamespace(model="your-native-model")
session = create_session("codex", target, timeout=120, api_version="1")
try:
    first = await session.start({
        "model": "host-alias",
        "max_tokens": 128,
        "messages": [{"role": "user", "content": "Reply with OK."}],
    })
    if first["type"] == "error":
        raise RuntimeError(first["error"]["code"])
    while True:
        event = await session.event()
        if event["type"] == "text":
            consume_text(event["text"])  # Host-owned output function
        elif event["type"] == "error":
            raise RuntimeError(event["error"]["code"])
        elif event["type"] == "done":
            await session.wait_runner(5)
            if not session.completed(event):
                raise RuntimeError("native_completion_unverified")
            break
finally:
    await session.close()
```

This minimal text example runs inside an async function; the host implements `consume_text`. Session creation submits no inference, but `start` consumes native quota. Hosts must call `close()` after disconnection, timeout, cancellation, or error, leaving no owned native processes behind.

### Tools and context

- `start(body)` accepts normalized Messages text/client-tool requests and returns `ready` or a controlled error. Read `text`, `tool`, `done`, and `error` through `event()`.
- On `tool`, the host retains execution and approval responsibility. Validate subsequent ordered history and tool IDs, register new messages with `continuation(updated_body)`, then return results to the same session with `await send({"id": event["id"], "content": result_blocks, "is_error": False})`. Recreating a process is not continuation.
- Hosts may use `prefetch`. At completion, check `completed(event)`; exit code 0, final text, or an empty stream alone does not establish success.
- `connection` injects host native connection preparation. `tool_adapter` converts only explicitly supported server-tool definitions and grants no business execution permission. The host must keep catalogs, call IDs, JSON schemas, and context ownership consistent.
- History import is ordered visible text/JSON, not native hidden-state migration. In-process plugins do not supply HTTP Responses history caching; that belongs to the standalone HTTP protocol layer.
- Codex/agy output token limits are model instructions, not hard budgets. Hosts must still set timeouts and actual spending policy.

### Preserve account reference ownership

`target.account` may be a `cliweave.accounts.Account`, or `account_resolver(target)` may return the actual Account. Its provider must match the backend.

Explicit local default connections may use `{"mode":"configured","ref":"claude-code"}`, `configured/codex`, or `configured/agy` for the matching backend. Other `auto`, `managed`, or custom references require the host resolver; never silently borrow the default HOME. The plugin neither reads authentication files nor migrates tokens, and does not switch accounts automatically after startup failure.

## Orchestra adapter

`cliweave.orchestra.session_for(target, **host)` accepts only `claude-official` / `codex-official`, preserving the legacy `ClaudeBridgeSession` constructor and `PROTOCOL_VERSION = "1"`. Host multi-backend integration uses the default-off `settings.native_cliweave_bridge` switch; legacy `native_claude_bridge` remains Claude-only.

Orchestra injects its native connection preparation and server-tool adapter while retaining model pools, admission, spending, audit, and execution. Response provider labels use actual `claude-official` / `codex-official`, never labeling Codex as SeatMux. agy `auto/antigravity` remains SeatMux-owned and cannot be replaced with default agy through this factory.

Installing a new plugin does not upgrade the host. Verify host wiring in an isolated instance before following the established release process. Do not restart during active tool turns or automatically enable new successors or paid channels.

## Targeted verification

```bash
python -m pytest -q tests/test_plugin_contract.py tests/test_rpc_backends.py
python -m pytest -q tests/test_readonly_isolation.py tests/test_protocol_fidelity.py
```

Tests cover imports without HTTP/Orchestra dependencies, account resolver rejection, host connection injection, synthetic native subprocess tool round trips, and read-only side questions preserving main pending calls. Other gateways may consume loopback `/v1/messages`, `/v1/responses`, and `/v1/chat/completions` instead. Basic compatibility does not provide WebSocket, multimodal support, or cross-process recovery.

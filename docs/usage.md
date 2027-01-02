# CliWeave usage guide

[Project home](../README.md) · [Contributing](../CONTRIBUTING.md)

This reference covers operations, compatibility, and verification. For a first run, start with the project home. Run the commands below from the source root or an environment with the CLI installed.

## Standalone deployment

```bash
cliweave serve --host 127.0.0.1 --port 47321 --model claude-opus-5-6 --max-sessions 64
# In another terminal: startup registers installed clients' default native directories without reading credentials.
cliweave account list
cliweave account models local-codex --register
cliweave account models local-agy --register
curl -4 http://127.0.0.1:47321/health
```

Open `http://127.0.0.1:47321/` and connect using the `management.key` file identified at startup. State defaults to `$XDG_DATA_HOME/cliweave` (usually `~/.local/share/cliweave`); override it with `CLIWEAVE_HOME` or `--home`. The separate management and inference keys are stored in `management.key` and `client.key` with mode `0600`. The console does not persist keys in the browser. Client requests use `Authorization: Bearer <contents-of-client.key>` or `X-Api-Key`; management endpoints accept only the separate management key.

```bash
# Choose a registered alias. These commands affect only this process, not shared configuration.
cliweave route list
cliweave front --client claude --model codex/gpt-5.6-luna --cwd /path/to/project
cliweave front --client codex --model claude-official --cwd /path/to/project
cliweave front --client pi --model codex/gpt-5.6-luna --cwd /path/to/project
# Single-turn requests also pass through the native frontend.
cliweave front --client claude --model codex/gpt-5.6-luna --print --prompt 'Reply only OK'
```

### Pi with Claude Code

Check both `cliweave route list` and `cliweave account list`: an enabled alias can point to a disabled account. `front` does not enable accounts or change Pi's default provider. For a Claude-only alias with an enabled account:

```bash
# Interactive: Pi owns the conversation and executes tools.
cliweave front --client pi --model claude-official
# Or two headless prompts in the same project. Use a new UUID to avoid opening an unrelated session.
sid=$(python3 -c 'import uuid; print(uuid.uuid4())')
cliweave front --client pi --model claude-official --session-id "$sid" --print --prompt 'Read README.md and summarize it.' </dev/null
cliweave front --client pi --model claude-official --session-id "$sid" --print --prompt 'What was the first heading? Do not reread the file.' </dev/null
```

`--session-id` opens or creates a Pi session in `--cwd`; it does not resume a native Claude process. Pi resends visible history. For Claude-only routes, Pi can send images, including earlier image read results. Mixed aliases remain text-only. Use `--prompt=-example` for a leading dash. Leading `@` is rejected to prevent unintended file attachment.

Tested with Pi 1.12.0. `--print` forwards Pi JSONL unchanged and requires a zero process exit, final assistant `stopReason: stop` and non-aborted `agent_settled`. A failed provider request can otherwise exit zero. Inspect `message_end` for errors and `tool_execution_end` for tool outcomes; do not retry a failed turn blindly.

Pi includes one-hour cache writes in `cacheWrite` and thinking tokens in `output`. When Claude reports the breakdown, inspect `message_end.message.usage.cacheWrite1h` and `reasoning` as subsets, not extra tokens. Missing breakdowns do not prove zero usage. This follows [Pi's Messages stream handling](https://github.com/earendil-works/pi/issues/9210); no separate provider or cost estimator is required.

A temporary private extension registers a `cliweave` Messages provider. Pi resolves `$CLIWEAVE_CLIENT_KEY` from the environment; the file contains no key and is removed on exit. Pi's other extensions, skills and settings still load. The extension sends `metadata.user_id` as `{"session_id": …}` for routing and history ownership; `--reuse-thread` adds `x-cliweave-thread-reuse: 1` for Codex. The backend keeps its own reasoning setting; Pi uses a 200k context / 32k output budget for compaction.

To test without inference, put the actual `pi` and `claude` executables on `PATH` (not wrappers requiring your normal HOME). Run `CLIWEAVE_TEST_PI_CLAUDE=1 python -m pytest tests/test_pi_claude.py` from a source checkout with server and dev dependencies. The test uses temporary profiles, a loopback Messages fixture, one Pi image read and a follow-up. It does not test subscription access or model quality.

Model names must come from the account's own catalog; the examples are not guaranteed to be available to every account. Generation consumes native quota. Health checks and gateway/native model catalog queries do not submit inference. The service binds only to loopback. Separate gateway authentication does not provide public TLS, multi-tenant isolation, or public deployment guarantees: **do not expose it directly to public or multi-tenant networks**. An existing process manager can supervise the service. The deployer configures native client installation, sign-in, and egress; do not copy personal credentials into images.

### Codex Responses Lite

From a trusted Git directory, run `cliweave front --client codex --model codex/gpt-6.1-sol --print --prompt 'Reply only OK without tools.' </dev/null` with an enabled alias from `cliweave route list`. Check for an assistant message and `turn.completed`, not just `turn.started`. This uses native quota.

When the alias maps unambiguously to a bundled Codex Code Mode model, `front` selects the same model's direct function tools in a temporary, private catalog. It reports the trade-off on stderr: Code Mode, grammar-based `apply_patch`, tool search and Apps are unavailable for that invocation. Native approval and sandbox settings still apply. Exiting removes the temporary catalog; launching Codex normally uses the original settings. Other models keep the normal frontend path; arbitrary custom grammars remain unsupported.

For HTTP clients, send `additional_tools` only as the first Responses input item, with `role: developer` and a `tools` list. Resend tools on each `previous_response_id` turn. Run `python -m pytest tests/test_account_cli.py tests/test_protocol_tools.py tests/test_protocol_fidelity.py` to check the binding and history behavior without inference.

### Account management

To connect another ChatGPT account, install the official Codex CLI on the service host. Run `cliweave open` **on that computer** and choose **Accounts → Add ChatGPT account**. Enter a new ID (for example, `gpt-work`), then **Create profile & sign in → Open OpenAI sign-in**. Verify the selected account on OpenAI's page. Codex owns the browser callback and credentials. Keep the console open while it confirms the account and checks quota. Sign-ins are sequential, expire after five minutes, and never overwrite the default account. After a refresh, use **View sign-in** to check or cancel a pending login. For a remote host use the native terminal login below instead.

Select **Choose model & route** after approval, or **Add route** on a connected account. The suggested `account-id/model` alias targets just that registration. Use a unique alias to keep it separate. Saving an enabled route opens **Integration & plugins** with the base URL, model alias and a copyable Responses request. Set `CLIWEAVE_KEY` in the calling client from the instance's `client.key` (default `~/.local/share/cliweave/client.key`), not `management.key`. No inference is sent when copying. Removing a profile registration does not delete credentials or its directory.

Management-key endpoints: `POST /v0/management/accounts/{id}/login` with `{}` starts official browser sign-in only for an unused, separate, managed Codex profile. Follow the private authorization URL locally; never share it. `GET` or `DELETE` the same path with `/{session_id}` appended to check or cancel. A successful `authenticated` response includes a separate `policy_deployment` result when an account-policy plugin is enabled; a deployment failure or disabled plugin does not turn authentication into a failure. Check `/check` and `/quota` after authentication. Neither a login nor a catalog proves successful inference. This does not change provider limits or mask devices.

```bash
# Create an empty isolated native directory, then sign in through the official client.
cliweave account add work-codex --provider codex --isolated
cliweave account login work-codex
cliweave account check work-codex
cliweave account models work-codex --register
# Register an existing native configuration directory without reading or copying authentication files.
cliweave account add work-claude --provider claude --directory /absolute/native/profile
cliweave route set coding --account work-codex --model gpt-5.6-luna
cliweave account disable work-codex
cliweave account enable work-codex
cliweave account quota work-codex       # Read-only native quota; no inference.
cliweave account reset-state work-codex # Local errors, cooldowns, and routing counters only.
cliweave account reset-usage work-codex # Selected account's local usage aggregates only.
cliweave account remove work-codex
```

An alias may contain routes from different native providers. Each model must come from its account's native catalog; credentials are never copied between providers. A new user turn, or a complete tool-result recovery after the original native process disappeared, may select another eligible route under the same alias and start a fresh native process with the caller's full ordered history and current tool catalog. Completed tool results are supplied as history and are never replayed by the gateway. This supports turn-level `claude` / `codex` / `agy` interoperability without migrating hidden native CLI state.

For example, replace each example model below with an ID returned by `cliweave account models ACCOUNT`. The account IDs must already exist. Use `native-pool` as the client's `model`:

```bash
cliweave route set native-pool --account local-claude --model claude-opus-5-6
cliweave route set native-pool --account local-codex --model gpt-6.1-sol
cliweave route set native-pool --account local-agy --model gemini-4-hydrogen
cliweave route list
```

To remove a newly added binding, run `cliweave route remove native-pool --account ACCOUNT`. If you replaced an existing binding, restore its previous model with `route set`. To test recovery with local protocol fixtures and no model calls, run `python -m pytest tests/test_server.py tests/test_rpc_backends.py tests/test_catalog_continuation.py`.

Supported providers are `claude`, `codex`, and `agy`. A provider's default directory can be registered only once; duplicate references are not separate accounts. Claude uses `CLAUDE_CONFIG_DIR`, Codex uses `CODEX_HOME`, and agy uses native `--app-data-dir`; the host HOME is unchanged. Removing a registration removes associated routes but preserves native directories and sign-in. Enabling or disabling an account does not affect tool sessions already in progress. `check` does not verify inference or quota. If agy has no read-only sign-in status command, it explicitly returns unknown rather than triggering interactive sign-in.

The console supports account search and tag/provider filters, priority and weight editing, atomic enable/disable/remove/local-reset operations for up to 100 accounts per batch, and per-account read-only quota refresh. Authentication and quota observations older than five minutes are marked stale/unknown. Historical generation successes have separate timestamps and do not establish current availability. New requests exclude disabled accounts, accounts whose providers explicitly disallow ordinary usage, and accounts with valid exhausted account-level windows. Selection uses priority and usage count/weight; exhaustion of a single model window does not automatically block the entire account.

Quota sources differ: Codex uses native `account/rateLimits/read`; default agy uses `agy usage --json`, while isolated agy profiles have no verified read-only entry point. Claude uses structured `rate_limit_event` observations from actual turns, without a verified proactive read-only query. Unknown percentages are not drawn as full or empty. Failed refreshes retain earlier windows and a failure marker. Only Codex supports official redemption. `cliweave account reset-quota ACCOUNT` requests one real, irreversible redemption. Check native quota before retrying after any timeout. For explicit per-account automation see [capability plugins](marketplace.md#capability-plugins). **Clearing local state neither resets provider quota nor re-enables disabled accounts.**

The management API under `/v0/management` provides `accounts` listing/registration, account PATCH settings/DELETE removal, `accounts/bulk`, `accounts/{id}/check`, `accounts/{id}/quota`, `accounts/{id}/models`, `routes`, `overview`, `usage`, and `capabilities`. It accepts no native account tokens and exposes no arbitrary file reading or command execution. Usage aggregates include only accounts, aliases, outcomes, and reported tokens. `known_usage_count` distinguishes missing usage reports; unknown consumption is not zero.

### Per-account proxy nodes

Install and enable `egress-nodes` in Plugins before importing nodes or changing a binding. Disabling or uninstalling the plugin stops management, not enforcement: existing bindings keep their selected exit. Explicitly clear a binding to return to the default network.

For optional node routing install the standalone [Mihomo](https://github.com/MetaCubeX/mihomo/releases) executable as `mihomo` on the service and terminal `PATH` (tested with v1.19.35). It runs separately; no proxy core is bundled. Accounts without a node require no extra software.

If nodes fail to start, check `mihomo -v` on the service `PATH`. CliWeave uses [Mihomo's `-f -` option](https://github.com/MetaCubeX/mihomo/blob/v1.19.35/main.go#L152-L154) to read configuration directly from standard input without putting credentials in command arguments. Reopening `/dev/stdin` can [fail under uvloop](https://github.com/MagicStack/uvloop/issues/532). With Mihomo, uvloop and the development dependencies installed, run `python -m pytest tests/test_nodes.py -k 'concurrent_native_turns or cancelled_probe'` to check loopback routing and cancellation without using a live account.

1. Open **Accounts → Add account** or **Edit**. Paste a trusted HTTPS Clash YAML subscription into **Import HTTPS Clash subscription**, then click **Import nodes**. Import is immediate; canceling the form does not remove the imported nodes. Use a public HTTPS URL on port 443 without redirects. The import uses the service's HTTP `HTTPS_PROXY` if set. Only the `proxies` list is used (2 MiB, 1,000 entries maximum, no YAML aliases). Raw Base64 or URI lists require a Clash-format link instead.
2. Choose **Proxy node** and save. For another account, select a different node from the same list. To use the node from the first Codex sign-in, register an isolated Codex profile here first, then choose **Sign in with ChatGPT** on its card. Browser traffic is not redirected.
3. The node applies to new native processes, including model discovery, sign-in, supported quota checks and generation. Each session gets its own authenticated loopback HTTP proxy through upper- and lowercase proxy variables. A client that ignores those variables is not network-isolated. Active tool turns keep their original node. A failed node launch does not retry through the default connection. A saved binding does not prove external connectivity.
4. To undo, select **Inherit environment** and save. **Delete selected node** removes only unused snapshots. Reimport to refresh: identical entries are reused; changed entries require explicit reselection. The subscription URL is not saved. Node credentials are stored unencrypted in the private registry; protect the database and its backups.

With the management key, `POST /v0/management/nodes` accepts `{"url":"<HTTPS subscription>"}`; the response and `GET /v0/management/nodes` expose only `id` and `name`. Pass `node_id` when creating or patching an account, or `null` to unbind. `DELETE /v0/management/nodes/{id}` removes an unused node. Run `python -m pytest tests/test_nodes.py` with Mihomo installed to exercise concurrent local tunnels without provider requests.

### Other gateways

Configure `http://127.0.0.1:47321/v1` as the upstream for the matching protocol and use the inference key:

| Interface | Path | Content |
| --- | --- | --- |
| Anthropic Messages | `POST /v1/messages` | Text, client tools, inline images with Claude, JSON/SSE |
| OpenAI Responses | `POST /v1/responses` | Text, function/custom/namespace client tools, incremental SSE |
| Chat Completions | `POST /v1/chat/completions` | Text, function tools, JSON/SSE |
| Model catalog | `GET /v1/models` | Registered aliases with enabled accounts only |

These are explicitly bounded compatibility interfaces. Claude's native CLI enforces its token limit. Current Codex/agy interfaces lack a matching exact output-token limit: `max_tokens`/`max_output_tokens` are model instructions only, disclosed through `x-cliweave-token-limit: advisory`, **not a hard spending budget**. Timeouts and process cleanup remain enforced. Responses plain-text custom tools relay an `input` string. Grammar-constrained custom tools are rejected before startup. Clients can return complete ordered history, tool definitions, and results while preserving tool IDs.

Responses also supports `previous_response_id` after explicit `store: true`. It stores only visible input/output history in-process, defaults off, and is bounded to 900 seconds, 128 entries, and 32 MiB total; eviction can occur earlier and restart loses history. Continuation requires the same session owner and model alias. With a registry, stored history is pinned to the original account registration and native model. When starting a new process, a disabled, restricted, removed, re-registered or remapped target returns 409 `history_target_unavailable` instead of rerouting. A waiting tool process can finish but cannot consume another target's saved history. This does not detect changing the signed-in identity inside a profile or cover history resubmitted directly by a client. It does not inherit this turn's instructions/tool configuration or store hidden reasoning/provider cache. Missing or expired history returns 409 `invalid_previous_response`. Server-side conversation is unsupported. If supplied, `metadata.user_id`/`user` or `x-session-id` must remain consistent through tool continuation. Tool IDs, output item IDs, and SSE ordering are preserved; failed streams never become successful completion.

To continue, send `{"previous_response_id":"resp_…","input":"next question","store":true}` to `/v1/responses`. Use the new response ID for the next turn. Omit `store` to stop retaining new snapshots. Empty input (including whitespace-only text, empty message blocks or blank reasoning summaries), a tool declaration alone or hidden reasoning alone returns 409 before inference; the prior ID stays usable. A completed tool output can still be empty. Snapshots omit unused message and block metadata, without trimming visible text or filtering fields from tool arguments. Check the **final** `store` value before chaining: an oversized snapshot returns `store: false` without history metadata. Saved branches share immutable history segments, but each counts its full uncompressed JSON size against the same 32 MiB limit. In-flight branches can finish after parent eviction. Test with `python -m pytest tests/test_protocol_fidelity.py`.

The host manages quota fallback, handling only explicit 429 responses before output in the current turn. Authentication failures, permission denials, mid-stream SSE errors, and unknown terminal states are not automatically replayed. Configure only previously authorized targets; bridging does not authorize new paid channels.

### Orchestra plugin

CliWeave provides `claude-official` / `codex-official` entry points under `orchestra.native_backends`, a compatible `ClaudeBridgeSession`, and `cliweave.orchestra.session_for`. Orchestra retains pools, spending admission, HTTP successors, and tool execution. The plugin owns only native connections and turns. Other hosts can use the [generic plugin API](plugins.md), which requires neither FastAPI nor Orchestra.

Install the CliWeave wheel and a compatible Orchestra version, then set the following in the instance's candidate configuration:

```yaml
settings:
  native_cliweave_bridge: true # Requires Orchestra's multi-backend adapter; defaults off.
  # native_claude_bridge: true # Legacy switch remains Claude-only for compatibility.
```

The new host adapter accepts only `claude-official` / `codex-official`. The agy SeatMux automatic account pool stays with its original host owner; do not substitute the local default account. A CliWeave version alone does not prove host adapter availability. Check the host version and switch support before deployment rather than adding unsupported switches to running configuration.

Publish through the instance's established `orchestra publish` process, not by overwriting running configuration. Default `orchestra super` connects the frontend to the full Super pool; explicit `--target`/`--channel` remains a single-target entry point. Without the switch enabled, CLI-only targets must not be presented as available HTTP models.

### Native Codex built-in tools

Each relay app-server process disables native actions the caller cannot dispatch, through process-level `-c` overrides only. Host CLI settings are not changed. Some bundled models select native multi-agent v2 in their metadata, which overrides the `features.multi_agent*` flags, so the relay also sets `agents.enabled=false` and `features.sleep_tool=false`. With Codex 0.162.1 and `gpt-6-astra`, this removes the `collaboration` sub-agent tools, the `clock.sleep` tool and the multi-agent role prompts, shrinking the first request on a local mock provider from 24,658 to 15,800 bytes. Model instructions, permission instructions and caller tools are unchanged.

### Load long Codex tool descriptions on demand

For Messages clients that implement [ToolSearch](https://code.claude.com/docs/en/agent-sdk/tool-search), send the full catalog on every request. With `tool_choice: {"type":"auto"}` (the default), provide a non-deferred client tool named `ToolSearch` whose schema has a string `query` property. Mark infrequently used tools with `"defer_loading": true`. Keep tools with essential up-front instructions non-deferred. The client must return structured references such as `{"type":"tool_reference","tool_name":"Read"}` in a successful `tool_result`, not JSON inside a text block.

Codex still receives every allowed alias and the complete input schema. Only descriptions longer than the lookup hint are replaced. Matching references deliver the original descriptions alongside the tool result; imported references keep those descriptions up front. Within one result, tools with exactly identical descriptions share a single `tool_names` list and description. This does not merge their schemas, aliases or calls, or change any caller-supplied reference. References never register tools. The caller still approves and executes searches and selected tools. This does not rely on [native deferred tool discovery](https://github.com/openai/codex/issues/64768). A search can add a model round trip, so compare uncached input and latency for the whole task, not just the first request.

The relay can share one lookup hint across a mixed catalog. The first input then lists deferred tool names and includes full declarations for `ToolSearch`, short tools, already loaded tools and tools without `defer_loading: true`. Repeated `mcp__server__` prefixes can appear once with a list of suffixes. For example, `{"prefix":"mcp__files__","suffixes":["get","put"]}` represents `mcp__files__get` and `mcp__files__put`. Search and return the full names, never a bare suffix. This display format does not change callable aliases or schemas. If the saved hint bytes do not cover this index and its guidance, the relay keeps the ordinary catalog instead. [Codex Code Mode Only](https://github.com/openai/codex/blob/rust-v0.162.1/codex-rs/core/src/tools/spec_plan.rs#L588-L610) can defer the registered declarations inside `exec` (`features.code_mode_only_strict_3p_tools`, tested with 0.162.1). The model can inspect `ALL_TOOLS` for the selected alias and signature. Direct mode still receives all schemas.

If consecutive successful results contain only the same ordered list of distinct deferred references, the gateway sends every reference but appends the descriptions only once per native turn. A different batch, extra content, a model reroute or context compaction resets this optimization. Codex can [truncate live tool output](https://github.com/openai/codex/blob/rust-v0.162.1/codex-rs/core/src/context_manager/history.rs); if a long batch was cut short, request a smaller selection to get its descriptions again.

To revert, remove `defer_loading` and start a new session. A hint-only change does not rebuild an existing process. Run `python -m pytest tests/test_rpc_backends.py -k 'caller_search or catalog_preserves or repeated_references or code_mode_index or index_groups'` for offline examples.

## Session boundaries and recovery

- CLI processes persist across consecutive tool turns in a conversation. Stream disconnection, errors, final exit, or tool-wait timeout cleans up owned process groups and temporary sockets.
- For Codex, a Messages `tool_result` may include `{"type":"tool_reference","tool_name":"Read"}`. This is data, not permission to register or execute a tool. Imported history preserves the object. Live calls carry it as JSON inside the matching dynamic tool reply, in order with text and inline base64 images. Images require the original live call; they cannot be imported into a fresh process.
- To force a named tool, send `tool_choice: {"type":"function","name":"read","namespace":"files"}` for a Responses function under `files`, or `tool_choice: {"type":"function","function":{"name":"read"}}` for Chat. Omit `namespace` for a plain Responses tool; use `type: "custom"` only for a declared Responses custom tool. A mismatched type, namespace or name returns 400 before execution. Do not flatten a namespace into the tool name.
- For a live tool turn, keep the same alias and session identity. If you change the tool set, type, namespace, schema or `tool_choice`, include the complete history (or use a stored `previous_response_id`) so a fresh process can take over on the same eligible route. For example, changing `function` to `custom` prevents thread and empty-template reuse even if their native schemas match. Reordering tools or schema object keys, or changing only `cache_control` or `defer_loading`, does not restart a live process.
- Return the original call ID, not the output item ID. For Responses, pair `function_call` with `function_call_output` and `custom_tool_call` with `custom_tool_call_output`. If you include the assistant call, preserve its name, namespace and arguments; JSON object key order does not matter. On a pending-call mismatch (`409 invalid_tool_result`), correct the envelope and resubmit the **existing** result before the original timeout. Do not execute the tool again. A matching live process still accepts a result without assistant history.
- After process loss, submit the full visible history including the latest assistant calls and exactly one completed result per ID. Unclaimed `toolu_cw_` IDs can then recover on an eligible route under the alias. A bare result without matching history cannot start a process. `previous_response_id` still requires the original in-memory record and route. No hidden reasoning, signatures or native cache state are transferred.
- The default limit is 64 native sessions (`--max-sessions` accepts 1–256). On `409 native_session_busy`, wait for the outstanding request. On `503 session_capacity`, let another session finish. Neither is a reason to fail over accounts.
- A read-only side question copied from the main history must contain complete paired tool history and a new independent user message, with tools cleared or `tool_choice: none`. It uses a separate native process without waking, consuming, or cancelling the main tool session. Tool results alone, without a new question, cannot replay lost calls.
- Protocol conversion preserves ordered developer/system messages, tool error markers, namespace tool selection, and reported cache/reasoning tokens. Chat `stream_options.include_usage` supports a final usage block. Truncated UTF-8/SSE or missing native success states fail explicitly; no success is synthesized.
- When starting `ClaudeBridgeSession` (including through Orchestra), place [image blocks](https://platform.claude.com/docs/en/build-with-claude/vision) directly in a user message’s `content` array: `{"type":"image","source":{"type":"base64","media_type":"image/jpeg","data":"<base64>"}}`. JPEG, PNG, GIF and WebP are supported. The encoded native turn, including history and images, must fit in 8 MiB. Use a vision-capable model and a CLI with `--input-format stream-json`.
- Claude also accepts these image blocks in imported user `tool_result.content` arrays, including via standalone Messages. Images are sent once per imported turn as numbered attachments, not base64 text in the transcript. Remote image URLs, documents, audio, and video remain unsupported. This does not change other backends or add provider server tools.
- Sessions are not shared across processes. Load balancing must keep active tool turns on the same instance. Do not restart a service during an active native tool turn.
- Native CLI hook, managed-permission, and organization-policy denials remain authoritative. Other accounts/backends must not bypass them.

## Performance and verification

Incremental stream-json → SSE conversion, same-process tool continuation, local Unix sockets, and asynchronous pipe draining avoid restarting the CLI on every tool turn. No throughput or speedup figure is claimed: first response still includes official CLI startup and provider inference latency, and history import costs tokens. Unknown runtime serving models are not inferred from configuration.

```bash
python -m pip install '.[server,dev]'
python -m pytest -q tests/test_native_connections.py tests/test_process.py tests/test_claude_tool_relay.py
python -m pytest -q tests/test_bridge.py tests/test_server.py tests/test_cli.py
python -m build
```

Additional tests use synthetic CLIs/events and consume no real quota:

```bash
python -m pytest -q tests/test_accounts.py tests/test_rpc_backends.py tests/test_interoperability.py
python -m pytest -q tests/test_http_relay.py tests/test_account_cli.py
python -m pytest -q tests/test_quota_management.py tests/test_protocol_fidelity.py tests/test_plugin_contract.py
python -m pytest -q tests/test_readonly_isolation.py
```

### Recorded v0.2 acceptance

The real **Claude Code frontend → CliWeave Messages/routes → native Codex app-server → `OK`** path completed with exit code 0, `is_error=false`, and no permission denials. Native Codex dynamic tools completed a round trip. Real Claude Code/Codex frontends also consumed protocols through synthetic backends. An isolated local browser verified console connection, account registration, route saving, and phone-width layout. Native Claude quota rejection and agy quota warnings blocked their corresponding real generation checks. agy warning + `end_turn` must not count as success and has a targeted regression. Catalogs, sign-in status, and synthetic tests do not establish production readiness for all combinations.

### Recorded v0.3 acceptance

A real Codex backend completed two streaming Responses turns using `store: true` → `previous_response_id`, returning exactly `OK` / `DONE` with native token usage. Generation was not retried to diagnose UI issues. An isolated browser verified quota reading, account registration/editing/filtering, bulk disable/local reset/explicit enable, route saving, usage numbers, and dark phone layout without horizontal overflow or console errors. Orchestra's new adapter passed synthetic stdio same-process tool round trips, channel labeling, and legacy-switch regressions; this is not proof of production deployment. Native agy read-only queries returned region/eligibility denial, which was not bypassed. Corresponding real Claude/agy generation remained unaccepted in that round.

## Origin and license

MIT. Copyright and origin notices for components extracted from Orchestra are preserved in [LICENSE](../LICENSE) and [NOTICE](../NOTICE). Provider CLIs, accounts, models, and trademarks belong to their respective owners.

Design references:
- [Claude Code headless](https://code.claude.com/docs/en/headless): official incremental events and native CLI arguments.
- [Model configuration](https://code.claude.com/docs/en/model-config): native model and fallback boundaries; native fallback is distinct from cross-gateway quota pools.
- [LLM gateway](https://code.claude.com/docs/en/llm-gateway): frontend Messages integration.
- [MCP](https://modelcontextprotocol.io/specification/2025-06-18): standard tool declarations/calls, without credential extraction or permission bypass.

## Session routing and cache measurement

Send one stable `x-session-id` per conversation, not per request or per user. Separate conversations may run concurrently on one account. The gateway stores a digest scoped to the model alias for six hours after selection. Eligible bindings win. At equal priority, new sessions prefer the account with the fewest live sessions across aliases in this server, including tools waiting for results. Busy accounts remain eligible. Ties use recent binding count for identified sessions, then weighted use. Without that header, routing tries `X-Claude-Code-Session-Id`, the Codex `session_id` or `session-id` header, then a nonempty `session_id` in JSON-encoded `metadata.user_id`. Chat and Responses can instead send `"prompt_cache_key":"conversation-42"` on each request as a last-resort routing hint. A plain user ID does not pin an account. Without a hint, live load still precedes weighted use. None of these fallbacks change tool or stored-history ownership. The cache key is not sent as model text or a native CLI option. Omit it to revert to ordinary routing.

Keep system text and tool definitions stable and append history instead of rewriting earlier turns. Plain text and equivalent single text blocks use the same history representation. Schema object keys are ordered consistently, without sorting arrays or tool arguments. As in [Codex's deterministic tool ordering change](https://github.com/openai/codex/pull/2611), this removes avoidable prefix differences; the gateway uses its own adapters, not a second inference client. [Codex's native client](https://github.com/openai/codex/blob/main/codex-rs/core/src/client.rs) controls its own upstream cache key.

During one service lifetime the gateway recreates empty working directories at stable paths per route and session (or anonymous owner on that route). Concurrent starts take separate free paths. No working files, relay sockets or live conversations are shared between starts. Prefix stability is not a cache hit; only upstream usage can confirm reuse.

### Independent Codex starts

Run these in the same project against a Codex-only alias, using the same CliWeave home as the gateway:

```sh
cliweave front --client codex --model YOUR_CODEX_ALIAS --cache-prefix --print --prompt 'Reply only ALPHA without tools.'
cliweave front --client codex --model YOUR_CODEX_ALIAS --cache-prefix --print --prompt 'Reply only BETA without tools.'
```

**Opt in only if the native account may retain the tool catalog.** Codex stores an empty `CliWeave prefix (empty; do not resume)` template with native metadata, fixed bridge instructions, tool names, descriptions and schemas. These definitions can contain private data. No caller instructions, user turns or tool results are submitted to the template. Only a new ephemeral fork receives the conversation. The launcher supplies a private, invocation-scoped permit; a cache key alone cannot opt in. Omit `--cache-prefix` to stop using templates. This is separate from `--reuse-thread` below.

The gateway remembers only templates it created during this run. Matching requires the same project, account registration, model, route configuration, effective Codex configuration, bridge instructions and tool catalog/choice. Routing and quota checks still apply. A changed or missing template or an unverifiable fork stops that request before inference. Check native compatibility (tested with Codex 0.162.1) or omit the flag. The gateway allows 32 template creation attempts per run; restarting forgets references but does not remove native records. Manage old templates in Codex; do not resume them as conversations.

`x-cliweave-cache-prefix: created|shared` describes the template, not a cache hit. Both launches can report `x-cliweave-thread: fresh`. Compare `turn.completed.usage.cached_input_tokens` with `input_tokens` on each run. The provider decides whether to reuse a prefix. Test isolation with `python -m pytest tests/test_codex_prefix.py tests/test_account_cli.py`.

### Codex thread reuse

On registry routes, a nonblank `x-claude-code-session-id` enables reuse automatically. Send `x-cliweave-thread-reuse: 0` on every request to disable it, including tool results. Reuse retains the ephemeral CLI process and native context after a completed turn even without Responses `store: true`.

Other clients can run `cliweave front --client codex --model YOUR_CODEX_ALIAS --reuse-thread` or send `x-cliweave-thread-reuse: 1` with a stable `x-session-id` or another frontend session identifier from the routing sources above. Use a unique ID per conversation and send full visible history as usual. A cache key alone never enables reuse.

The registry rechecks routing, account eligibility and policy before each new user turn. Only a matching owner, account registration, egress mode, configured node and node pool, model, controls, tools and visible history can continue a completed thread. Switching egress mode or changing the pool for a random-egress account forces a fresh process on its next user turn; it does not interrupt a pending tool call. The gateway verifies a digest of prior messages including the last assistant reply, then sends only the new text messages via [Codex app-server](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md) `turn/start`, not a provider SDK or a second model request. Edits, compaction by the caller or an unavailable thread cause a fresh start before submission. A failed submission is never replayed. Concurrent branches cannot claim the same thread. Interleaved histories under one owner can each resume their own thread. Even with identical messages and replies, distinct effort levels, output limits, tool choices or tool catalogs occupy separate slots. Switching back can resume the matching branch if it is still available. The pool keeps at most four idle threads within the session budget and evicts the least recently used idle thread first. Threads expire after 600 seconds or the configured timeout, whichever is shorter. Restart discards idle state.

While a tool is pending, the same session can send a single user message containing only the matching `tool_result`. The gateway extends the saved history digest without needing the earlier messages again. If you include other messages, send the full history. For the **next user turn**, include the full visible history, including the original call, result and assistant reply. Object key order in tool arguments may change; array order and values must not. For a completed `tool_result` without `status`, omitting `is_error` and sending `is_error: false` mean the [same successful result](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/types/tool_result_block_param.py). Switching from Messages to Chat or Responses can add that default without forcing a history replay. Changing success to failure still starts a fresh thread. Run `python -m pytest tests/test_turn_cache.py -k tool_result_preserves` to check these cases without inference.

Inspect `x-cliweave-thread` for `fresh`, `continued` (pending tool) or `reused` (next user turn), and `/health` for `idle_threads`. These are not provider cache hits. To check branch reuse, alternate two independent text histories under one session ID with identical controls, appending each assistant reply to its own history before the next question. With two free slots and no eviction, expect `fresh`, `fresh`, `reused`, `reused`. Run `python -m pytest tests/test_turn_cache.py -k 'identical_history or interleaved_histories'` to exercise both branch patterns without inference.

### Measuring cache reads

Claude tool calls from one assistant message share a single usage report. The final response excludes counters already delivered with those calls. Codex forwards tools immediately with any counters already available. The [native sampling loop](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/turn.rs) can withhold usage until it receives tool results, so waiting for those counters would delay the very tools needed to produce them. Later cumulative reports can include previously unreported tokens; treat an individual response without cache counters as unknown. For a measurement window, subtract two snapshots of `GET /v0/management/usage` without resetting usage. Divide the summed change in `cache_read_input_tokens` by that in `cache_measured_input_tokens`; a zero denominator means unknown. Compare `cache_known_count` with `count` for coverage. Pre-upgrade and missing counters are excluded, not counted as misses. Compare matching workloads with and without reuse, including uncached input per completed task.

For Codex, the same management response includes `codex_turns`, a separate in-memory breakdown since service start. Compare two snapshots from the same process. Keys combine `fresh`, `created` or `shared` (empty template), or `reused` (live thread) with `full` or `deferred` (at least one description actually deferred). One completed native turn includes all its tool round trips. A restart clears this breakdown; resetting a single account's persistent usage does not. It spans accounts and models, so isolate comparable traffic before drawing conclusions.

- `completed`, `tool_calls` and `search_calls` count successful turns and their calls, including turns without usable token totals. The latter counts caller `ToolSearch` calls only.
- Token sums include only `measured` turns with usable native cumulative counters at both boundaries. Subtract snapshots first. Cache read share is `cached_input_tokens / input_tokens`; uncached input per measured turn is `(input_tokens - cached_input_tokens) / measured`. Coverage is `measured / completed`. A zero denominator means unknown. Do not add these totals to `data` or equate tokens with subscription quota.

`codex_rate_limits` on this endpoint shows the latest valid account-wide `codex` windows from [native app-server notifications](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md) for up to 256 recent registrations during this run. These passive observations neither submit inference nor replace routing quota. Check `checked_at` before comparing the same registration, window ID, duration and reset time. Missing windows are unknown. A reading may precede the last model response; a rounded percentage change may include other clients. It does not measure the quota charged to a particular turn.

Run `python -m pytest tests/test_cache_affinity.py tests/test_turn_cache.py tests/test_rpc_backends.py`. For Messages, divide total cache reads by total uncached input plus reads and cache creation. Report missing usage separately; tool events may precede native counters. For Responses, cached tokens are already included in input.

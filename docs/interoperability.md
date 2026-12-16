# Native client interoperability

## Goals and boundaries

The caller owns the interface, tools, and approvals independently of the model provider. Local native Claude Code, Codex, or agy processes perform inference. CliWeave does not extract, copy, or proxy subscription tokens. An official connection does not imply endorsement, policy exemptions, or freedom from account restrictions.

Authorized path: frontend HTTP request → protocol normalization → model alias and account selection → native client → text/tool relay → frontend approval and execution → results returned to the same native process. Only an explicit successful terminal state completes a request. Started requests are not automatically replayed across accounts or backends after failure.

Accounts reference native configuration directories, not tokens. Default accounts reuse existing native directories; isolated accounts start with separate directories and sign in through official clients. Never import one provider's tokens into another provider. Removing a registration preserves native credentials. Account status, inference success, and quota are separate observations, reported as unknown when evidence is missing.

## Design references and choices

- [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI), MIT: references for multi-protocol entry points, aliases, account enable/disable, separate management/inference authentication, streaming errors, and usage. OAuth/token proxying, automatic replay, and subscription credential import implementations are not reused.
- [CLI Proxy API Management Center](https://github.com/router-for-me/Cli-Proxy-API-Management-Center): references for sidebar organization, account filters/bulk actions, and quota windows. CliWeave retains its own visual design and authentication boundaries without copying branding or credential handling.
- [Claudex](https://github.com/vexxvakan/claudex): reference for Messages → Codex app-server with caller-owned tools. This project retains its Python implementation and independent account registration without bundling client binaries.
- [proxy-acpx-x](https://github.com/clonn/proxy-acpx-x), MIT: reference for native CLI/ACP process boundaries. A Chat wrapper alone cannot provide stateful tool interoperability, so it is not adopted directly.
- [Codex app-server](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md): locally generated JSON schemas verify dynamic tool and turn protocols without reading authentication files.
- [ACP](https://agentclientprotocol.com/): reference for agy authentication, model selection, streaming, and permission interactions. Allow only registered relay tools without business side effects; reject other native tool operations.

## Native model discovery

Use `cliweave account models local-codex` or `cliweave account models local-agy` to inspect the native catalog. Add `--register` to create provider/model routes, or use **Model routes** in the console. A catalog is not evidence of successful inference.

- Codex app-server: follow opaque `model/list` cursors until `nextCursor` is null or absent. Reject invalid or repeated cursors instead of registering a partial catalog.
- agy ACP v1: discover flat and grouped `category: model` entries from [session config options](https://agentclientprotocol.com/protocol/v1/session-config-options), preserving additional legacy `models.availableModels` entries. The model setting takes precedence for the default. This is an ACP **backend**, not a private agy frontend proxy.

`python -m pytest tests/test_rpc_backends.py -k discovery` uses synthetic stdio processes to verify discovery, route creation, Responses streaming, a caller-owned tool round trip and failure on a cursor loop.

## Streaming protocol contract (0.3.1)

Adapt the existing converter without introducing a parallel session or retry mechanism. Verify fields against [Anthropic streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) and the official OpenAI SDK's [tool argument completion events](https://github.com/openai/openai-python/blob/main/src/openai/types/responses/response_function_call_arguments_done_event.py) and [text completion events](https://github.com/openai/openai-python/blob/main/src/openai/types/responses/response_text_done_event.py). These are protocol references, not reused provider authentication implementations.

- Merge `message_start.usage` and later `message_delta.usage` field by field. Later values are cumulative snapshots, not additions. Output-only updates must preserve input/cache counts. Usage-only message deltas must preserve known stop reasons.
- Maintain source block indices separately from Responses output indices and Chat tool indices. added, delta, done, and final output share item IDs; call IDs stay unchanged. Preserve original tool argument JSON across delta/done/final without reformatting at completion. Retain initial input when no JSON delta arrives.
- Emit success or incomplete only after message start, all blocks close, an expressible stop reason, and `message_stop`. Duplicate blocks, deltas after closure, non-object tool inputs, conflicting terminal states, and disconnects produce errors, not successful stored history. `max_tokens` maps to Responses incomplete and Chat length even when tool calls exist, never normal tool_calls completion.
- SSE handles chunked UTF-8, CRLF, comments, and unknown independent events. Size limits apply per frame, not HTTP transport chunk. Unknown blocks/deltas are not presented as tool JSON; fail explicitly when faithful conversion is impossible. Responses failed uses native `code` / `message` error shapes. With Chat include_usage, ordinary chunks have null usage, followed by a cumulative usage chunk with empty choices.
- Reordering an active tool catalog or changing only `cache_control` is not a permission change and allows continuation. Schema, tool set, or choice changes remain rejected without consuming pending calls. Do not remove choice checks: relaxing HTTP validation cannot update the allowlist of an already-running official process.

Regression entry point: `python -m pytest tests/test_native_stream_contract.py tests/test_catalog_continuation.py`. Independently constructed official-shaped events do not depend on this project's SSE producer. HTTP tool round trips also verify that catalog reordering creates no new session. These tests do not establish support for every real client combination or recovery of an original failed user session.

Native CLI events currently expose only text and client tools. Hidden reasoning/signatures, native parallel batches, asynchronous running tools, and multimodal content lack end-to-end lossless mapping. Handling multiple tool blocks in one upstream message does not establish native parallel-batch exposure in every backend. Unknown stop reasons, including unsupported pause_turn, are never silently treated as completed.

## Input controls and merged side questions (0.3.2)

- New top-level text after tool results may share user content with tool_result. Read-only snapshots still require empty tools or choice none, fully paired latest tool calls, and a non-empty top-level new question. Text inside result blocks is not a side question. A separate read-only execution preserves main-session pending calls, waiters, process, and lock. This aligns with Orchestra's merged-message fix in both the standalone service and plugin helpers.
- Chat `reasoning_effort` and Responses `reasoning.effort` map to output_config.effort. Conflicting values, invalid types, and unknown levels are rejected. Codex passes effort to native turn/start. Claude accepts only low/medium/high/xhigh/max levels wired into its CLI. agy does not accept separate effort overrides; select a catalog model with a declared reasoning level. Unsupported levels fail before authentication or startup rather than silently using defaults.
- temperature, top_p, top_k, and non-empty stop/stop_sequences have no verified native forwarding path. HTTP returns 400 and plugin start returns unsupported_request_option. Omitted/null values and empty stop lists remain allowed because they do not override behavior. Prompt suggestions cannot substitute for native sampling or stop controls. Remove the restriction only after wiring actual native controls and testing consumption.
- Under [OpenAI function calling](https://developers.openai.com/api/docs/guides/function-calling), strict and custom grammar constrain generation; post-generation JSON Schema validation or descriptive prompts are not substitutes. Explicit strict true and grammar requests are rejected before startup. Non-strict function and plain-text custom tools remain supported. Interface compatibility does not reproduce every provider default or generation guarantee.
- Anthropic asynchronous tool status running is not an empty completed result. Tool-result status extensions currently return unsupported_async_tool_result and preserve pending calls. Remove this restriction only after implementing the asynchronous lifecycle.
- Running native processes have no verified dynamic update path for system (including ordered developer/system history), max_tokens, or effort. Changing these during tool continuation returns continuation_control_changed without sending results or consuming pending calls; restoring the original controls allows completion. Equivalent system strings and text blocks are interchangeable, without false rejection for cache hints. New read-only snapshots execute independently and are not bound by main-process control values. This explicit limitation differs from native HTTP; per-turn overrides are not claimed to work.

Verify with `python -m pytest tests/test_request_controls.py tests/test_readonly_isolation.py`. The latter uses actual synthetic Codex stdio subprocesses: PID, waiter, and main-task pending calls remain unchanged across merged side questions, and original results still continue normally. No real model calls or user business replays occur.

## Historical turns and native exit (0.3.3)

- Following [Anthropic SDK same-role turn semantics](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/types/message_create_params.py) and [OpenAI function calling output history requirements](https://developers.openai.com/api/docs/guides/function-calling), assemble Responses message/function_call items and consecutive Chat assistant messages into one logical turn. After basic shape validation, `cliweave.protocols.coalesce_messages(messages)` returns a new list without modifying source messages or content lists; text, call IDs, arguments, and ordering stay unchanged. All three HTTP entry points share this rule. Consecutive pure tool results may merge, but new user questions remain separate and system/developer/user boundaries are preserved. Other hosts must consume this function at their own entry points; installing the dependency alone does not wire the host.
- [Official Claude Code stream-json contract](https://code.claude.com/docs/en/headless#stream-responses) specifies one JSON object per line, possible notifications after result, and non-empty parent_tool_use_id for subagent messages. Model backends must not launch subagents. Do not hide protocol errors by ignoring such messages or relaxing permissions.
- result no longer triggers a fixed five-second exit wait. Continue bounded stdout reads within the session timeout so system notifications cannot fill pipes and block exit. Emit done only with actual exit code 0, subtype success, is_error false, no permission_denials, and no aborted_streaming/aborted_tools cancellation markers. New assistant/user/stream_event/result events or policy denials after result fail explicitly. Do not discard later turns to claim completion. Timeout remains failure; killing a process does not create success, and tasks are not replayed.
- Protocol errors include safe diagnostic_stage and exception_type fields. Logs contain only fixed branch labels and built-in exception class names, not content, raw exceptions, accounts, IDs, or stderr. Labels: stdout_read, line_limit, non_json, event_shape, parent_tool, stream_event, assistant_message, user_message, rate_limit_info, post_result_event, exit_wait, exit_wait_timeout. Exit-wait timeout uses native_exit_timeout; other structural failures remain native_protocol_error. These diagnostics locate future failures, not the cause of historical production 502s without recorded branch evidence.

Verify in batches of at most three files: `python -m pytest tests/test_assistant_turn_history.py tests/test_native_event_errors.py tests/test_bridge.py`. Cases cover side-question isolation at three entry points, immutable/idempotent history, actual synthetic CLI exit delayed by 5.2 seconds, notification tails larger than pipe capacity, exit timeout, malformed-event privacy, nonzero exit, and cancellation. Tests neither call real models nor replay user business. Production host integration and real-request acceptance are recorded separately.

## Acceptance criteria

1. Messages, Responses, and Chat requests route to three explicitly configured native backends; reject unsupported input before startup.
2. Text deltas and tool calls/results preserve IDs, ordering, and session affinity; failures never return successful terminal states.
3. Persist accounts and model routes with isolated native directories. Enable/disable/removal preserves active sessions. SQLite stores no prompts or credentials. Responses briefly caches visible history in bounded memory only with explicit `store: true`.
4. Management and inference use separate keys. Bind only to loopback and bound request bodies, active sessions, and timeouts.
5. Synthetic native processes cover protocols and failures; real client acceptance is recorded separately. Untested real paths cannot be marked production successes.

Basic compatible interfaces do not establish support for CPA WebSocket, audio/video, full multimodal input, remote multi-tenancy, or lossless hidden-state migration. agy is a native backend; its private frontend protocol is not a generic Gemini HTTP protocol.

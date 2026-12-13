# 原生客户端互通

## 目标与边界

调用方的界面、工具、审批与模型提供方解耦。推理由本机原生 Claude Code、Codex 或 agy 进程完成；CliWeave 不提取、复制或代理它们的订阅令牌。官方链路不代表官方认可、政策豁免或零封禁风险。

合法路径：前端 HTTP 请求 → 协议归一化 → 模型别名与账号选择 → 原生客户端 → 文本/工具中继 → 前端审批执行 → 同一原生进程接收结果。只有明确成功终态才能完成请求。已启动的请求失败后不跨账号或后端自动重放。

账号是原生配置目录的引用，而非令牌。默认账号沿用已有原生目录；新增隔离账号先创建独立目录，再在官方客户端内登录。禁止把一个供应商的令牌导入另一个供应商；移除登记不删除原生凭据。账号状态、推理成功、额度分别表示，缺少证据时为 unknown。

## 设计参考与选择

- [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI)，MIT：参考多协议入口、模型别名、账号启停、管理与推理鉴权分离、流式错误和使用统计；不复用 OAuth/token 代理、自动重放或订阅凭据导入实现。
- [CLI Proxy API Management Center](https://github.com/router-for-me/Cli-Proxy-API-Management-Center)：参考侧栏、账号筛选/批量操作和额度窗口的产品组织；保留本项目独立视觉与认证边界，不复制品牌或凭据处理。
- [Claudex](https://github.com/vexxvakan/claudex)：参考 Messages → Codex app-server、调用方自持工具的路径；本项目保留 Python 实现和独立账号注册，不捆绑其客户端二进制。
- [proxy-acpx-x](https://github.com/clonn/proxy-acpx-x)，MIT：原生 CLI/ACP 作为进程边界的参考；仅有 Chat 包装不能满足有状态工具互通，因此不直接套用。
- [Codex app-server](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md)：以本机生成的 JSON schema 校对动态工具与回合协议，不读取认证文件。
- [ACP](https://agentclientprotocol.com/)：agy 的认证、模型选择、流和权限交互依据；仅允许已注册且无业务副作用的中继工具，拒绝其他原生工具操作。

## 流式协议契约（0.3.1）

直接改造现有转换器，不引入另一套会话或重试机制。依据 [Anthropic streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) 与 OpenAI 官方 SDK 的 [工具参数完成事件](https://github.com/openai/openai-python/blob/main/src/openai/types/responses/response_function_call_arguments_done_event.py)、[文本完成事件](https://github.com/openai/openai-python/blob/main/src/openai/types/responses/response_text_done_event.py) 校对字段；这些是协议参考，不复用供应商认证实现。

- `message_start.usage` 与后续 `message_delta.usage` 按字段合并。后续值是累计快照，不相加；只更新 output 的增量不能抹去 input/cache。usage-only 的 message delta 不清空已知 stop reason。
- 源内容块索引与 Responses output index、Chat tool index 分开维护。added、delta、done 与最终 output 使用同一 item ID；call ID 不变。工具参数的原始 JSON 字符串在 delta/done/final 保持一致，不在结束时重新排版；没有 JSON delta 时保留起始 input。
- 只有消息已开始、所有内容块关闭、有可表达的终止原因且收到 `message_stop` 才发成功或 incomplete 终态。重复块、关闭后增量、非对象工具输入、冲突终态、断流都发错误，不保存为成功历史。`max_tokens` 对应 Responses incomplete 与 Chat length，即使已有工具调用也不改成正常 tool_calls 完成。
- SSE 支持分块 UTF-8、CRLF、注释、未知独立事件；大小限制按帧而非 HTTP transport chunk 计算。未知内容块/增量不冒充工具 JSON，无法保真表达时明确失败。Responses failed 使用原生错误对象形状 `code` / `message`；Chat 请求 include_usage 时普通块 usage 为 null，最后另发空 choices 的累计用量块。
- 活动工具目录只改变排列或 `cache_control` 不算权限改变，可续接原会话；schema、工具集合或 choice 改变仍拒绝，且不消费 pending。不能直接删除 choice 检查：官方进程启动时的 allowlist 不能靠放宽 HTTP 校验更新。

回归入口：`python -m pytest tests/test_native_stream_contract.py tests/test_catalog_continuation.py`。测试输入是独立构造的官方形状事件，不依赖本项目 SSE 生产器；另以 HTTP 工具往返验证目录重排不产生新会话。它们不证明所有真实原生客户端组合或原用户故障会话已恢复。

原生 CLI 到内部事件目前只公开文本与客户端工具；隐藏推理/签名、原生并行批次、异步工具 running 状态和多模态尚未实现端到端无损映射。转换器能处理一个上游消息中的多个工具块，不等于所有原生后端都已按原生批次暴露并行工具。未知终止原因（包括尚未适配的 pause_turn）不静默当成 completed。

## 输入控制与合并侧问（0.3.2）

- 工具结果之后的顶层新文本可以与 tool_result 同属一个 user content。只读快照仍要求 tools 为空或 choice none、最新工具调用完整配对且存在非空顶层新问题；结果块内部文本不算侧问。它创建独立只读执行，不消费主会话 pending、不唤醒 waiter，也不改变主进程或锁。修复对齐 Orchestra 的合并消息修复，独立服务与插件辅助函数不再遗留旧判定。
- Chat `reasoning_effort` 与 Responses `reasoning.effort` 映射到统一 output_config.effort；冲突值、错误类型与未知级别明确拒绝。Codex 向原生 turn/start 传 effort；Claude 仅接受其 CLI 已接入的 low/medium/high/xhigh/max；agy 暂不接受独立 effort 覆盖，应选择原生目录中已声明思考级别的模型。请求级别不支持时，在认证或进程启动前失败，不悄悄用默认级别。
- temperature、top_p、top_k、非空 stop/stop_sequences 尚无已验证的原生透传路径，因此 HTTP 返回 400，插件 start 返回 unsupported_request_option。省略/null 以及空停止列表没有覆盖效果，仍可使用。不能把提示词建议冒充原生采样或停止控制。移除该限制的条件是接入真实原生控制并有消费测试。
- 按 [OpenAI function calling](https://developers.openai.com/api/docs/guides/function-calling)，strict 参数与 custom grammar 都约束模型生成，不能降级成生成后的 JSON Schema 校验或描述提示。本轮对显式 strict true、grammar 请求在启动前报不支持；非 strict function 和纯文本 custom 工具保留。接口兼容不代表复现供应商所有默认值或生成保证。
- Anthropic 异步工具 status running 不能当作空的已完成结果；目前对工具结果 status 扩展明确返回 unsupported_async_tool_result，保留 pending，待异步生命周期真正实现后再解除。
- 活动原生进程尚无已验证的 system（含有序历史中的 developer/system）/max_tokens/effort 动态更新路径。工具续接若改变这些值，返回 continuation_control_changed，结果不发送、pending 不消费；恢复原控制值仍可完成原回合。system 的字符串与等价文本块可互换，不因缓存提示差异误拒绝。新的只读快照是独立执行，不受主进程控制值限制。这是相对原生 HTTP 的明确限制，不假装逐轮覆盖已经生效。

复验：`python -m pytest tests/test_request_controls.py tests/test_readonly_isolation.py`。后者包含真实合成 Codex stdio 子进程：合并侧问前后 PID、waiter 与主任务 pending 不变，原主结果仍可正常续接。它不是调用真实模型或重放用户业务。

## 历史回合与原生退出（0.3.3）

- 按 [Anthropic SDK 的同角色回合语义](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/types/message_create_params.py) 与 [OpenAI function calling 的完整 output 回填约定](https://developers.openai.com/api/docs/guides/function-calling)，Responses 的 message/function_call 项目和 Chat 的连续 assistant 消息须先组装成同一逻辑回合。`cliweave.protocols.coalesce_messages(messages)` 在基本消息形状校验后使用，返回新列表，不修改源消息或内容列表；文本、调用 ID、参数和原顺序不变。所有三个 HTTP 入口共享该规则。连续纯工具结果可以合并，但不把结果后的新 user 问题吞进结果消息，也不跨 system/developer/user 边界。其他宿主须在自己的入口消费此函数，单纯安装依赖不等于宿主已接线。
- [Claude Code 官方 stream-json 契约](https://code.claude.com/docs/en/headless#stream-responses) 明确每行是 JSON 对象，result 后还可能有通知，子代理消息通过非空 parent_tool_use_id 区分。保持模型后端不能自行启动子代理的红线，不靠忽略这些消息或放宽权限修复协议错误。
- result 不再触发写死的五秒退出等待：在会话既有 timeout 内继续有界读取 stdout，避免系统通知填满管道阻塞退出。只在实际退出码为 0、subtype success、is_error false、没有 permission_denials 且没有 aborted_streaming/aborted_tools 取消标记时发 done。result 后若出现新 assistant/user/stream_event/result 或策略拒绝，明确失败，不丢弃后续回合冒充完成。超时仍为失败，不杀进程后伪造成功，也不重放任务。
- 协议异常的 error 对象增加安全字段 diagnostic_stage 和 exception_type；日志只写固定分支标签与内建异常类名，不写正文、原始异常、账号、ID 或 stderr。分支标签：stdout_read、line_limit、non_json、event_shape、parent_tool、stream_event、assistant_message、user_message、rate_limit_info、post_result_event、exit_wait、exit_wait_timeout。退出等待超时为 native_exit_timeout，其余结构异常保持 native_protocol_error。该诊断能定位后续故障，不能倒推此前未记录分支的生产 502 根因。

复验（每批不超过三个文件）：`python -m pytest tests/test_assistant_turn_history.py tests/test_native_event_errors.py tests/test_bridge.py`。包含三入口侧问隔离、源历史不变与幂等性、真实合成 CLI 的 5.2 秒延迟退出、大于管道容量的系统通知尾流、退出超时、坏事件隐私检查、非零退出与取消终态。测试不调用真实模型、不重放用户业务；生产宿主集成与真实请求验收独立记录。

## 本轮验收

1. Messages、Responses、Chat 请求可路由到显式配置的三类原生后端；不支持的输入须在启动前拒绝。
2. 文本增量流与工具调用/结果保留 ID、顺序和会话亲和性；失败不返回成功终态。
3. 账号与模型路由持久化，原生目录隔离，启停/删除不修改正在执行的会话，SQLite 不保存提示词或凭据；Responses 仅在显式 `store: true` 时短期缓存可见历史到有界内存。
4. 管理接口与推理接口使用不同密钥；只监听 loopback；限制请求体、活动会话和超时。
5. 合成原生进程覆盖协议/故障，真实客户端验收另行记录；未真实跑通的路径不能标记上线成功。

CPA 的 WebSocket、音视频、完整多模态、远程多租户、无损隐藏状态迁移不因本轮存在基本兼容接口而自动获得支持。agy 是原生后端；其私有前端协议不能冒充普通 Gemini HTTP 协议。

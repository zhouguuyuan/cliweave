# CliWeave

**官方 CLI 自持认证，前端自持工具和审批。不是订阅凭据反向代理。**

CliWeave 把未修改的原生 CLI 连接、登录流程、进程清理和模型回合桥抽成独立 MIT 工具。Claude 模型桥可作为本机 Anthropic Messages 上游，也可作为 Orchestra 的进程内插件。Codex/Gemini 提供原生终端接入；不声称已实现它们到 Messages 的模型桥。

## 与传统反代的区别

- 模型请求由未修改的官方 CLI 发往其官方服务；CliWeave 不读取认证文件、不提取或复制订阅令牌，不自行实现供应商 OAuth。
- Claude 桥清除子进程继承的 API 网关绑定，保留 HOME、CLAUDECODE、原生权限和托管策略；不使用 `--bare`、忽略规则或跳过权限开关。
- 原生业务工具关闭，只允许无业务副作用的 MCP 工具中继。真实 Read/Bash 等请求回到调用方，由调用方审批、执行，再把结果交回同一个原生进程。
- 不自动换账号、重试已执行工具或启用付费后继。明确额度拒绝且本轮尚无内容/工具输出时，独立服务返回 429，由宿主网关的既有池策略决定下一目标。中途错误通过 SSE error 暴露，不拼接另一个模型的输出。

**这不是官方产品或背书，不保证账号安全、条款适用性或零封禁风险。** 官方 CLI 的订阅和使用政策仍然适用；使用前自行确认组织及供应商许可。不要把这个工具用于规避原生限制。

## 安装

要求 Python 3.11+、POSIX/Linux、已独立安装的官方 CLI。本项目不捆绑或重新许可供应商客户端。

```bash
# 在源码目录安装；仅原生终端接入不需要 server extra
python -m pip install '.[server]'
cliweave --version
cliweave connect --channel claude-official --status
# 尚未登录时显式进入官方登录；不会向 CliWeave 粘贴令牌
cliweave connect --channel claude-official --login
```

已有原生登录继续使用；`--status` 只确认安装/认证，不证明额度、推理或业务成功。

```bash
cliweave connect --channel claude-official --cwd /path/to/project --model claude-opus-5-5
cliweave connect --channel codex-official --cwd /path/to/project
cliweave connect --channel gemini-native --cwd /path/to/project
```

`claude-native`、`codex-native` 和 `gemini-native` 沿用用户自己的原生配置，**不证明它们实际连接的是官方地址**；强制官方连接只适用于明确标为 `*-official` 的渠道。

## 独立部署

```bash
cliweave serve --host 127.0.0.1 --port 47321 --model claude-opus-5-5 --max-sessions 4
curl -4 http://127.0.0.1:47321/health
curl -4 http://127.0.0.1:47321/v1/models
curl -4 http://127.0.0.1:47321/v1/messages \
  -H 'content-type: application/json' \
  -d '{"model":"claude-official","max_tokens":64,"stream":true,"messages":[{"role":"user","content":"只回复 OK"}]}'
```

最后一个请求会真实消耗原生额度；健康和模型目录请求不会。服务仅监听 loopback，不带公网认证或 TLS，**不要直接暴露到公网或多租户网络**。服务可由现有 systemd/容器进程管理器启动；官方 CLI 的安装、登录和允许的数据出口须由部署者配置，不复制个人凭据进镜像。

### 适配其他网关

把 `http://127.0.0.1:47321/v1` 配为 Anthropic Messages 上游。支持文本、客户端工具、`tool_choice`、普通 JSON 和 SSE；不是完整 Anthropic API 实现。网关须把全部有序历史、工具定义与结果传回，并透传工具 ID。元数据 `metadata.user_id` 或 `x-session-id` 若提供，应在工具续接中保持一致。

额度回退由宿主管理；只在本轮未输出时处理明确的 429，不对认证、权限、中途 SSE error 或未知终态自动重放。只配置原来已授权的目标，不因桥接加入新的付费渠道。

### Orchestra 插件

CliWeave 提供 `orchestra.native_backends` 的 `claude-official` entry point 和 `cliweave.orchestra.ClaudeBridgeSession`。Orchestra 保留池、费用准入、HTTP 后继及工具执行；插件只持有原生连接和回合。

安装 CliWeave wheel 与支持该插件的 Orchestra 版本，然后在实例候选配置中设置：

```yaml
settings:
  native_claude_bridge: true
```

使用实例既有的 `orchestra publish` 流程发布，不直接覆盖运行配置。默认 `orchestra super` 将前端连接到完整 Super 池；显式 `--target`/`--channel` 仍是单目标入口。未启用开关时，不把 CLI-only 目标冒充可用 HTTP 模型。

## 会话边界与恢复

- CLI 进程在一次对话的连续工具轮之间保留；流断开、错误、最终退出或等待工具超时会清理自有进程组及临时 socket。
- `toolu_cw_` ID 必须匹配存活会话。进程重启后拒绝这些未完成工具结果，不重新启动任务来伪装无缝恢复。
- 已完成的外部工具历史可以导入，但这是有序文本/JSON 历史导入，不是隐藏推理状态、原始 Messages 字节或缓存状态迁移。
- 暂不接受直接图片、文档、音频、视频历史；不把 base64 文本化冒充视觉成功。独立服务不实现供应商服务端工具，宿主可注入自己的明确适配器。
- 不支持跨进程共享会话；负载均衡须对活动工具轮保持同实例亲和。不要在活动原生工具轮中重启服务。
- 原生 CLI 对 hooks、托管权限或组织策略的拒绝会保留，不使用其他账号/后端绕过。

## 性能与验证

采用真正的 stream-json → SSE 增量转换、同进程工具续接、局部 Unix socket 与异步管道排空，不在每个工具轮重复启动 CLI。没有凭空声称吞吐或加速倍数：首次响应仍包含官方 CLI 启动与供应商推理延迟，历史导入也有 token 成本。运行时实际返回模型未知时不从配置猜测。

```bash
python -m pip install '.[server,dev]'
python -m pytest -q tests/test_native_connections.py tests/test_process.py tests/test_claude_tool_relay.py
python -m pytest -q tests/test_bridge.py tests/test_server.py tests/test_cli.py
python -m build
```

测试使用合成 CLI/事件，不消耗真实额度。真实生成和当前前端切换需要另行验收；通过单元测试不代表已上线。

## 来源与许可

MIT；保留抽取自 Orchestra 的原有版权与来源，详见 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。供应商 CLI、账号、模型和商标不属于本项目。

设计参考：
- [Claude Code headless](https://code.claude.com/docs/en/headless)：官方增量事件和原生 CLI 参数。
- [模型配置](https://code.claude.com/docs/en/model-config)：原生模型与 fallback 边界；原生 fallback 不等同于跨网关额度池。
- [LLM gateway](https://code.claude.com/docs/en/llm-gateway)：前端 Messages 接入方式。
- [MCP](https://modelcontextprotocol.io/specification/2025-06-18)：标准工具声明/调用；不采用提取凭据或跳过权限的包装方式。

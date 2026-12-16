# CliWeave

**保留熟悉的编程前端，连接你选择的原生模型会话。**

[快速开始](#安装) · [工作原理](#原生会话调用方工具) · [集成 API](docs/plugins.md) · [参与贡献](CONTRIBUTING.md) · [English](README.md)

CliWeave 通过本机未修改的 **Claude Code、Codex、agy** 原生客户端提供模型后端，向前端开放 **Anthropic Messages、OpenAI Responses、Chat Completions** 文本和客户端工具接口。Claude Code/Codex 前端可按模型别名选择不同原生后端，保留前端工具和审批。支持原生账号目录登记、隔离登录、标签与权重、批量启停、原生额度窗口、本地状态清除、模型路由、请求开始前的账号选择、使用统计与本机 Web 控制台。

模型请求沿原生 CLI 会话发送，工具调用交回使用者熟悉的前端。Gemini CLI 当前支持原生终端接入；agy 提供模型后端，前端兼容范围见 [互通设计](docs/interoperability.md)。

## 原生会话，调用方工具

- 模型请求由未修改的官方 CLI 发往其官方服务；CliWeave 不读取认证文件、不提取或复制订阅令牌，不自行实现供应商 OAuth。
- Claude 桥清除子进程继承的 API 网关绑定，保留 HOME、CLAUDECODE、原生权限和托管策略；不使用 `--bare`、忽略规则或跳过权限开关。
- 原生业务工具关闭，只允许无业务副作用的 MCP 工具中继。真实 Read/Bash 等请求回到调用方，由调用方审批、执行，再把结果交回同一个原生进程。
- 同一别名可登记多个已授权的原生账号，只在新请求开始前轮换选择；请求一旦启动，失败后不换账号重放、不重试已执行工具、不启用付费后继。Claude 的结构化额度拒绝且本轮尚无输出时返回 429。agy 的文本额度警告不会当作成功或擅自升级为可重试 429。中途错误通过流式失败暴露，不拼接另一个模型的输出。

CliWeave 由社区独立维护。官方 CLI 的订阅条款、组织政策与原生权限继续适用；使用前请确认用途获得许可，账号风险由实际服务条款与使用行为决定。

## 安装

准备 Python 3.11+、POSIX/Linux、[uv](https://docs.astral.sh/uv/) 与独立安装的官方 CLI。供应商客户端遵循各自的安装方式与许可。

```bash
git clone https://github.com/zhouguuyuan/cliweave.git
cd cliweave
# 使用 uv 的隔离工具环境；仅原生终端接入可省略 server extra
uv tool install '.[server]'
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
# 另开终端；首次启动自动登记已安装客户端的默认原生目录，不读取其凭据
cliweave account list
cliweave account models local-codex --register
cliweave account models local-agy --register
curl -4 http://127.0.0.1:47321/health
```

浏览器打开 `http://127.0.0.1:47321/`，使用启动时提示的 `management.key` 连接本机控制台。状态目录默认是 `$XDG_DATA_HOME/cliweave`（通常 `~/.local/share/cliweave`），可用 `CLIWEAVE_HOME` 或 `--home` 指定。管理密钥和推理密钥分别在 `management.key`、`client.key`，权限为 `0600`；控制台不把密钥持久化到浏览器。客户端请求使用 `Authorization: Bearer <client.key内容>` 或 `X-Api-Key`；管理接口只接受另一把管理密钥。

```bash
# 选择实际登记的模型别名；仅改本次进程，不覆盖共享配置
cliweave route list
cliweave front --client claude --model codex/gpt-5.6-luna --cwd /path/to/project
cliweave front --client codex --model claude-official --cwd /path/to/project
# 单轮入口同样经过原生前端
cliweave front --client claude --model codex/gpt-5.6-luna --print --prompt '只回复 OK'
```

模型名称须来自账号自己的模型目录，不保证上述示例模型对所有账号可见。生成请求会真实消耗原生额度；健康、网关模型目录和原生模型目录查询不提交推理。服务仅监听 loopback，虽有独立网关鉴权，仍没有公网 TLS、多租户隔离或公网部署保障，**不要直接暴露到公网或多租户网络**。服务可由既有进程管理器启动；原生客户端安装、登录和数据出口由部署者配置，不复制个人凭据进镜像。

### 账号管理

```bash
# 新账号创建空的独立原生目录，然后由官方客户端登录
cliweave account add work-codex --provider codex --isolated
cliweave account login work-codex
cliweave account check work-codex
cliweave account models work-codex --register
# 也可登记已有原生配置目录，不读取或复制认证文件
cliweave account add work-claude --provider claude --directory /absolute/native/profile
cliweave route set coding --account work-codex --model gpt-5.6-luna
cliweave account disable work-codex
cliweave account enable work-codex
cliweave account quota work-codex       # 原生只读额度，不提交推理
cliweave account reset-state work-codex # 仅清本地错误、冷却和路由计数
cliweave account reset-usage work-codex # 仅清所选账号的本地聚合统计
cliweave account remove work-codex
```

支持 `claude`、`codex`、`agy`。同一供应商的默认目录只能登记一次，不能把重复引用冒充多个账号。Claude 使用 `CLAUDE_CONFIG_DIR`，Codex 使用 `CODEX_HOME`，agy 使用原生 `--app-data-dir`；不改变宿主 HOME。删除登记同时移除路由，但不删除原生目录或退出登录。启停不影响已开始的工具会话。`check` 不验证推理/额度；agy 没有只读登录状态命令时明确返回 unknown，不触发交互登录。

控制台提供账号搜索/标签/供应商筛选、编辑优先级与权重、每批最多 100 个账号的原子启停/移除/本地重置，以及逐账号只读额度刷新。认证观测与额度超过 5 分钟会标记过期/未知；历史生成成功单独显示时间，不冒充当前可用。停用、供应商明确禁止普通用量及有效账号级耗尽窗口不会被新请求选中。新请求按优先级与使用次数/权重选择；不因单个模型窗口耗尽擅自封锁整个账号。

额度来源不同：Codex 使用原生 `account/rateLimits/read`；默认 agy 使用 `agy usage --json`，独立 agy profile 暂无已验证的只读入口；Claude 使用真实回合的结构化 `rate_limit_event` 观测，没有已验证的主动只读查询。未知百分比不画成满额或空额；刷新失败保留旧窗口及失败标记。供应商重置时间/可用 reset credits 只展示，不兑换。**清除本地状态不会重置供应商额度，也不会重新启用停用账号。**

管理 API 位于 `/v0/management`：`accounts` 列表/登记、账号 PATCH 设置/DELETE 移除、`accounts/bulk`、`accounts/{id}/check`、`accounts/{id}/quota`、`accounts/{id}/models`、`routes` 配置、`overview`、`usage` 与 `capabilities`。管理 API 不接收订阅 token，不提供任意文件读取或任意命令执行。使用统计仅聚合账号、别名、结果和已报告 token；`known_usage_count` 区分未报告用量，不能把未知消耗解释成零。

### 适配其他网关

把 `http://127.0.0.1:47321/v1` 配为对应协议的上游，使用推理密钥：

| 接口 | 路径 | 内容 |
| --- | --- | --- |
| Anthropic Messages | `POST /v1/messages` | 文本、客户端工具、JSON/SSE |
| OpenAI Responses | `POST /v1/responses` | 文本、function/custom/namespace 客户端工具、增量 SSE |
| Chat Completions | `POST /v1/chat/completions` | 文本、function tools、JSON/SSE |
| 模型目录 | `GET /v1/models` | 仅已登记且存在启用账号的别名 |

不是完整供应商 API 实现。Claude 的 token 上限交给原生 CLI 设置；当前 Codex/agy 接口没有对应的精确输出 token 上限参数，`max_tokens`/`max_output_tokens` 仅作为模型指令提示，并通过 `x-cliweave-token-limit: advisory` 明示，不能把它当成硬性消费预算。超时和进程清理仍强制执行。Responses 的 custom 工具以 `input` 字符串中继，不自行校验 grammar。客户端可把完整有序历史、工具定义和结果传回，并透传工具 ID。Responses 也支持显式 `store: true` 后使用 `previous_response_id`：仅保存可见输入/输出的进程内历史，默认关闭，最长 900 秒、128 条、总计 32 MiB，可能提前逐出；重启即丢失。仅同会话所有者、同模型别名可续接，不继承本轮 instructions/工具配置，不保存隐藏推理或供应商缓存；未保存/已过期返回 409 `invalid_previous_response`。多账号模式下，`previous_response_id` 绑定原账号登记和原生模型。续聊新建进程时，原登记被删除（含同名重建）、停用、受限或模型变更会返回 409 `history_target_unavailable`，不改投其他账号；可在原目标恢复后、历史过期前重试。已等待工具结果的原进程仍可继续，但不接受其他目标的历史。此绑定不识别同一目录内手动换登的身份，也不覆盖客户端自行回传的完整历史。不支持服务端 conversation。`metadata.user_id`/`user` 或 `x-session-id` 若提供，工具续接中须保持一致。工具 ID、输出项 ID 与 SSE 顺序保留，不把失败流转成正常完成。

额度回退由宿主管理；只在本轮未输出时处理明确的 429，不对认证、权限、中途 SSE error 或未知终态自动重放。只配置原来已授权的目标，不因桥接加入新的付费渠道。

### Orchestra 插件

CliWeave 提供 `orchestra.native_backends` 的 `claude-official` / `codex-official` entry points、兼容的 `ClaudeBridgeSession` 和新的 `cliweave.orchestra.session_for`。Orchestra 保留池、费用准入、HTTP 后继及工具执行；插件只持有原生连接和回合。其他宿主可使用不依赖 FastAPI/Orchestra 的 [通用插件 API](docs/plugins.md)。

安装 CliWeave wheel 与支持该插件的 Orchestra 版本，然后在实例候选配置中设置：

```yaml
settings:
  native_cliweave_bridge: true # 需要包含多后端适配的 Orchestra；默认关闭
  # native_claude_bridge: true # 旧版开关仍仅开启 Claude，向后兼容
```

新宿主适配只接 `claude-official` / `codex-official`；agy 的 SeatMux 自动账号池继续由原宿主管理，不能偷换成本机默认账号。CliWeave 版本不能单独证明宿主已安装适配；部署前检查宿主版本及开关支持，不向旧运行配置盲目加入新开关。

使用实例既有的 `orchestra publish` 流程发布，不直接覆盖运行配置。默认 `orchestra super` 将前端连接到完整 Super 池；显式 `--target`/`--channel` 仍是单目标入口。未启用开关时，不把 CLI-only 目标冒充可用 HTTP 模型。

## 会话边界与恢复

- CLI 进程在一次对话的连续工具轮之间保留；流断开、错误、最终退出或等待工具超时会清理自有进程组及临时 socket。
- `toolu_cw_` ID 必须匹配存活会话。进程重启后拒绝这些未完成工具结果，不重新启动任务来伪装无缝恢复。
- 已完成的外部工具历史可以导入，但这是有序文本/JSON 历史导入，不是隐藏推理状态、原始 Messages 字节或缓存状态迁移。
- 复制主历史的只读侧问必须包含完整配对的工具历史、新的独立 user 文本，并清空工具或设置 `tool_choice: none`；它使用独立原生进程，不唤醒、消费或取消主工具会话。仅提交工具结果而没有新问题，不能借此重放丢失调用。
- 协议转换保留有序 developer/system、工具错误标记、namespace 工具选择、已报告缓存与 reasoning token；Chat `stream_options.include_usage` 支持最终用量块。UTF-8/SSE 截断或缺少原生成功终态时返回失败，不合成成功。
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

新增测试同样使用合成 CLI/事件，不消耗真实额度：

```bash
python -m pytest -q tests/test_accounts.py tests/test_rpc_backends.py tests/test_interoperability.py
python -m pytest -q tests/test_http_relay.py tests/test_account_cli.py
python -m pytest -q tests/test_quota_management.py tests/test_protocol_fidelity.py tests/test_plugin_contract.py
python -m pytest -q tests/test_readonly_isolation.py
```

v0.2 真实验收：**真实 Claude Code 前端 → CliWeave Messages/路由 → 原生 Codex app-server → `OK`** 全链路成功，退出码 0、`is_error=false`、无权限拒绝。Codex 原生动态工具往返成功；真实 Claude Code/Codex 前端也已通过合成后端完成协议消费。本机独立浏览器已验证控制台登录、账号登记、路由保存与手机宽度布局。Claude 原生额度拒绝、agy 原生额度警告阻断了相应真实生成验收；agy 警告 + `end_turn` 不得计作成功，并有针对性回归测试。模型目录、登录状态或合成测试通过不代表所有组合真实上线。

v0.3 增量验收：真实 Codex 后端通过 Responses `store: true` → `previous_response_id` 两轮流式请求，分别精确返回 `OK` / `DONE`，均有原生 token 用量；没有重试生成来排查界面问题。隔离浏览器通过额度读取、账号登记/编辑/筛选、批量停用/本地重置/显式启用、路由保存、统计数字和深色手机布局，无页面横向溢出或控制台异常。Orchestra 新适配通过合成 stdio 的同进程工具往返、正确渠道标记与旧开关回归；这不是生产部署证明。agy 的原生只读查询返回地区/资格拒绝，未绕过；Claude/agy 对应真实生成仍未通过本轮验收。

## 来源与许可

MIT；保留抽取自 Orchestra 的原有版权与来源，详见 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。供应商 CLI、账号、模型和商标不属于本项目。

设计参考：
- [Claude Code headless](https://code.claude.com/docs/en/headless)：官方增量事件和原生 CLI 参数。
- [模型配置](https://code.claude.com/docs/en/model-config)：原生模型与 fallback 边界；原生 fallback 不等同于跨网关额度池。
- [LLM gateway](https://code.claude.com/docs/en/llm-gateway)：前端 Messages 接入方式。
- [MCP](https://modelcontextprotocol.io/specification/2025-06-18)：标准工具声明/调用；不采用提取凭据或跳过权限的包装方式。

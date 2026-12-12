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

## 本轮验收

1. Messages、Responses、Chat 请求可路由到显式配置的三类原生后端；不支持的输入须在启动前拒绝。
2. 文本增量流与工具调用/结果保留 ID、顺序和会话亲和性；失败不返回成功终态。
3. 账号与模型路由持久化，原生目录隔离，启停/删除不修改正在执行的会话，SQLite 不保存提示词或凭据；Responses 仅在显式 `store: true` 时短期缓存可见历史到有界内存。
4. 管理接口与推理接口使用不同密钥；只监听 loopback；限制请求体、活动会话和超时。
5. 合成原生进程覆盖协议/故障，真实客户端验收另行记录；未真实跑通的路径不能标记上线成功。

CPA 的 WebSocket、音视频、完整多模态、远程多租户、无损隐藏状态迁移不因本轮存在基本兼容接口而自动获得支持。agy 是原生后端；其私有前端协议不能冒充普通 Gemini HTTP 协议。

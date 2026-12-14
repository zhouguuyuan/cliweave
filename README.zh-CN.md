# CliWeave

**保留熟悉的编程前端，连接你选择的原生模型会话。**

为 Claude Code、Codex 和 Antigravity 提供本机协议桥接，让工具与审批留在调用方。

[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)

[快速开始](#快速开始) · [工作原理](#工作原理) · [使用指南](docs/usage.zh-CN.md) · [参与贡献](CONTRIBUTING.md) · [English](README.md)

CliWeave 将兼容的编程前端与本机官方 CLI 会话连接起来，提供 Anthropic Messages、OpenAI Responses 和 Chat Completions 文本及客户端工具接口。模型沿原生客户端请求，工具由当前前端审批和执行，再将结果交回同一会话。

## 为什么选择 CliWeave

- **前端保持熟悉，后端按需选择。** 用模型别名连接已登记的 Claude Code、Codex 或 `agy` 后端。
- **工具仍在你的工作流里。** 文件和终端请求交回调用方，沿用其权限、审批与执行方式。
- **流式输出，连续工具轮。** 转换增量事件，保留工具 ID、有序历史、已报告用量及真实错误。
- **本机连接一处管理。** 在 Web 控制台维护账号目录、路由、可用的额度观测与聚合统计。
- **按集成需要使用。** 既可运行独立服务，也可接入[通用后端 API](docs/plugins.md) 或 Orchestra。

## 快速开始

准备 **Python 3.11+、POSIX/Linux、[uv](https://docs.astral.sh/uv/)**，以及独立安装的目标官方 CLI。

```bash
git clone https://github.com/zhouguuyuan/cliweave.git
cd cliweave
uv tool install '.[server]'
cliweave --version
cliweave serve --host 127.0.0.1 --port 47321
```

另开终端检查本机服务与已有路由：

```bash
curl -4 http://127.0.0.1:47321/health
cliweave account list
cliweave route list
```

打开 **http://127.0.0.1:47321/**，使用启动时提示的 `management.key` 连接控制台。管理与推理使用不同密钥，控制台仅在当前页面内使用密钥。

此时可检查服务、账号登记和模型路由。真正生成前，请完成官方登录并确认账号自己的模型目录；健康检查与登录状态分别验证，不替代实际生成结果。

### 连接第一个前端

以独立 Codex 账号为例：

```bash
cliweave account add work-codex --provider codex --isolated
cliweave account login work-codex
cliweave account models work-codex --register
cliweave route list
```

从实际输出中选择一个已登记别名，再启动前端：

```bash
cliweave front --client claude --model YOUR_REGISTERED_ALIAS --cwd /path/to/project
```

请替换别名与项目路径。此步骤会启动真实前端，可能消耗所选账号的模型额度。更多账号、模型和会话管理方式见[使用指南](docs/usage.zh-CN.md)。

## 工作原理

```text
编程前端 / 应用
       ↕ Messages · Responses · Chat Completions
   CliWeave 路由
       ↕ 原生会话与工具中继
   官方 CLI → 官方服务

工具请求 → 调用方审批 → 调用方执行 → 同一原生会话
```

| 接口 | 路径 | 当前支持 |
| --- | --- | --- |
| Anthropic Messages | `POST /v1/messages` | 文本、客户端工具、JSON/SSE |
| OpenAI Responses | `POST /v1/responses` | 文本、客户端工具、增量 SSE |
| Chat Completions | `POST /v1/chat/completions` | 文本、function tools、JSON/SSE |
| 模型目录 | `GET /v1/models` | 已登记且拥有启用账号的别名 |

Gemini CLI 当前提供原生终端接入；`agy` 提供模型后端。具体协议覆盖范围见[互通设计](docs/interoperability.md)。

## 使用边界

- 服务面向本机 loopback 部署，当前公共网络 TLS 与多租户隔离需由其他适当方案承担。
- 官方客户端管理认证与供应商请求，CliWeave 保留原生权限、hooks 和组织策略；厂商条款继续适用。
- 当前聚焦文本和客户端工具；直接图片、文档、音频、视频历史尚未支持。Codex/agy 的输出 token 上限为提示性参数，不能作为硬消费预算。
- 活跃工具轮需要同一服务实例。重启会丢失存活会话，已开始的请求不会静默换账号重放。

CliWeave 由社区独立维护。真实验证范围、失败情况和未测组合记录在[验证说明](docs/usage.zh-CN.md#性能与验证)。

## 一起完善连接体验

欢迎带来一个真实的兼容问题，或一份小而明确的协议夹具。先阅读[贡献指南](CONTRIBUTING.md)，也可以从[共建建议](docs/community.md)中选择一个可独立验证的方向。

[报告问题或提出建议](https://github.com/zhouguuyuan/cliweave/issues/new/choose)时，请提供版本、最小复现和脱敏结果，保留凭据、账号目录与私人会话的隐私。

## 许可证

源码采用 [MIT](LICENSE)。抽取自 Orchestra 的代码保留原有版权与[来源声明](NOTICE)；官方客户端、模型与商标遵循各自权属。

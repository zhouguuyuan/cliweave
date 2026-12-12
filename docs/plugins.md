# 插件接入

CliWeave 可以独立作为 loopback HTTP 上游，也可以在宿主进程内作为模型后端。后者不要求安装 FastAPI、uvicorn、httpx 或 Orchestra；基础包仅依赖协议校验库与已安装的原生客户端。

## API 1 契约

入口为 `cliweave.plugin.create_session`，也可通过 `cliweave.model_backends` entry points 加载 `claude`、`codex`、`agy`。`describe()` 返回认证、路由、工具执行、费用和历史导入的所有权边界；不以插件导入成功代替推理验收。

```python
from types import SimpleNamespace
from cliweave.plugin import create_session

# target.model 必须是此账号真实可用的原生模型；示例不保证账号可见性。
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
            consume_text(event["text"])  # 宿主自己的输出函数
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

这是异步函数内的最小文本示例；`consume_text` 由宿主实现。创建会话不提交推理，`start` 会真实消耗原生额度。宿主必须在断连、超时、取消或错误后调用 `close()`，不能遗留自己的原生进程。

### 工具与上下文

- `start(body)` 接受规范化的 Messages 文本/客户端工具请求，返回 `ready` 或受控错误；通过 `event()` 获取 `text`、`tool`、`done`、`error`。
- 收到 `tool` 时，真实执行和审批仍由宿主负责。宿主先验证后续有序历史和工具 ID，再调用 `continuation(updated_body)` 登记新增消息，随后 `await send({"id": event["id"], "content": result_blocks, "is_error": False})` 把结果交回同一会话；不能重建进程伪装续接。
- 宿主若需要预取，可使用 `prefetch`；结束时必须检查 `completed(event)`，不能只根据进程退出 0、最后一段文本或空流宣告成功。
- `connection` 可注入宿主原生连接准备对象；`tool_adapter` 只转换宿主明确支持的服务端工具定义，不授予业务执行权限。工具目录、调用 ID、JSON schema 与上下文所有者必须由宿主保持一致。
- 历史导入是有序可见文本/JSON，不是原生隐藏状态迁移。进程内插件不自动提供 HTTP Responses 历史缓存；该缓存属于独立 HTTP 协议层。
- Codex/agy 的输出 token 上限是模型指令提示，不是硬性预算；宿主仍须设置超时和实际费用政策。

### 账号引用不能偷换

`target.account` 可为 `cliweave.accounts.Account`；或者通过 `account_resolver(target)` 返回实际 Account。Account 的 provider 必须与后端一致。

为兼容明确的本机默认连接，允许 `{"mode":"configured","ref":"claude-code"}`、`configured/codex`、`configured/agy` 各自对应其后端。其他 `auto`、`managed` 或自定义账号引用必须由宿主 resolver 解析，不能默默借用默认 HOME。插件不读取认证文件、不迁移令牌，也不在启动失败后自动换账号。

## Orchestra 额外适配

`cliweave.orchestra.session_for(target, **host)` 只接受 `claude-official` / `codex-official`，保留旧 `ClaudeBridgeSession` 构造及 `PROTOCOL_VERSION = "1"`。宿主多后端适配通过默认关闭的 `settings.native_cliweave_bridge` 开关接线；旧 `native_claude_bridge` 仍仅开启 Claude。

Orchestra 注入自己的原生连接准备函数和服务端工具适配器，保留模型池、准入、费用、审计与执行。响应 provider 标记使用实际 `claude-official` / `codex-official`，不把 Codex 标为 SeatMux。agy 的 `auto/antigravity` 继续由 SeatMux 所有，不能走此工厂替换为默认 agy。

安装新插件不等于宿主已升级。先在独立实例验证宿主接线，再遵循既有发布流程；活动工具轮期间不能重启，不自动启用新后继或付费渠道。

## 最小验证

```bash
python -m pytest -q tests/test_plugin_contract.py tests/test_rpc_backends.py
python -m pytest -q tests/test_readonly_isolation.py tests/test_protocol_fidelity.py
```

测试包含无 HTTP/Orchestra 依赖导入、账号 resolver 拒绝、宿主连接注入、合成原生子进程的工具往返，以及只读侧问不消费主 pending 的行为。其他网关可改为消费 loopback 的 `/v1/messages`、`/v1/responses`、`/v1/chat/completions`；不会因基础兼容接口自动获得 WebSocket、多模态或跨进程恢复能力。

"""只从本次网关运行期间创建、从未接收对话的 Codex 模板分叉。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def permit(home, alias, cwd):
    # 仅持有推理密钥的 HTTP 客户端不能自行开启原生工具持久化。
    with tempfile.NamedTemporaryFile(dir=home, prefix=f"prefix-{secrets.token_hex(16)}-") as marker:
        project = hashlib.sha256(str(Path(cwd).resolve()).encode()).hexdigest()
        marker.write(json.dumps([alias, project]).encode())
        marker.flush()
        yield Path(marker.name).name


def permitted_project(home, alias, marker):
    if re.fullmatch(r"prefix-[0-9a-f]{32}-[a-z0-9_]{8}", marker):
        try:
            model, project = json.loads((home / marker).read_bytes())
            if model == alias:
                return project
        except (OSError, ValueError):
            pass
    raise ValueError("Invalid or expired --cache-prefix invocation")


def _stamp(path):
    # 只查本进程创建的模板的文件元数据，不解析原生历史。也能发现不构成 turn 的追加项。
    stat = Path(path).stat()
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_size


class CodexPrefixes:
    def __init__(self):
        self._parents = {}
        self._lock = asyncio.Lock()
        self._remaining = 32

    async def fork(self, bridge, params, tools, developer, account, config):
        target = bridge.target
        route = target.account
        # 不把临时工作目录、会话 ID 或对话放入模板。每个子线程重新应用当前指令。
        scope = [bridge.prefix_project, target.alias, target.registered_at, route.id, route.directory,
                 route.node_config, route.node_pool, route.egress_mode, account, config, bridge.choice,
                 {k: v for k, v in params.items() if k != "cwd"}, tools, bridge.http_catalog]
        key = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).digest()
        rpc = bridge.request
        async with self._lock:
            entry = self._parents.get(key)
            if entry is None:
                # 限制实际创建次数，避免通过目录轮换或失败重试无限写入原生账号。
                if not self._remaining:
                    raise ValueError("Template budget exhausted")
                self._remaining -= 1
                root = await rpc("thread/start", {**params, "environments": [], "ephemeral": False, "dynamicTools": tools})
                parent = root["thread"]["id"]
                if not parent or root["thread"]["ephemeral"] is not False or root["model"] != target.model:
                    raise ValueError("Invalid template")
                await rpc("thread/name/set", {"threadId": parent, "name": "CliWeave prefix (empty; do not resume)"})
            else:
                parent = entry[0]
            # excludeTurns 只影响返回值，不阻止继承历史。分叉前查父线程，分叉后再确认文件未变。
            try:
                info = (await rpc("thread/read", {"threadId": parent, "includeTurns": False}))["thread"]
                if info["id"] != parent or info["ephemeral"] is not False or info["preview"] or info.get("forkedFromId"):
                    raise ValueError("Not an empty root")
                path = info["path"]
                stamp = _stamp(path)
                if entry and entry != (parent, path, stamp):
                    raise ValueError("Template changed")
                turns = await rpc("thread/turns/list", {"threadId": parent, "limit": 1})
                if turns["data"] != [] or turns["nextCursor"] is not None:
                    raise ValueError("Template has history")
                result = await rpc("thread/fork", {**params, **developer, "threadId": parent,
                                                   "ephemeral": True, "excludeTurns": True})
                child, sandbox = result["thread"], result["sandbox"]
                if (not child["id"] or child["id"] == parent or child["forkedFromId"] != parent
                        or child["ephemeral"] is not True or child["preview"] or child["turns"] != []
                        or result["model"] != target.model or result["cwd"] != params["cwd"]
                        or result["approvalPolicy"] != "never" or sandbox["type"] != "workspaceWrite"
                        or sandbox["writableRoots"] != [] or sandbox["networkAccess"] is not False
                        or sandbox["excludeTmpdirEnvVar"] is not True or sandbox["excludeSlashTmp"] is not True
                        or _stamp(path) != stamp):
                    raise ValueError("Unsafe fork")
            except BaseException:
                self._parents.pop(key, None)
                raise
            self._parents[key] = (parent, path, stamp)
            bridge.prefix_status = "shared" if entry else "created"
            return result

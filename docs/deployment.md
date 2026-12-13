# 部署与维护

CliWeave 是依赖宿主官方 CLI 的原生桥，不是 OAuth token 反向代理。账号登录、原生权限和费用政策仍然有效。管理面只监听 loopback，不支持公网反代。

| 场景 | 入口 | 生命周期 |
| --- | --- | --- |
| Linux 桌面 | `cliweave service install` → `cliweave open` | systemd 用户服务 |
| SSH 无头主机 | 同上，加 `--pass-proxy`（需要时） | 本地 SSH 隧道；linger 只显式启用 |
| 无 systemd / WSL / CI | `cliweave serve` | 由终端或既有 supervisor 持有；SIGTERM 清理原生进程 |
| 多实例 | 独立 `--instance`、`--home`、`--port` | 不共用账号注册/统计目录 |

## 安装与最短路径

需要 Python 3.11+，以及实际使用的官方 CLI（claude / codex / agy）。源码环境：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[server]'
.venv/bin/cliweave service install
.venv/bin/cliweave doctor
.venv/bin/cliweave open
```

wheel 安装用 `python -m pip install '/path/to/cliweave.whl[server]'`；uv tool 可以安装可信源码或 wheel，保留 `[server]` extra。不要直接用系统 Python 覆盖发行版包。

unit 捕获当前 PATH；代理只有 `--pass-proxy` 或 `--pass-env NAME` 显式选择时传入。**不要将凭据放入 unit 的环境变量**，文件不是秘密存储。原生账号用终端官方登录，再通过现有 account/route 命令登记。

## 远程与前台

```sh
cliweave service install --instance remote --home ~/.local/share/cliweave-remote --port 47322 --pass-proxy
cliweave tunnel --instance remote
cliweave open --instance remote --no-browser
```

在本地电脑执行输出的 `ssh -N -L ...` 命令，然后打开服务器打印的 loopback 链接。链接含管理密钥，只供本人使用；页面读取 fragment 后立即移除地址栏内容，不写入 Web Storage。不要分享链接、终端输出或截图。服务端和本地使用相同端口；本地端口冲突时自行调整隧道和浏览器 URL。

无人登录也需常驻时明确执行 `cliweave service install --instance remote --enable-linger`。可能需要管理员权限；失败按真实错误处理，不自动 sudo。

无用户级 systemd：

```sh
cliweave serve --home /path/to/isolated-state --port 47322
cliweave health --port 47322
```

用已有进程管理器发送 SIGTERM 停止；不要把官方 HOME 凭据打包进镜像。通常不建议 Docker 部署这个依赖宿主 CLI 和交互授权的桥。

## 检查与管理

`service status --json`、`doctor --json` 和控制台“部署与系统”报告版本、unit、linger、端口与修复建议。`health` 只证明 HTTP 服务健康，**不证明生成或认证成功**。

```sh
cliweave service logs --instance remote -f
cliweave service restart --instance remote
cliweave service stop --instance remote
cliweave service uninstall --instance remote
```

卸载只停止并移除自有 unit，保留账号登记、密钥和统计。非自有 unit 拒绝操作；确需接管，`service install --adopt` 会先备份。接管仍须核对原服务用途。

## 升级与回滚

先结束在途会话、停止服务，备份私有 home（离线复制，勿提交 Git）并记录当前提交/安装来源。

- 源码：确认工作树干净后 `git pull --ff-only`，重新 `python -m pip install -e '.[server]'`，再 restart。回退先选旧提交或标签并重装；不要丢弃未提交工作。
- uv tool：按原来源升级；源码 URL 安装建议明确 pin 版本/commit，回退用 `uv tool install --force '<可信旧来源>[server]'`。
- wheel：重装保存的旧 wheel，然后 restart。包版本相同不证明代码相同，重装后必须重启。

重新执行 health、doctor，并在控制台核对状态；真实生成验收必须是另行授权的原生任务。

| 故障 | 下一步 |
| --- | --- |
| 没有 user bus/systemctl | 前台 serve；不要以 root 创建另一套服务 |
| unit PATH 找不到官方 CLI | 在正确 PATH 的 shell 重新 install |
| 代理不一致 | 明确 `--pass-proxy` 后重新 install |
| 端口占用 | 显式另选端口，不停止未知进程 |
| 运行版本旧 | 会话结束后 restart |

## 可选集成与参考

[SeatMux](https://github.com/zhouguuyuan/SeatMux) 负责官方账号隔离；[Orchestra](https://github.com/zhouguuyuan/orchestra) 负责路由/资源控制；[PraxisMesh](https://github.com/zhouguuyuan/praxis-mesh) 是可选工作台。都不是必装依赖。

采用 systemd 用户服务与显式环境传递，不复制第三方实现：[systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)、[systemd/User](https://wiki.archlinux.org/title/Systemd/User)。

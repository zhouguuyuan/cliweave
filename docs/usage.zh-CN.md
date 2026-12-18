# CliWeave usage guide

The complete English reference is now maintained in [usage.md](usage.md).

插件用法见[商城指南](marketplace.md#capability-plugins)。启用 `egress-nodes` 后可管理出口，停用不会解除已有绑定。`login-status` 只读取本机登录服务的汇总状态。`weekly-guard` 按 Codex 账号指派：`auth_review` 只提示复核，不删除账号；`auto_reset` 在周剩余额度严格低于 50% 且有可核实的有效凭证时使用官方重置机会。启用策略插件后，官方 Codex 登录成功会自动指派这两个功能；失败、取消、超时或未确认不会指派。手动执行 `cliweave account reset-quota 账号ID` 也会真实消耗重置机会；接口会单独报告额度刷新成功或失败，与清理本地状态不同。

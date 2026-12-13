# 系统架构与安全机制

[← 返回首页](../README.md) · [English](en/architecture.md)

## 系统架构总览

Guanjia 100% 运行在本机进程内，无远程中转服务，直接编排本机官方 CLI 与隔离凭据档案：

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/arch-zh-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/arch-zh-light.svg">
  <img alt="Guanjia 系统架构总览" src="assets/arch-zh-dark.svg" width="100%">
</picture>
</div>

---

## 隔离多账号池与负载均衡

- **独立凭据档案**：每个执行者可挂载多个独立账号，凭据隔离存于 `~/.guanjia/native-accounts`，不修改本机日常桌面客户端的登录态。
- **动态调度与容灾**：
  - 支持全局最大并发与单账号并发上限，按负载比和空闲度自动路由；
  - 支持 `NOT_SENT` 自动换号重试、单号触发限流短暂冷却后自动切至池内下一个健康账号、确认鉴权失效立即跳过；
  - 原会话卡壳或额度耗尽时，可通过 `sessionHandoff` 携带目标开启新会话接力。

---

## 并发写隔离、客观验收与三方安全合回

- **Git 仓库**：对当前实时工作区（含未提交改动）生成基线快照，拉起独立 detached **Git Worktree** 并行执行（遵循 `.gitignore` 并排除 `.butler-workflow*`）。
- **非 Git 目录**：创建独立**过滤工作副本**，自动跳过敏感凭据、依赖缓存、构建产物与链接（`.env`、`.env.*`、`*.pem` / `*.key` / `*.pfx` / `*.p12` / `id_rsa*`、`node_modules`、`.venv`、常见构建目录及符号链接/Junction），并借助内部临时 bare Git 对象库完成三方冲突检测。
- **客观验收门禁**：支持声明 `expectedArtifacts` 与 `acceptance`（`file_contains`、`file_not_empty`、`reply_non_empty`、`reply_contains` 及白名单 `python`/`node` 测试脚本实跑，`shell=False`）。
- **三方无冲突合回**：全部门禁通过且 `git merge-tree --write-tree` 无冲突后串行合回主仓库；存在冲突时保留 `task.diff` / `conflict.diff`，绝不覆盖本地文件。

---

## 声明式 DAG、防递归护栏与本地安全边界

- **DAG 编排引擎（`guanjia_workflow`）**：支持 `tasks` / `stages`、`deps` 依赖声明、`maxParallel`（1–16）并发控制、`guanjia_workflow_resume` 按 `cwd` 或 `workflowId` 断点续跑，以及 `guanjia_stop` 精准取消在途或排队任务。
- **协议层防递归**：所有执行者子进程自动注入 `GUANJIA_HOOK_ROLE=worker`，在 MCP 握手阶段隐藏 Guanjia 工具，从协议层彻底阻断递归套娃。
- **本机访问边界**：控制面板严格仅监听 `127.0.0.1` 并注入实例级动作密钥，不暴露局域网或公网接口。

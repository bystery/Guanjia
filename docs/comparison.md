# 定位对比：与 T3 Code、Magpie、原生 Subagents

[← 返回首页](../README.md) · [English](en/comparison.md)

[T3 Code](https://github.com/pingdotgg/t3code) 是多线程 Agent 客户端，[Magpie](https://github.com/yetone/magpie) 是本地 HTTP API 代理，宿主原生 Subagents 仍受限于单一厂商账号体系；**Guanjia（管家）** 处于 MCP 编排层，不替换你的 IDE/CLI，让主力 AI 直接调度本机跨厂商官方 CLI 与多账号池。

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/compare-zh-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/compare-zh-light.svg">
  <img alt="T3 Code vs Magpie vs Guanjia 架构对比" src="assets/compare-zh-dark.svg" width="100%">
</picture>
</div>

<br/>

| 对比维度 | T3 Code | Magpie | Guanjia（管家） |
| :--- | :--- | :--- | :--- |
| **定位** | 多线程 Agent 客户端 | 本地 HTTP API 代理 | **跨 CLI / 跨账号的 MCP 编排层** |
| **调度主体** | 人工切窗与审批 | 单一工具单线程执行 | **主力 AI** 自动拆解、派发与验收 |
| **是否需要更换宿主** | 需要（切至 T3 Code 界面） | 不需要（改 Base URL） | **不需要**（配置 1 条 stdio MCP） |
| **调度对象** | 人工开启的多个 Agent 线程 | 模型 HTTP API 额度 | **本机官方 CLI 工具链 + 网页只读 AI** |
| **并发写隔离与合回** | 人工管理分支与合并 | 不涉及（纯请求转发） | **脏工作区快照 + 自动验收 + 三方无冲突合回** |
| **多阶段协作与防失控** | 人工按步骤推进 | 无 | **声明式 DAG · 断点续跑 · 递归调用阻断** |

> [!TIP]
> **三者正交，可以组合使用**：喜欢 **T3 Code** 的多端审批界面，可在其主力 Agent 内挂载 Guanjia MCP 向下扩展多账号并行队列；已在用 **Magpie** 为主力模型供油时，Magpie 负责主力续航，Guanjia 负责将并行改造、源码调研与独立审查分派给本机其他官方 CLI。

# 内置执行者清单

[← 返回首页](../README.md) · [English](en/executors.md)

Guanjia 分为两层角色：

- **指挥官（MCP 宿主）**：任意支持 stdio MCP 的工具，如 **Claude Code、Cursor、Codex、Antigravity、Qoder、WorkBuddy、ZCode**。
- **执行者（本地工作后端）**：内置 **6 款本地官方 CLI（共 9 个国际/国内/工作版后端）+ 2 个网页只读执行者**。

## 后端总览

- 所有 **CLI 执行者** 均支持独立多账号池（凭据隔离存于 `~/.guanjia/native-accounts`，不修改本机日常桌面客户端的登录态）。
- 所有 **网页执行者** 均支持一键拉起专用 CDP 调试浏览器（Chrome / Edge），专用于只读调研、方案评审与边界反例梳理，不直接修改仓库文件。

| 类型 | 产品 | 后端标识 | 能力说明 |
| :--- | :--- | :--- | :--- |
| **CLI** | **Codex** | `codex` | 隔离多账号池 · 5 小时 / 本周额度探测 · 原生 `app-server` 续聊 |
| **CLI** | **Antigravity** | `antigravity` | 隔离多账号池 · 额度与模型目录同步 · ACP 托管会话 |
| **CLI** | **Qoder 系列**（国际 / 国内 / Work） | `qoder`, `qoder_cn`, `qoderwork_cn` | 隔离多账号池 · 原生 SDK 桥接 · 思考档与上下文窗口配置 |
| **CLI** | **WorkBuddy 系列**（国内版 / AI） | `workbuddy`, `workbuddy_ai` | 隔离多账号池 · 结构化鉴权容灾 · 思考档与上下文窗口配置 |
| **CLI** | **ZCode** | `zcode` | 隔离多账号池 · App Server 桥接 · BigModel / Z.ai 双登录 |
| **CLI** | **妙手（CatPaw）** | `miaoshou` | 隔离多账号池 · 原生模型目录与额度同步 |
| **网页** | **DeepSeek 网页** | `deepseek_web` | 专用 CDP 调试浏览器一键拉起 · 只读分析/评审 · 断线防重发日志 |
| **网页** | **Gemini 网页** | `gemini_web` | 专用 CDP 调试浏览器一键拉起 · 只读分析/评审 · 断线防重发日志 |

## 模型优先级与执行权限

在控制面板（`http://127.0.0.1:18765/`）中，点击任意执行者的「模型配置」即可：

- 通过 `↑` / `↓` 调整各执行者的模型尝试优先级；
- 按需配置思考档（Reasoning Effort）与上下文窗口；
- 按执行者切换 **全自动（`full`）** 或 **允许编辑（`accept-edits`）** 权限策略。

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/panel-models.png">
  <source media="(prefers-color-scheme: light)" srcset="assets/panel-models-light.png">
  <img alt="Guanjia 模型优先级与执行权限配置弹窗" src="assets/panel-models.png" width="76%">
</picture>
</div>

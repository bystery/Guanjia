# Guanjia AI 自动部署指引

> 本文件面向代表用户执行部署的本地 AI 代理。请按顺序完整执行，**不要跳过第 4、5 步，也不要向用户堆砌原始 JSON**。

## 1. 检查运行环境

确认当前环境满足以下最低要求（任一不满足时先明确告知用户缺失项及处理建议，再继续或等待用户确认）：

- **操作系统**：Windows
- **Python**：3.12+
- **Node.js**：22+
- **Git**：2.38+（用于隔离 Worktree 与三方安全合回，非 Git 目录同样依赖）
- **Chrome / Edge**：可选，仅使用网页执行者时需要

## 2. 安装 Guanjia

在已克隆的仓库根目录执行：

```bash
python -m pip install .
```

若当前环境不便执行全局/虚拟环境 `pip install`，可跳过安装，后续直接使用仓库内的源码直启入口 `bin/launch_mcp.py`。

## 3. 注册到当前宿主的 stdio MCP 配置

按**你当前所在宿主**的实际配置格式新增 `guanjia` 服务（Claude Code / Cursor / Qoder / Antigravity / WorkBuddy / Trae 为 JSON `mcpServers`；VS Code 为 JSON `servers`；ZCode 为 JSON `mcp.servers`；Codex 为 `~/.codex/config.toml` 的 `[mcp_servers.guanjia]` 表）：

- **优先方案（已安装 `guanjia-mcp`）**：定位 `guanjia-mcp.exe` 的绝对路径写入 `command`（以常见 JSON 宿主为例）：
  ```json
  {
    "mcpServers": {
      "guanjia": {
        "command": "C:/path/to/Scripts/guanjia-mcp.exe"
      }
    }
  }
  ```
  若当前宿主为 **Codex（TOML）**：
  ```toml
  [mcp_servers.guanjia]
  command = 'C:\path\to\Scripts\guanjia-mcp.exe'
  ```
- **备选方案（源码直启，或找不到 `guanjia-mcp.exe` 时）**：
  ```json
  {
    "mcpServers": {
      "guanjia": {
        "command": "python",
        "args": ["-X", "utf8", "C:/path/to/guanjia/bin/launch_mcp.py"]
      }
    }
  }
  ```

> 写入前先读取宿主现有配置，保留用户原有其他 MCP 服务，不要覆盖清空。其他本机宿主无需手动改配置，第 5 步打开面板后在「宿主」页一键开关即可。

## 4. 执行首次探测与只读账号导入（不可跳过）

显式运行一次首次引导命令（二选一，与第 2 步安装方式对应）：

```bash
# 已安装到 PATH
guanjia-first-run

# 未安装到 PATH 时，在仓库根目录运行
python -X utf8 bin/launch_mcp.py --first-run
```

该命令会自动探测本机已安装的官方 CLI 与浏览器，并**只读导入**本机已登录的官方 CLI 凭证到 `~/.guanjia`（绝不修改原客户端配置），返回包含 `readyToDispatch`、`needsSetup`、`advancedAndPanel` 三组结果的 JSON。

## 5. 生成桌面快捷方式并弹出独立面板（不可跳过）

为新用户自动在 Windows 桌面生成零黑框快捷方式 **`管家面板.lnk`**，并在后台拉起常驻面板与独立窗口（二选一，与第 2 步安装方式对应）：

```bash
# 已安装到 PATH
guanjia-mcp --create-shortcut
guanjia-mcp --panel-start

# 未安装到 PATH 时，在仓库根目录运行
python -X utf8 bin/launch_mcp.py --create-shortcut
python -X utf8 bin/launch_mcp.py --panel-start
```

## 6. 按三段结构向用户汇报

将第 4 步返回的结果整理为清晰、精炼的中文汇报（**禁止直接贴原始 JSON**）：

1. **当前可直接派工（`readyToDispatch`）**
   - 列出已就绪的执行者名称、自动导入的账号与默认推荐模型；
   - 提醒用户**重载 MCP 或新开一段对话**后即可开始派工，并附上一句可直接复制试用的派工示例指令。
2. **需要安装或补充登录（`needsSetup`）**
   - 明确区分「本机尚未安装的 CLI（`notInstalled`）」与「已安装但待登录 / 待拉起调试浏览器（`needsAuth`、`webNeedsBrowser`）」；
   - 简述原因与操作方式，并主动询问用户是否需要顺手帮忙安装或配置。
3. **独立桌面面板与高级功能（`advancedAndPanel`）**
   - 告知用户桌面已生成 **`管家面板.lnk`**（零黑框，以后双击即可直接打开，地址 `http://127.0.0.1:18765/`）；
   - 简列面板三大入口：**「执行者」**（多账号隔离池、5h/本周额度、模型优先级与思考档）、**「任务」**（实时围观输出流与工作副本 Diff）、**「宿主」**（一键开关本机其他 AI 客户端接入），以及 `guanjia_workflow` DAG 编排。

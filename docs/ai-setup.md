# Guanjia AI 自动部署指引

> 本文件面向代表用户执行部署的本地 AI 代理。请按顺序完整执行，**不要跳过第 4 步，也不要向用户堆砌原始 JSON**。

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

在**你当前所在宿主**的 stdio MCP 配置中新增 `guanjia` 服务：

- **优先方案（已安装 `guanjia-mcp`）**：定位 `guanjia-mcp.exe` 的绝对路径并写入 `command`：
  ```json
  {
    "mcpServers": {
      "guanjia": {
        "command": "C:/path/to/Scripts/guanjia-mcp.exe"
      }
    }
  }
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

> 写入前先读取宿主现有配置，保留用户原有其他 MCP 服务，不要覆盖清空。

## 4. 执行首次探测与只读账号导入（不可跳过）

显式运行一次首次引导命令（二选一，与第 2 步安装方式对应）：

```bash
# 已安装到 PATH
guanjia-first-run

# 未安装到 PATH 时，在仓库根目录运行
python -X utf8 bin/launch_mcp.py --first-run
```

该命令会自动探测本机已安装的官方 CLI 与浏览器，并**只读导入**本机已登录的官方 CLI 凭证到 `~/.guanjia`（绝不修改原客户端配置），返回包含 `readyToDispatch`、`needsSetup`、`advancedAndPanel` 三组结果的 JSON。

## 5. 按三段结构向用户汇报

将第 4 步返回的结果整理为清晰、精炼的中文汇报（**禁止直接贴原始 JSON**）：

1. **当前可直接派工（`readyToDispatch`）**
   - 列出已就绪的执行者名称、自动导入的账号与默认推荐模型；
   - 提醒用户**重载 MCP 或新开一段对话**后即可开始派工，并附上一句可直接复制试用的派工示例指令。
2. **需要安装或补充登录（`needsSetup`）**
   - 明确区分「本机尚未安装的 CLI（`notInstalled`）」与「已安装但待登录 / 待拉起调试浏览器（`needsAuth`、`webNeedsBrowser`）」；
   - 简述原因与操作方式，并主动询问用户是否需要顺手帮忙安装或配置。
3. **Web 控制面板与高级功能（`advancedAndPanel`）**
   - 给出本机面板地址 `http://127.0.0.1:18765/`，说明可通过 `guanjia_panel` 工具或 `guanjia-panel` 命令打开；
   - 简列高级能力：多账号隔离池轮转容灾、5h/本周额度探测、模型优先级与思考档/权限策略、并发槽位上限、`guanjia_workflow` DAG 编排。

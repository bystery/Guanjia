# 进阶配置、运维与排查

[← 返回首页](../README.md)

## 环境要求

| 依赖 | 最低版本 | 说明 |
| :--- | :--- | :--- |
| **操作系统** | **Windows** | 已在 `windows-latest` CI 持续验证 |
| **Python** | **3.12+** | 运行 MCP 服务端、SQLite 调度队列与本机控制面板 |
| **Node.js** | **22+** | 运行 CLI 桥接驱动及网页 CDP 驱动（依赖全局 `WebSocket`） |
| **Git** | **2.38+** | Worktree 隔离快照与三方安全合回（`git merge-tree --write-tree`） |
| **Chrome / Edge** | *(可选)* | 使用 `deepseek_web` / `gemini_web` 时需要 |

---

## 源码直启（无需 `pip install`）

如果不想全局安装或宿主找不到 `guanjia-mcp`，可直接指向克隆仓库内的 `bin/launch_mcp.py`：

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

---

## 常用运维命令（仓库根目录执行）

```bash
# 检查运行环境、版本与 MCP 指南状态
python -X utf8 bin/launch_mcp.py --probe

# 后台常驻启动 / 停止配置面板（关掉终端也能保持运行）
python -X utf8 bin/launch_mcp.py --panel-start
python -X utf8 bin/launch_mcp.py --panel-stop

# 管理 Windows 当前用户开机自启（HKCU\...\Run）
python -X utf8 bin/launch_mcp.py --autostart on
python -X utf8 bin/launch_mcp.py --autostart status
python -X utf8 bin/launch_mcp.py --autostart off
```

### 首次一键部署引导

```bash
# 已安装到 PATH
guanjia-first-run

# 等价写法：未安装时从仓库根目录源码直启
python -X utf8 bin/launch_mcp.py --first-run
```

两者完全等价，**二选一、只需在首次一键部署时显式运行一次**：探测本机 CLI / Node / 浏览器路径，只读扫描并导入本机已登录的官方 CLI 凭证（不修改原客户端配置），输出 `readyToDispatch` / `needsSetup` / `advancedAndPanel` 三段式就绪报告。平时启动 `guanjia-mcp` 或面板**不会触发**该流程。

---

## 环境变量

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `GUANJIA_DATA_DIR` | `~/.guanjia` | 数据目录（SQLite 状态库、隔离账号档案与日志） |
| `GUANJIA_RUNS_ROOT` | `<GUANJIA_DATA_DIR>/runs` | 运行记录与工作流产物目录 |
| `GUANJIA_PICKER_PORT` | `18765` | 面板监听端口（`guanjia-mcp --no-panel` 可禁用监听） |
| `GUANJIA_ALLOWED_ROOTS` | *(空)* | 允许的工作区根目录（存在 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json` 时优先读文件） |
| `GUANJIA_NODE` | `PATH` 中的 `node` | 显式指定 `node` 可执行文件路径 |

---

## 常见问题排查

- **执行者不可用**：调用 `guanjia_panel`（或访问 `http://127.0.0.1:18765/`）检查 CLI 安装路径、账号登录态、Node.js 22+ 或网页调试浏览器连接。
- **工作目录被拒**：将项目根目录加入 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json`（或 `GUANJIA_ALLOWED_ROOTS`）后重试。
- **任务验收失败**：调用 `guanjia_result` 查看 `error`、`acceptance.errors` 与 `runnerLog`。

---

## 本地开发与测试

```bash
python -m pip install -e ".[dev]"
python -X utf8 -m pytest
```

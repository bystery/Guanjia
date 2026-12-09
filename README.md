# Guanjia（管家）

面向 Windows 的多执行者本地 MCP 调度插件（[安全说明](SECURITY.md)）。

把编码、排查与调研任务从主对话异步派发给本机已登录的 CLI 或网页 AI 执行者，主对话只收 `runId` 与验收结果。

## 支持的执行者

- **CLI**：WorkBuddy（国内版 / AI）、QoderWork CN、Qoder CN、Qoder、Codex、Antigravity、ZCode、妙手（CatPaw）
- **网页**：DeepSeek、Gemini（需 Chrome 或 Edge）

## 安装与配置

环境：Windows 10/11、Python 3.12+、Node.js 18+。

在宿主 MCP 配置中加入：

```json
{
  "mcpServers": {
    "guanjia": {
      "command": "python",
      "args": ["-X", "utf8", "C:/plugins/guanjia/bin/launch_mcp.py"]
    }
  }
}
```

也可在仓库根目录运行 `python -m pip install .`，随后使用 `guanjia-mcp` 启动服务、`guanjia-panel` 打开面板。

## 打开配置面板

随时可以通过以下任一方式打开控制面板（管理账号、测试额度、排序模型、调并发、启停执行者）：

1. 在对话里让助手调用 `guanjia_panel`（自动拉起并在默认浏览器打开）。
2. 直接访问 `http://127.0.0.1:18765/`（MCP 运行期间常驻；`guanjia_status` 返回中始终附带 `panelUrl`）。
3. 命令行单独启动：`python -X utf8 bin/launch_mcp.py --panel`。

## MCP 工具（8 个）

| 工具 | 用途 |
| --- | --- |
| `guanjia_panel` | 在默认浏览器打开本机配置面板，并返回 `panelUrl`。 |
| `guanjia_status` | 查看队列余量、真正可派工执行者与 `panelUrl`；`detail` 支持 `brief` / `full` / `diag`。 |
| `guanjia_dispatch` | 派发单任务（CLI 写任务在临时副本执行，验收通过且无冲突后合回 `cwd`）；支持 `continueFrom` 续聊。 |
| `guanjia_workflow` | 编排带依赖的多任务 DAG（`plan.tasks` 或 `stages`）。 |
| `guanjia_result` | 按 `runId` 查询终态回复、产物与验收结果；不存在返回 `E_RUN_NOT_FOUND`。 |
| `guanjia_wait` | 限时查询等待（`waitSeconds` 0–300 秒）；到期只返回 `terminal=false`，不中止后台任务。 |
| `guanjia_workflow_resume` | 从工作流目录恢复未完成的 DAG。 |
| `guanjia_stop` | 请求停止在途任务或未启动的 DAG 子任务。 |

## 常用配置与迁移

- **环境变量**：
  - `GUANJIA_DATA_DIR`：数据目录，默认 `~/.guanjia`
  - `GUANJIA_RUNS_ROOT`：运行记录目录，默认 `<GUANJIA_DATA_DIR>/runs`
  - `GUANJIA_PICKER_PORT`：面板端口，默认 `18765`（启动加 `--no-panel` 可禁用监听）
  - `GUANJIA_ALLOWED_ROOTS`：允许的工作区根目录（优先读 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json`）
  - `GUANJIA_NODE`：指定 `node.exe` 路径
- **从旧版 `~/.qoder-cn/guanjia` 迁移到 `~/.guanjia`**：
  ```bash
  python -X utf8 bin/launch_mcp.py --migrate-data ~/.qoder-cn/guanjia          # 先预览清单
  python -X utf8 bin/launch_mcp.py --migrate-data ~/.qoder-cn/guanjia --apply --cleanup
  ```
- **常见排查**：
  - **执行者不可用**：调用 `guanjia_panel` 检查安装路径、登录状态或网页调试浏览器。
  - **工作目录被拒**：把项目根目录加入 `<GUANJIA_DATA_DIR>/mcp-allowed-roots.json`。
  - **任务验收失败**：用 `guanjia_result` 看 `error`、`acceptance.errors` 与 `runnerLog`。

## 外部账号导入与同步（AI 提示词模板）

`guanjia` 本体只保存并隔离管理 `~/.guanjia/native-accounts/<backend>/<profile>/` 下的标准账号档案，不硬编码也不外链任何第三方客户端或私人脚本目录。

如果你本机已有外部号池、签到脚本或管理工具，想批量导入或定期把更新后的凭据同步覆盖进 `guanjia`，可直接把下面这段通用 Prompt 发给你的 AI 助手（把中括号部分替换成你本机的来源位置即可）：

```markdown
请作为本地账号同步助手，把【外部号源】里的可用账号安全地同步到 `guanjia`（`~/.guanjia`）中。
本次外部号源位置 / 说明：
- [在这里填写你的外部目录/工具路径，例如：外部凭据目录、某账号管理软件数据目录、本地 auth.json 等]
- 需要同步的执行者范围：[例如：workbuddy / antigravity / zcode / codex / 全部]

请严格遵守以下通用规则（禁止修改 `guanjia` 插件源码，禁止把 `authSource` 指向外部路径）：

1. **只读探测外部来源，严禁破坏原软件数据**
   - 先只读解析上述路径下的账号信息与凭据；如存在本地加密库/密钥文件，仅在读取解密时使用，禁止改动或回写破坏原软件文件。
   - 若涉及外部会轮转作废 Refresh Token 的服务（如 WorkBuddy、Codex），切勿随意触发不必要的刷新请求。

2. **双向比对新鲜度，只进不退（只用更新的覆盖旧的）**
   - 读取 `~/.guanjia/guanjia.db`（`account_pools` 表）与 `~/.guanjia/native-accounts/<backend>/<profile>/`。
   - 按统一身份（`uid` / 邮箱 / `identityDigest`）将外部账号与管家内已有账号配对。
   - 比较双方凭据新鲜度（如 JWT `iat` 签发时间、`exp`、`expiry`、`last_refresh` 或更新时间）：
     - 若管家内已是同一份或更新版本：跳过，绝不用旧凭据覆盖新凭据；
     - 若外部更新（或管家里暂无此号）：将外部凭据复制并转换为管家对应执行者的标准隔离格式，落盘到 `~/.guanjia/native-accounts/<backend>/<profile>/` 私有目录。

3. **各脚手架的标准隔离落盘契约**
   - **`workbuddy` / `workbuddy_ai`**：在隔离目录写入 `auth.json`（`{"auth": {"accessToken", "refreshToken", "domain"}, "account": {"uid"}}`）和 `product.json`（以本机已安装 WorkBuddy `product.json` 为模板，设置 `authentication.type="custom-token"` 与 `authentication.attributes.token=accessToken`）；`guanjia.db` 记录 `uid`、`identityDigest=sha256(json.dumps([iss, sub]))`、`configSrc`、`authSource`（指向隔离目录内的 `auth.json`）。如该账号由外部独占刷新，可设 `"externalRefreshOnly": true`。
   - **`antigravity`**：在隔离目录写入 `.gemini/antigravity-cli/antigravity-oauth-token`（`{"auth_method": "consumer", "id_token_email": email, "token": {"access_token", "refresh_token", "token_type": "Bearer", "expiry": "<UTC_ISO_Z>"}}`）；`identityDigest=sha256(email.strip().casefold())`。
   - **`codex`**：在隔离目录写入标准 `auth.json`（含 `tokens: {id_token, access_token, refresh_token, account_id}`）；`identityDigest=sha256(email.strip().casefold())`。
   - **`zcode`**：在隔离目录 `.zcode/v2/` 下生成独立随机 `.credential-secret` 并以该 secret 重新 `enc:v1:` 加密写入 `credentials.json`（含 `zcodejwttoken`、`oauth:active_provider` 及对应 `oauth:<family>:*` 字段），同时确保 `provider_config.json`、`config.json` 与独立 `telemetry-state.json` 完整。
   - **`miaoshou`**：在隔离目录写入 `auth.json`（`{"auth": {"accessToken"}, "account": {"uid", "userName"}}`）；`identityDigest=sha256("miaoshou-token:" + accessToken)`。

4. **保留原有配置与安全收尾**
   - 覆盖已有账号时，保留原有 `account` 主键、人工备注 `note`、自定义 `nickname`、排序 `position` 与 `enabled` 启停状态；同时清理对应的 `account-auth-status` 负缓存。
   - 不要擅自删除仅存在于管家、外部没有的账号（除非我明确指定）。
   - 执行完毕后核验各执行者账号状态与可用性，回复中严禁打印任何明文 token 或密钥内容。
```

## 开发与测试

```bash
python -m pip install -e ".[dev]"
pytest
```

## License

MIT，见 [LICENSE](LICENSE)。

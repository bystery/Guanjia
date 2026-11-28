# Guanjia（管家）— 本地多执行者派工调度插件

把编码、排查、调研类任务从主对话派发给本机已登录的官方 CLI 脚手架或网页 AI，
主对话只收组单回执与验收结果，不背中间过程的上下文。

## 这是什么

一个 Qoder CN / ZCode 宿主的 MCP 插件。主代理通过 `guanjia_dispatch`（单任务）
或 `guanjia_workflow`（DAG 多任务编排）把任务派给执行者；插件负责账号轮转、
额度预检、在途纠偏与终止、结果验收与完成唤醒。

支持的执行者：

- CLI 脚手架：WorkBuddy、QoderWork CN、Qoder CN、Antigravity、ZCode（官方客户端 + 本地登录凭据）
- 网页 AI：DeepSeek、Gemini（CDP 驱动独立浏览器档案）

## 重要：这是本地高权限自动化工具

- 派发的任务会以你本机已登录账号的身份，在项目目录里真实执行读写、跑命令；
  默认权限档为 full（等价 CLI 的跳过确认模式），产物直接写进项目目录。
- 多任务并发时自动创建 `workcopies` 工作副本隔离写冲突——这只是目录级复制，
  **不是操作系统沙箱**，不限制执行者的进程、网络或文件系统访问。
- 因此建议只对常规开发项目目录使用；含敏感凭据的目录请自行评估
  （工作副本复制时会跳过 `.env`、`*.pem`、`*.key`、`*.pfx`、`*.p12`、`id_rsa*`
  等常见凭据文件，但这是减少暴露面，不是访问控制）。

## 环境要求

- Windows 10/11（进程分离启动与 CDP 浏览器驱动仅支持 Windows）。
- 想用哪个 CLI 执行者，就装好并登录哪个官方客户端；网页执行者需要本机
  Chrome 或 Edge。

## 上手

1. 安装插件：宿主插件市场安装，或下载 Release 的 zip 本地安装。
2. 直接可用：默认放行全部已装执行者、默认 full 权限档，无需任何必填配置。
   要收紧时打开管家面板（对话中输入"打开管家模型选择面板"），按需关闭
   执行者、切换账号或权限档。
3. 对话中直接交办任务；派发回执带完成监视命令，挂后台即可在完成时唤醒主对话。

## v1.1 Web 配置台

- 固定地址 `http://127.0.0.1:18765/`：对话激活插件后可直接打开；也可脱机独立启动
  `python -m butler_lib.picker_http`——注意须在 `runtime/guanjia` 目录下执行
  （在仓库根目录等其他位置运行会报 `ModuleNotFoundError: No module named 'butler_lib'`；
  端口可用环境变量 `GUANJIA_PICKER_PORT` 覆盖）。
- 用法：先在面板登录账号、勾选各脚手架的模型顺序，然后设置 全局最大并发 MAX
  （1~100，默认 10）/ 单账号并发 X（默认 2）/ 防风控开关。
- 配好后主对话直接 `guanjia_dispatch` / `guanjia_workflow` 派单即可，无需再选
  模型/脚手架/账号。
- `deepseek_web` / `gemini_web` 为网页直连旁路，不进入队列调度。

## 行为要点

- 账号均摊：多账号按（在飞数、额度风险、轮转游标）排序选号；派发前按额度
  台账预检，全账号耗尽直接拒单并给出去路。
- 结果验收：支持产物/回复内容 `acceptance`；网页"配额提示被当任务产出"的
  假完成会被检出并标注 `deliveryUncertain`，不当成功验收。
- 查询结果与多路收结果：`guanjia_result` 默认 `summary` 回完整回复；并行多路用
  `detail="compact"`，预览默认 4000 字，被截断时回执给出 `replyFile`（完整回复落盘
  路径）与 `replyTruncated`。run 处于 unknown/无终态回执时可能有 `partialReply`
  （过程中已产出的文本）——先核对已有产物与部分回复，勿整单重派。
- 在途干预：`guanjia_steer` 实时纠偏、`guanjia_stop` 原生终止；异常失联后
  按 runner 进程证据对账，不凭空补账。
- 本地数据：运行记录在宿主数据目录 `guanjia/runs/`（回执、编排状态、工作
  副本），终态一天后由内置 GC 自动分批回收；执行者写出的项目文件不受影响。

## 仓库结构

本仓库只跟踪插件自身的源码与配置：

```
.mcp.json               MCP 服务声明
.qoder-plugin/          插件清单
bin/                    宿主钩子与 MCP 启动入口
hooks/                  钩子声明
skills/                 委托策略与工具使用说明
runtime/guanjia/        调度核心（butler_lib）
runtime/mcp/            MCP 工具实现与面板
```

`runtime/node/` 与 `runtime/python/` 是随包分发的第三方运行时（Node.js、嵌入式
CPython），已在 `.gitignore` 中排除，由发布打包时注入；从 Release 的 zip 安装
即可直接运行，无需自行准备。

## License

MIT，见 [LICENSE](LICENSE)。

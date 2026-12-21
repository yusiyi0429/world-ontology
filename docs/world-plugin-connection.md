# world 插件：连接与能力核对

对应 #276 的首项 #277。此交付复用远程 MCP/OAuth 和 `/v1/whoami`，提供可分发接入包与锁版契约之外的只读工具 `world_get_connection`。不修改冻结登记、写入动作、角色或既有本人确认规则。

连接查询每次从 HTTP 面读取当前主体、公司范围、角色和凭证访问级别，不沿用首次连接时的身份摘要。world 服务 v0.11.1 起另带服务的版本与内部构建号（`service.version`、`service.build`，取自 `/v1/whoami`；离线包镜像没有内部构建号、更早的服务端两项都没有，取不到的为 null）。迁移 0066 起 `scope` 另带公司名 `company_name`（控制面 `set-company-name` 设，给人看；没设或更早的服务端为 null，`tenant_id`、`company_id` 照旧）。`tenant_id` 是可改名的内部标识，接入方按 `scope_id` 认公司。只读凭证同样可查询；具体工作读取和写入继续由 HTTP 面按当前权限判断。

能力状态按实际连接分别表达。原 `/mcp`（冻结的 Agent 工具面）已于 2026-11-18 19:22（UTC+8）下线；插件使用 `/app/mcp`，已接通 Task 修改、有限本人动作、已同步工作项、获准来源及来源更正核对接口，写入仍须当前权限和逐项需要的确认。来源接口可用不代表已选择来源、来源平台已授权或已经采集；自动采集覆盖仍未知。当前状态不宣称其他来源没有工作或整套插件已经交付。

## 包格式与构建

`plugins/world` 包含 Agent Plugins 根清单和 Codex、Claude Code 兼容清单。全部连接通过远程 HTTPS 与 OAuth，包内没有 token 和环境变量插值。接入技能随包分发；`world-daily` 带两个收集本机会话的 Python 脚本，由技能按需运行；包内不带 hook。

维护方可在仓库的 `plugins` 目录运行标准 ZIP 构建：

```sh
uv run --project .. python -m zipfile -c ../artifacts/world-plugin/world-0.13.0.zip world
```

先创建输出目录。ZIP 只包含一个顶层 `world` 目录；成员安装交付包不需要运行此维护命令。安装验证应使用解压后的包，避免只检查源码目录。成员日常从公开仓库安装（见下节），ZIP 是公开仓库还没验证通过时的兜底。

### 发布到公开仓库

成员把公开仓库 `yusiyi0429/world-plugin` 加成一次插件市场（市场名 `world`），之后新版本自动到达，不再发 ZIP。公开仓库的根目录就是本仓库的 `plugins/`：两份市场清单（`.claude-plugin/marketplace.json` 给 Claude Code，`.agents/plugins/marketplace.json` 给 Codex）、公开 README（成员的安装步骤）、`LICENSE`、`world/` 和 `world-capture/` 都在里面，随普通 PR 评审。公开仓库只接受脚本生成的提交，不要在那里直接改，下次发布会覆盖。

一次性准备：建公开仓库，克隆到本机，默认分支 `main`。克隆自己的 git 身份不会用到，公开提交固定署名 `yusiyi0429`。

每次发版：

1. 在本仓库给要下发的插件升版本（这个插件的三份 `plugin.json` 和 README 的「工程包版本」写同一个，并且比公开仓库现有的大），PR 合并。宿主只在版本串变大时才下发。没改动的插件不升、不下发；`world-capture` 的任何一个文件变了，Codex 都要本人重新信任它的钩子，所以只在采集逻辑变了时才动它。`world` 的 README 里「需要 world 服务 vX.Y.Z 及以上」写 `--deployed` 那个提交的 `pyproject.toml` 版本。
2. 插件依赖的服务端版本已部署。
3. 在本仓库根目录运行：

```sh
uv run python scripts/publish_world_marketplace.py --public <公开仓库的本地克隆> --deployed <已部署的提交>
```

`--deployed` 必填：线上跑的是哪个提交只有发布记录知道，`/v1/health` 不报版本。`--commit` 默认 `HEAD`，要发已部署的那个提交时指向它。

脚本先把该提交的 `plugins/` 原样导出，全部通过才动公开克隆，不通过则列出全部原因：`plugins/` 没有未提交的改动；源提交已在 `origin/main`；`src`、`pyproject.toml`、`uv.lock` 与已部署的提交一致（插件不能跑在服务前面）；两份市场清单一致且恰好列出脚本里登记的插件（`world`、`world-capture`）、根目录没有多余条目、每个插件的三份 `plugin.json` 与 README 版本一致、有改动的插件版本比公开仓库的大、全树没有私有仓库名、人名、ADR 编号和票号（同一份 `check_public_tree` 规则 CI 也跑）；`world` 的 README 写的最低服务版本与已部署提交的 `pyproject.toml` 相同；没有发版时才填的占位「待填」（main 上可以留，CI 不查）；`claude plugin validate` 通过（找不到 `claude` 也拒绝，没有跳过开关）；公开克隆干净、在 `main`、与 `origin/main` 一致；公开克隆和公开 origin 都没有指向别处的同名 tag。

通过后，脚本在克隆里做一个提交，标题是这次下发的插件和版本（`world 插件 X.Y.Z`，两个都下发时是 `world 插件 X.Y.Z、world-capture 插件 A.B.C`），并给每个下发的插件打轻量 tag `<插件>-vX.Y.Z`。它的 tree 与本仓库 `<提交>:plugins` 的 tree 是同一个对象，可以用 `git rev-parse world-vX.Y.Z^{tree}` 对照。脚本不 push，最后一行是要你审过 diff 后自己执行的 `git push --atomic`，main 和这次的 tag 一起推，要么都到要么都不到。同名 tag 已存在且指向别处就拒发，同一版本只打一次 tag；0.12.3 及以前发的版本没有 tag，也不补。再运行一次会报 `pending`（已准备、未 push），只在本地缺 tag 时把它补打在已准备的提交上（上次在提交和打 tag 之间中断时）；push 之后再运行报 `published`，什么都不写。

## 验证

- HTTP/MCP 黑盒：无效身份、不同主体隔离、只读状态、未知客户端、当前角色/访问级别和能力缺项。
- 包：校验清单、MCP 连接与技能路径，再用宿主提供的校验器检查实际解压包。
- 真实接入：按实际客户端和系统组合记录版本、安装/登录过程、公司选择及本人任务读取；不以假的 HTTP 下游或清单通过替代此项。

普通事实记录与读回见 [记录交付说明](world-plugin-recording.md)。#279 将插件正常连接切至独立 `/app/mcp`，逐项准备、确认、提交和核对 Task 修改，见 [ADR-0018](adr/0018-personal-dialogue-application.md)；#280 的有限本人动作见 [交付说明](world-plugin-personal-actions.md)，#281 的跨 Agent 已同步工作项见 [持久化说明](world-app-work-items.md)。#282 的来源选择、必要增量归位、具体待办及待本人事项见 [来源交付说明](world-plugin-sources.md)：读取、转存和业务批准分别核对，来源正文不进入 MCP 运行日志，原始聊天和令牌不进入工作队列。来源可用、事实发生、接收、提交和读回时间分别保留。

持续采集与恢复仍由 #283–#290 接通；#291 与 #292 负责原三人真实闭环和五工作日观察。天枢会议 v2 的未定外部规则只按固定契约样例验证，样例不写业务事实；本包校验不证明真实来源联调、客户端安装或业务验收完成。

#288 的 `source_corrections` 能力与 [来源更正说明](world-plugin-source-corrections.md) 已接入同一应用面。`world_app_sources_impact` 读取准确来源/请求及历史与当前依据，`world_app_sources_reconcile` 只追加工作流核对和复核待办；它不批准新字段、撤销正式门或推定新来源版本有效。`world-source-corrections` 技能随 0.7.0 包分发。

格式依据：[OpenAI 插件打包](https://developers.openai.com/plugins/build/plugins)、[Claude Code 清单](https://code.claude.com/docs/en/plugins-reference)。Codex/Claude 的兼容配置使用 `http` 类型，Agent Plugins 清单使用 `streamable-http`；两者均依赖现有 world OAuth 发现流程。

#287 的本机历史选择随 0.8.0 包接入：prepare 先显示本人日历的七工作日建议，实际 history 范围经本人确认才保存。多日恢复沿原范围与进度补齐，旧来源选择缺范围时保留可读历史并停止新受管理写入；详见 [来源历史与恢复](world-plugin-source-history.md)。

#289 的 `source_notifications` 能力随 0.9.0 包接入，连接查询从当前 HTTP 适配/本人绑定投影状态，不把工具存在当作飞书已连接。默认 not_configured；工程验证只假官方 Feishu HTTP，真实配置、本人绑定和发送另行验收。见 [来源异常提醒](world-source-notifications.md)。

#290 的只读覆盖与阶段查询随 0.10.0 包接入：`world_app_sources_observability` 查覆盖与恢复，`world_app_sources_timing` 核原请求首次时点、试点目标及当前字段/来源。未知时点不补造，原回执不冒充实时覆盖；见 [阶段说明](world-plugin-source-observability.md) 和包内 `world-source-status` 技能。

#284/#285 的来源提炼随 0.11.0 包接入：`world-source-extract` 技能指导原来源 Agent 经本机组件的回环通道取自己格式的待提炼原文，交回 null 或有限 SourceItem，由组件用自己的连接沿原条目版本送出。原文、Agent 凭据与组件令牌互不交换；见 `packages/world-capture-host/EXTRACTION.md`（组件已下线，代码已删，看提交 `646aec6` 里的版本）。

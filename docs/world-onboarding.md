# 接入 world：本人应用插件

日常默认使用本人应用插件，地址 `https://world.iamyoshi.com/app/mcp`。这是个人维护的演示服务，里面是虚构数据；能读写什么由本人身份与当前权限判定。完整接入方式及实际验证范围见 [world 插件指南](../plugins/world/README.md)。老入口里远程 `/mcp` 2026-11-18 起已下线，本机 MCP 和两个老技能 2026-11-20 18:00（UTC+8）起下线，见本页最后一节。

## 零、日常默认：本人应用插件

从公开仓库 `yusiyi0429/world-plugin` 安装 world 插件，装法见下文「装插件，登录一次，核对身份」；也可在宿主 MCP 连接界面添加 HTTP/Streamable HTTP 地址 `https://world.iamyoshi.com/app/mcp`，选择 Authenticate。还没有账号的，在登录页点「第一次使用」拿配对码交给管理员开通，或者用管理员私下给的邀请码设密码；密码、邀请码和令牌不进入聊天。

登录页要点：

- 第一次用、手上有邀请码的，点「用管理员给的邀请码设密码」，设一个至少 8 个字符的密码。以后换电脑、换客户端，或者凭证被吊销了，都在登录页填邮箱和密码。登录签出的凭证不过期（ADR-0028）。
- 授权码要送到的不是本机地址时（例如在 Claude 桌面端的连接器里点「验证身份」，地址是 `claude://claude.ai`），输完密码会多一张确认页，写着要送到的地址。认得就点「允许」，页面显示「授权成功」，连接在应用里完成；地址不认识，或者这次登录不是你自己在 Agent 里发起的，点「拒绝」。
- 连续输错 10 次密码会锁 15 分钟。忘了密码，找管理员再签一个码重设。
- 登录页上有「使用 Google 账号登录」的，可以用它代替密码。已有 world 账号、第一次用时页面会说「还没连到 world 账号」，照提示用邮箱和密码登录一次就连上。还没有账号的，点「第一次使用」，把页面给的配对码交给管理员开通。
- 登录页上有「用飞书登录」的，点它、在飞书里确认就行，不用密码。第一次按你的飞书企业邮箱（`@example.com`）对上 world 账号；提示「还没连上 world」时，把页面上那串 `union_id` 交给管理员。邮箱和密码照旧能用。

连接后让 Agent 核对本人、公司、角色和实际工具。查询、普通记录、Task 修改及已支持的本人动作在原对话办理，具体动作以支持清单为准。重要变更先看清准确差异再明确决定，后续保存、提交、读回由 Agent 接续；换 Agent 时从已同步工作项恢复。来源读取/转存及自动采集分别授权，登录或安装不自动启用采集。

经插件的每次调用都会在服务的运行日志里记一行，记什么、留多久见 [world 插件指南里的「world 调用留下的记录」](../plugins/world/README.md#world-调用留下的记录)。

插件新版本从同一个公开仓库自动到达。Claude Code 要先打开该市场的自动更新（下文「装插件，登录一次，核对身份」里有），打开后新版本在会话开始后约 10 分钟内下载，下次启动生效；Codex 每次启动时更新市场和已装的插件，不用设置。本机来源组件使用产品更新入口。签名渠道未配置、工具缺失或服务尚未升级时交维护方处理，日常成员无需安装 Python、编辑配置或执行命令补正常流程。源码可用、连接成功和真实升级/业务验收分别核对。

## 装插件，登录一次，核对身份

下面由你本人的 Agent（Codex 或 Claude Code）在你的电脑上做，改动前你在对话里确认。维护方不代改你的配置。从公开仓库装，不再收压缩包：

- Claude Code：`claude plugin install world --marketplace yusiyi0429/world-plugin`。然后让你的 Agent 在 `~/.claude/settings.json` 的 `extraKnownMarketplaces` 下，给 `world` 加上 `"autoUpdate": true`，改之前它会先问你。重启，运行 `claude mcp login plugin:world:world` 登录一次（会打开浏览器）。
- Codex：`codex plugin marketplace add yusiyi0429/world-plugin`，再 `codex plugin add world@world`（也可以在 `/plugins` 里装）。重启 Codex，运行 `codex mcp login world` 登录一次（会打开浏览器）。
- 之前用压缩包装过 world 插件的，先删本地来源：`claude plugin uninstall world@world-local`，再 `claude plugin marketplace remove world-local`。
- 用 Google 账号或邮箱密码登录，选公司。还没有账号的，按上文先开通。然后问一句「核对 world 的身份和可用能力」，确认显示的是你本人。连不上时先看浏览器能不能打开 `https://world.iamyoshi.com/v1/health`。

## 写日报和日终查漏要 Python

`world-daily` 写日报和日终查漏都要本机有 Python：第 0 步先跑脚本选日、定走哪条路。`world-daily` 的脚本先用 `~/.world/venv` 里的 Python，所以这个目录留着，别删。本机没有可用的 Python 时跑不了 `world-daily`，这是已接受的缺口。这时先用 `world-record` 在对话里记。问事、记事、办门不需要 Python。上文说的「日常成员无需安装 Python」不包括 `world-daily`。

## 老入口已下线

远程 `/mcp` 连接 2026-11-18 19:22（UTC+8）起已下线、答 410；本机 MCP（`world-mcp`）和两个老技能（老的 `world` 和老的日进展技能）2026-11-20（周五）18:00 起下线，本机老 MCP 用的旧凭证由维护方吊销，你不用自己吊销。

本机还留着老入口的，可以删掉（Windows 上 `~` 是 `%USERPROFILE%`）：Codex `~/.codex/config.toml` 里的 `[mcp_servers.world]` 段（连同 `[mcp_servers.world.env]`），Claude Code 的 `world` 连接（`claude mcp remove world -s user` 或 `-s local`），手工加过的 `/app/mcp` 连接（插件自带一个，留两个会重复），老技能 `~/.claude/skills/world*`、`~/.agents/skills/world*`。日进展定时任务的提示词换成插件里的 `world-daily`（Claude Code 里是 `/world:world-daily`），`~/.world/daily.json` 原样沿用。`~/.world/agent.token` 和 shell 配置里的 `WORLD_*` 不用你动，凭证吊销后它们自然用不了。

`world` 命令行和 `world-gate` 不再是成员的入口，本页不介绍。它们只留在维护方的机器上，给维护方的工具用，何时下线另定。

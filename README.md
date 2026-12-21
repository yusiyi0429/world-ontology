# World Ontology

[![ci](https://github.com/yusiyi0429/world-ontology/actions/workflows/ci.yml/badge.svg)](https://github.com/yusiyi0429/world-ontology/actions/workflows/ci.yml)
[![acceptance-smoke](https://github.com/yusiyi0429/world-ontology/actions/workflows/acceptance-smoke.yml/badge.svg)](https://github.com/yusiyi0429/world-ontology/actions/workflows/acceptance-smoke.yml)

企业经营上下文服务：让公司真实的经营信息持续进入同一个地方，人和 Agent 按权限取到带出处的上下文，改动经有权的人确认后带版本写回，供下一次使用。

底下是同一个治理内核：PostgreSQL 保存权威状态与审计记录，版本化 S3/MinIO 保存原始证据，API 只接受有权限、带版本和幂等键的动作，Worker 执行已授权的外部效果。当前主线协议是 `world/0.3`（业务世界模型），与 0.2 并存。

> 这是公开源码仓库。文档、测试与示例里的域名、地址、主体、公司与业务记录都是占位或合成数据（`example.com`、`<scope>`、随机 scope 等），不对应任何真实实例或人员。实例的内部部署记录不随仓库公开。

## 快速开始

需要 Python 3.12+、[uv](https://docs.astral.sh/uv/)、Docker（跑有库测试与验收）和 Node 22（只在改 `packages/world-capture` 时需要）。

```bash
git clone https://github.com/yusiyi0429/world-ontology.git
cd world-ontology
uv sync --frozen --extra s3                  # 安装锁定依赖（S3 证据存储需 extra）
uv run pytest tests -q -m "not db"           # 无库测试，不需要数据库
```

要起服务或跑有库测试，先起本机隔离的 PostgreSQL＋MinIO（随机凭据写在被忽略的 `.runtime-acceptance/`，见 [acceptance/runtime](acceptance/runtime/README.md)）。默认的 MinIO 镜像上游已删，新机器先设 `WORLD_ACCEPTANCE_MINIO_IMAGE`、`WORLD_ACCEPTANCE_MC_IMAGE`，CI 用的值在 [acceptance-smoke.yml](.github/workflows/acceptance-smoke.yml)：

```bash
python3 acceptance/runtime/infra.py up
python3 acceptance/runtime/infra.py run -- .venv/bin/python -m uvicorn memory_service_app.main:app --host 127.0.0.1 --port 8010
python3 acceptance/runtime/infra.py run -- .venv/bin/world-worker
```

API 与 Worker 用应用角色连库，迁移（`uv run world-migrate`）与控制面（`uv run world-control`）只认迁移所有者身份（`MIGRATION_DATABASE_URL`）；两者必须是不同的数据库身份。

## 现有功能

### 业务世界模型（`world/0.3`、`0.2`）

- **对象**：公司、战略、责任单元、长期目标、周期目标、Mission、Task、Activity，各有责任人和上下级主干；人与 Agent 是由身份和角色指派投影出来的责任主体，不是一类对象。
- **写入**：记事件、写状态快照、建对象与修订、指派、开始与交付、提出并流转问题。承诺、确认等门由有权的人记，也可经委托让 Agent 代记并留下代记标注。每次写入都分准备与提交两段，带乐观并发、幂等键和回执。
- **读取**：取对象、状态与事件，列对象、按外部引用找，名册（域、人与 Agent、角色指派），待办的门。取上下文沿主干组装成按六问组织、带引用的上下文包，每次都留存；另有按公司取全局材料的只读入口，供会议分析。
- **版本**：0.3（2026-10-15 锁版）与 0.2（2026-09-30 锁版）并存，没升级的 scope 照用 0.2；事件按记录时的契约版本解释。契约见 [0.3](docs/contracts/world-0.3.md)、[0.2](docs/contracts/world-0.2.md)，登记与 profile 的钉定哈希见[锁版检查点](docs/world-v03-freeze-checkpoint.md)。契约、登记或 profile 再改，都要追加重钉迁移。

### 接入

| 入口 | 给谁用 | 做什么 |
| --- | --- | --- |
| HTTP（`/v1/world/*`、`/v1/actions`、`/v1/objects*`、`/v1/context-packs`） | 下游业务应用、脚本 | Bearer 凭证；一人一枚本人凭证，另有只读凭证（只能读、能取上下文） |
| world 插件（远程 MCP `/app/mcp`） | 成员的 Agent（Codex、Claude Code 等） | 邮箱加密码或 Google、Microsoft 账号（配了才有）经 OAuth 登录；对话里准备并核对普通事实、审阅并应用一处 Task 改动、办有限的个人动作（门、创建、指派、开始、交付、委托的登记与撤销等）；工作项跨 Agent 保存与恢复；获准来源（会议结论、工作交接、本机会话）按增量归位到准确 Task，来源更正与覆盖可查。见[接入包](plugins/world/README.md)、[接入说明](docs/world-onboarding.md) |
| 命令行 `world`、`world-gate`、`world-task-writeback` | 维护方 | [命令行](docs/world-cli.md)；`world update` 从服务取它在跑的版本 |
| world-capture 插件（本机采集） | 愿意让本机会话持续进入 world 的人 | 钩子、后台轮与子命令由一个 Go 启动程序跑（[ADR-0026](docs/adr/0026-capture-launcher-in-go.md)）。钩子每轮读本会话新增的记录，先过一道规则，再按会话分组做不带工具的判断，最后经 world 插件的连接送出；每周另抽已挡下与判成 null 的条目复核（[ADR-0025](docs/adr/0025-capture-judge-by-session.md)）。见 [`plugins/world-capture`](plugins/world-capture/README.md) 与 [ADR-0024](docs/adr/0024-capture-in-world-plugin.md) |

老入口（远程 MCP `/mcp`、本机 MCP 的旧凭证与两个老技能）已于 2026-11 下线：远程 `/mcp` 答 410，老技能已从仓库删掉，本机 `world-mcp` 的代码还在。原 World Capture 桌面组件也已下线、代码已删（退回做法见 [docs/world-capture-rollback.md](docs/world-capture-rollback.md)）。

面向下游业务应用的两组应用接口：`/v1/task-writeback/*`（会议结论到 Task 的审阅式写回，[接口](docs/task-writeback-v01.md)）；`/v1/world-service/sources/*` 与 `/v1/world-app/service-candidates`（控制面登记的服务来源，只能写到被限定的目标）。公司全局取材见[说明](docs/world-company-context.md)，来源异常提醒（飞书，需配置，默认关）见[说明](docs/world-source-notifications.md)。

### 治理内核与运维

- **治理**：不可变的对象修订与回执，业务、审计与回执同一个事务；每个 scope 一道授权栅栏，行级安全按 scope 生效；允许谁做哪个动作写在库里的激活策略里。证据（legacy 与 Contract-A）进版本化对象存储，库里只存哈希与版本；存储不可用回 503 `EVIDENCE_UNAVAILABLE`，不降级。
- **忙与不可用分开**：等栅栏超时、语句超时、连接池借满回 503 `SERVICE_BUSY` 并带 `Retry-After`，什么都没提交；调用方照说明重试，写入沿用原幂等键。
- **Worker**：持久任务队列（租约、重试、心跳），任务类型是白名单；外部效果在执行时重新校验当前授权。
- **控制面** `world-control`：只认迁移所有者身份，单事务、失败全回滚。装 profile、登记与策略，签发、轮换与吊销凭证和邀请码，停写，把 scope 从 0.2 原地升到 0.3，配置服务来源，以及结构核心的两条命令 `install-structure-policy`、`structure-apply`（名册与域的改动按[结构规则](docs/adr/0022-structure-management-by-authorized-people.md)办，改前改后都留历史；暂不开 HTTP）。
- **追踪（默认关）**：world-mcp（`WORLD_MCP_TRACING=langfuse`）与 runtime-api（`WORLD_RUNTIME_API_TRACING=langfuse`）可各自把调用记到自建的 Langfuse，trace id 跟着 `X-Request-ID` 走。凭证先抹、私钥只从文件读、单值有截断上限；读请求按 `WORLD_RUNTIME_API_TRACING_READ_SAMPLE_RATE` 抽样，失败与慢请求全记。trace 里会有调用主体的显示名与请求正文，开启前要定好谁能看、留多久：记什么、不记什么见 [`src/world_mcp/tracing.py`](src/world_mcp/tracing.py) 顶部说明，按天汇总后删除见 [`scripts/langfuse_daily/`](scripts/langfuse_daily/README.md)，环境变量见[部署文件](deploy/offline-release/compose.external.yaml)。

### 兼容入口

与 0.3、0.2 并存，各自保留对象含义、角色与生效规则，语义互不改写（[ADR-0001](docs/adr/0001-world-protocol-beside-frozen-method.md)）。

- **legacy v0.2**：DRI 交付闭环（派单、v1、退回、v2、验收），[契约](docs/runtime-v0.2-dri-delivery-contract.md)。
- **Contract-A 的 A1**：协议登记、归属与围栏，[说明](docs/runtime-a1-protocol.md)。
- **早期客户端的只读接口**：`/api/v1/context/*`、`/api/v1/entities*`，走 `ADAPTER_AUTH`。
- **叙述兼容**：`POST /v1/context-graph/narrative`，默认关闭（`WORLD_NARRATIVE_ENABLED`），只读，不产生业务记录，[契约](docs/narrative-convergence-contract.md)。

### 已退役

`world.method/0.1`–`0.5`、Workspace 场景、治理工作台与看板读面、A2 公司组合、A3 执行交接已删除，`world/0.1` 的写入已撤、只留读历史；对应的写入与路径一律被拒，对接方的影响见 [v0.11.0 发布说明](docs/releases/v0.11.0.md)。

## 部署与发布

- **版本**：当前源码版本 0.13.0（`pyproject.toml`），[发布说明](docs/releases/v0.13.0.md)，历史版本见 [docs/releases/](docs/releases/)。tag、包版本、离线包与镜像标签用同一个版本号。本仓库暂未发布 GitHub Release，需要离线包时按下面的做法从源码构建。
- **改名**：2026-11 起命令、包、模块、环境变量、镜像与协议 id 都用 `world` 前缀，迁移与契约随之原地改写、钉定哈希重算；改名前建的库不能用现在的代码升级，只能新建（[ADR-0031](docs/adr/0031-rename-prefix-in-place.md)）。
- **离线包**：每个架构一个，只含两个镜像 `world-ontology/runtime`、`world-ontology/worker`（API 镜像自带备份用的 PostgreSQL 17 客户端，另有一个名字 `world-ontology/mcp` 只给 world-mcp 用）和外接版部署文件，另附 wheel、sdist、`SHA256SUMS` 与 manifest。库与对象存储由使用方提供（[ADR-0019](docs/adr/0019-world-external-database.md)），下游业务应用与宿主机 Nginx 不在包内。做法见[离线包](deploy/offline-release/README.md)。迁移只追加，升级后要跑 `db-admin grants` 与 `verify`；根目录没有可直接投产的 Compose。
- **实例脚本**：[deploy/world-02/](deploy/world-02/README.md) 是 world 实例的部署、加域、加主体与调角色脚本和 env 样例，换版用[外接版换版套件](deploy/world-02/external-swap/README.md)（`.env` 按 digest 引用镜像）。文中的地址都是 `world.example.com` 一类占位。正式 profile 尚未放开（[ADR-0008](docs/adr/0008-enterprise-identity-and-formal-profile-path.md)）。

## 代码结构

| 目录 | 用途 |
| --- | --- |
| `src/memory_service_runtime/governed/` | 治理内核：对象、动作、授权、证据与回执，world 0.2、0.3 与 legacy、Contract-A 的实现，OAuth 登录 |
| `src/memory_service_runtime/` | 持久队列与 Worker |
| `src/memory_service_app/` | FastAPI、迁移（只追加）与配置 |
| `src/memory_service/` | 更早的 Memory 核心 |
| `src/adapter/` | 保留的早期客户端只读接口 |
| `src/world_mcp/`、`src/world_cli/`、`src/world_gate/` | `world-mcp`（含远程入口）、`world`、`world-gate` |
| `plugins/world/`、`plugins/world-capture/` | world 插件包；本机采集插件（Go 启动程序的源码在 `launcher/`） |
| `packages/world-capture/` | 本机来源增量库（Node），留作 world-capture 读取的对照基准 |
| `acceptance/` | 各协议的独立验收矩阵，每个目录有自己的 README；退役家族的在 `_retired/`，不再复跑 |
| `verification/` | 撤权栅栏、停写与效果租约，以及本机采集队列的 TLA+ 模型 |
| `experiments/` | world 0.1、0.2 的播种与实验 |
| `deploy/` | 离线发布与 world 等实例 |
| `docs/` | 契约、ADR、发布说明与验收报告；术语表在根目录 [CONTEXT.md](CONTEXT.md) |

改代码时检查抓不到、要自己守的约束与贡献约定见 [AGENTS.md](AGENTS.md)（`CLAUDE.md` 只引入它）。Python 包名 `world-ontology`、模块名与命令名今后保持兼容。

## 测试

[CI](.github/workflows/ci.yml) 在每次推送 main 与每个 PR 上跑下面这组检查，本地命令相同：

```bash
uv sync --frozen --extra s3
uv run pytest tests -q -m "not db"          # 无库测试，不需要 DATABASE_URL
uv run lint-imports                          # governed 的 import 分层
uvx ruff@0.16.7 check --select E9,F63,F7,F82 src tests acceptance scripts deploy experiments
npm --prefix packages/world-capture test     # 本机来源增量库（Node 22）
python3 acceptance/runtime/infra.py up       # 本机隔离 PostgreSQL＋MinIO；CI 用 attach 接一次性服务容器
python3 acceptance/runtime/infra.py run -- .venv/bin/python -m pytest tests -q -m "db and not owner"
python3 acceptance/runtime/infra.py run --migration -- .venv/bin/python -m pytest tests -q -m owner
uv build
```

要数据库的测试都标了 `db`，没有 `DATABASE_URL` 时直接失败。应用角色那一轮在 RLS 生效下跑全部数据库测试，迁移所有者那一轮只跑标了 `owner` 的。这些测试不代替各协议的独立验收矩阵：矩阵按 `acceptance/` 下各目录的 README 运行，新建隔离库统一用 [`acceptance/isolated_db/database.py`](acceptance/isolated_db/README.md)。另有几条按改动路径触发的工作流：`acceptance-smoke`（runtime 业务组与 world 0.3 矩阵）、`authority-fence` 与 `capture-queue`（TLA+ 模型）、`world-capture-plugin`。

## 数据与凭据

- 测试与示例一律用随机 tenant/organization scope 和合成数据，不用真实人员、公司或业务记录；业务记录经治理路径播种。
- 不提交凭据、`.env`、本地验收凭据（`.runtime-acceptance/`）与运行产物（`artifacts/`）。
- 提 issue 或 PR 时不要贴令牌、内部地址或真实业务数据；日志和报错先脱敏。

本仓库以独立源代码快照初始化，来源及基线见 [SOURCE_PROVENANCE.md](SOURCE_PROVENANCE.md)。

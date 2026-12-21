---
name: verify-capture-queue
description: 改 World Capture 后台轮时用：plugins/world-capture/launcher 的 round.go、rules.go、capture.go 的入队（readIncrement）、main.go 的 worker。评估这类改动（调重试上限、改失败分类、探针或间隔规则、让多个后台轮并行、把送出挪进判断循环），或 tests/test_capture_queue_ci.py 报 anchors.tsv 里的代码行没了时也用。用 TLA+ 模型核四条规则：入队的候选最终都出队；两轮间隔不会一直停在 4 小时；登录类失败后本人登录好、过 30 分钟间隔就不再挡；判断调用的环境故障（准备照常、每次判断都失败）不会让好的条目按 judge_failed 落盘。
---

# 核采集队列

模型在 `verification/capture_queue/`：`CaptureQueue.tla` 是规格；`CaptureQueue.cfg`、`CaptureQueueFlaky.cfg` 描述现有代码；`mutations/` 里每份配置关掉一道防线或退回到 #462、#474 之前；`gaps/` 记录已知缺口；`anchors.tsv` 记着每道防线在代码里的那几行；`check.py` 一次跑完全部配置（TLC 的版本、校验和与运行器在 `verification/authority_fence/check.py`，两个模型共用一份）。

## 核的是什么

四条规则，坏了会怎样，守它的代码，关掉那道防线后会失败的配置：

| 规则 | 一句话 | 坏了会怎样 | 守它的代码 | 变体（`mutations/`） |
| --- | --- | --- | --- | --- |
| `CandidateLeaves` | 入队的候选最终都出队：判成后送进 world、判为 null 落盘，或按 null 落盘（`judge_failed`、`invalid_increment`、422 两次） | 条目永远留在队列，每轮都排进来、每轮都花一次判断 | `judgeEffects` 单独判失败满 3 次按 null 落盘 | `Before462Missed`（#462 之前，毒条目每次被漏判） |
| `GapRecovers` | 只要队列里还有条目，两轮间隔不会从某一刻起一直停在 4 小时 | 同一种格式所有会话的候选都只能每 4 小时判一次（#462 当时的现象） | `judgeEffects` 的上限；`judgeAlone` 与装批让失败过的候选单独成批；`judgeBatch` 判断调用不论报成哪一类失败都先发探针，探针成功由 `judgeOutcomeOf` 记成 `call_failed` | `Before462`（#462 之前，毒条目每次让整批答坏）、`JudgeFailureCap`、`AloneBatch`、`CallFailureCounts`（毒条目每次让判断调用失败）、`ProbeAnyClass`（报错看着像限流时不发探针） |
| `LoginRecovery` | 最近一轮是登录类失败，本人登录好以后过 30 分钟，间隔就不再挡下一轮 | 登录好了还要等到 4 小时（#474，飞书管理员 11/19 在 Windows 上碰到） | `gate` 里登录类的轮不翻倍、不计数 | `Before474` |
| `NoGoodDropped` | 判断调用的环境故障（准备照常、每次判断都失败）期间，不是毒条目的候选不会按 `judge_failed` 落盘 | CLI 升级后不认判断才用的参数时，好的条目几轮后全按 `judge_failed` 出队、没进 world（单条约 3 小时，同批多条约 11 小时） | `judgeBatch` 判断调用失败后先调 `probe`，探针也失败就整轮停下、什么都不记 | `JudgeProbe` |

毒条目有三种：`unreadable`（它所在的批回复读不出 `results`）、`missed`（别的照常判，就是漏了它的 `key`）和 `callFails`（它所在的批那次判断调用本身失败，紧跟着的探针照常成功）。失败按报错的字样归类，CLI 把毒条目的原文回显进报错、原文里碰巧有限流或登录的字样时，看着就像环境的问题，所以 `callFails` 报成哪一类（`CallClasses`：登录类、网络与限流一类、别的类）都可能。环境故障和 `callFails` 在判断那一次看起来一样，失败的类也分不出它们，分别靠的是探针：故障期间探针也失败。现有代码的配置里，它每一次判断都可以任选一种。`CaptureQueueFlaky.cfg` 再让另一条候选也可能答坏、漏判、交不合规的结果，world 也可能 422 拒收：`CandidateLeaves`、`GapRecovers` 照样成立，靠的是三处上限（单独判 3 次、不合规 2 次、422 两次）。那里不核 `NoGoodDropped`：另一条候选自己每次都被漏判，按 `judge_failed` 落盘是上限该做的。

`anchors.tsv` 把六道防线各钉在 `rules.go`、`round.go` 的几行上，`tests/test_capture_queue_ci.py` 逐行核还在。有人删了或改了这几行（比如把 #462 的修复去掉），无库测试先红，报出是哪道防线。`ProbeAnyClass` 和 `JudgeProbe` 钉在同一行（判断失败后调探针的那一行）：在判断失败和探针之间加回一个按类返回的分支（等于 `ProbeAnyClass = FALSE`）不删任何一行，锚点看不出来，要靠第 1 步对照步骤表。

## 1. 先看改动碰没碰覆盖的代码

```bash
git diff --stat 630e1d49c9f37c79fb958477d690cba40fd5547f -- plugins/world-capture/launcher/round.go plugins/world-capture/launcher/rules.go plugins/world-capture/launcher/capture.go plugins/world-capture/launcher/main.go
```

命令里的路径就是 `verification/capture_queue/covered-paths.txt` 那一份（写全是为了能原样粘贴运行）。覆盖清单加减文件时三处一起改：那份文件、这条命令、CI 的触发路径（`.github/workflows/capture-queue.yml`）；`tests/test_capture_queue_ci.py` 守着三处一致。命令里的提交就是下面「覆盖清单」记的同步提交。它拿工作区和同步提交比，看不到还没 `git add` 的新文件。

有输出时，对照下面第 3 步的步骤表看改的是不是表里的函数；再跑 `uv run pytest tests/test_capture_queue_ci.py -q`，看 `anchors.tsv` 里的行还在不在。没碰到覆盖的代码、锚点也都在，就到此为止。

## 2. 跑

```bash
uv run python verification/capture_queue/check.py
```

本机（18 核）约 2 分钟，最后一行是「全部符合预期」才算过。PR 或 main 改到上面那份路径清单、模型、共用的运行器或本说明时，CI 自动跑这一条，并在 PR 上列出改到了哪些被覆盖的文件。CI 过了只说明模型自洽：第 1 步的对照、第 3、4 步的判断仍要人做。`--trace` 打出每个失败配置的反例；在后面加配置名，只跑那几份，比如 `check.py --trace CaptureQueue Before462`。

工具是钉死版本的：TLC 2.19（`tla2tools` 1.7.4，带 sha256 校验）和 Java `zulu-21.50.19.0`，都经 mise 取，版本记在 `verification/authority_fence/check.py`。脚本不会自己安装；找不到时会打印 `mise install` 命令，要不要装由本人决定。

每一行是一份配置：

- `CaptureQueue.cfg`：现有代码，期望 `pass`，另核 `NoGoodDropped`。两个钩子同时跑，毒条目三种都可能（`callFails` 报成哪一类都可能），另一条候选照常判，登录失效一次、非登录类调用失败一次、判断调用的环境故障一段（可以连着好几轮，在任何两步之间开始、结束），约 135 万个状态、70 秒。
- `CaptureQueueFlaky.cfg`：现有代码，另一条候选也可能答坏，world 也可能 422。只放一个钩子、不放环境故障，约 73 万个状态。放一段环境故障约 235 万个状态、2 分钟，2026-11-23 跑过一次也通过，为了跑得快没放进来。
- `mutations/*.cfg`：期望 `violates <规则>`。`Before462`、`Before462Missed`、`Before474` 是修复之前的规则；`JudgeFailureCap`、`AloneBatch` 各只关 #462 的一半；`CallFailureCounts` 退回到判断调用失败就整轮停下、什么都不记（原来的已知缺口 `PoisonFailsJudgeCall`）；`JudgeProbe` 退回到判断调用别的类失败直接记 `call_failed`、不发探针（第四道防线刚补上时就是这样），期望 `violates NoGoodDropped`；`ProbeAnyClass` 退回到只有别的类的判断失败才发探针，登录、网络、限流这几类直接整轮停下、什么都不记（`a5b00f9b` 的代码），期望 `violates GapRecovers`（报错看着像登录类时间隔不翻倍，`CandidateLeaves` 也不成立，2026-11-23 另跑过）。
- `gaps/*.cfg`：已知缺口，期望 `violates`，见下文。

读每份结果（包括通过的）都照 pstack 的 `/statechart` skill 做。这个 skill 只有本人输入 `/pstack:statechart` 才会启动，模型用 Skill 工具调不了；在 Claude Code 里先读它的 SKILL.md，再照着做。没设 `TLA2TOOLS` 时，它的脚本会自己用 mise 安装缺的 TLC 和 Java；先把 `TLA2TOOLS` 和 `JAVA` 指到 `check.py` 用的那两份，没有就先问本人。它把每条违反画成最短路径，用平实的话写出来；配置通过时，它画出状态之间怎么走。变量名对读者没有意义，要按它的说明写一个视图，箭头上的字可以照第 3 步的步骤表写。把它的输出交给本人，不要直接贴 TLC 原文。

## 3. 分清真 bug 和模型错

- **现有代码的配置失败**：拿反例逐步对照下面的步骤表，在代码里走一遍。每一步代码都允许，顺序也允许，就是真 bug：用代码的话报告这条路径，不要削弱规则，也不要为了让检查通过去改模型。只要有一步代码不允许（比如模型让一轮没准备就判断，或让 gate 在 `too_soon` 时放行），就是模型错了：把那个动作的使能条件改得和代码一致，再重跑。
- **某份 `mutations/` 配置变成 `pass`**：模型已经察觉不到这道防线被拿掉。通常是有人合并了步骤、改了动作的条件，或者让环境少了一种走法（比如去掉了 `unreadable`）。要修的是模型，不是变体。
- **`gaps/` 配置变成 `pass`**：缺口可能已经补上了。先在代码里确认，再把期望改成 `pass`，把这条规则挪进现有代码配置的规则里。补上的是一道新防线时，照第 4 步写成开关，这份配置关掉开关、挪进 `mutations/`（`CallFailureCounts` 就是这样来的）。
- **`anchors.tsv` 的测试红了**：代码里那道防线的行没了或改了。先判断改动在模型里等于什么：删掉了 `if alone >= limitJudgeAlone` 那一段，就是 `JudgeFailureCap = FALSE`，跑 `check.py --trace JudgeFailureCap` 看会坏哪条规则；只是换了写法、行为没变，按第 4 步更新锚点和同步提交。

步骤表（模型里的动作 → 代码；行号按同步提交）：

| 动作 | 代码 |
| --- | --- |
| `Capture` | `capture.go` `readIncrement`：先列队列（696）、再读 `delivered/`（697），两边都没有才写 `queue/<格式>/<名字>.json`（713、725）。新条目只入队一次 |
| `Decide` | `main.go` `worker` 读完增量就调 `decide`（219–220）；`round.go` `decide`（105–170）：`planRound` 的 `p.due`（119），读 `rounds/`（140），`round.lock` 在不在（142），`gate`（150），`run`（162） |
| `Begin` | `round.go` `round`（263）：`r.started`（266），`enterLock` 的 `os.Mkdir`（268、305）建不成就返回；`run`（343）的 `makePlan`、`settle`（374–375） |
| `Prepare` | `round.go` `run` 有要判的候选才调 `prepare`（377）；`prepare`（552–598）：一次 `call("prepare")`（574），`prepareOutcomeOf`（`rules.go` 1190）。失败整轮停 |
| `Judge` | `round.go` `judgeBatch`（606–655）：`judgeBudget` 不够返回 2（607–610）；`call("judge")`（612），失败了不论哪一类都先调 `probe`（613–617，673–684：同样的命令行和 `judgeInput` 拼的提示词，这一批换成 `rules.go` 的 `probeBatch`（761–764）；没时间交 2，探针失败 `r.fail` 记探针那次的失败、交 1）；`judgeOutcomeOf`（618，`rules.go` 1212；调用失败整批记 `call_failed`，1226）；`judgeEffects`（623，`rules.go` 544–588）；`applyEffects`（628）；读不出或调用失败的批记 `failed_batches`（629–636）。判断失败的类（`CallClasses`）是 `rules.go` `classify`（1027）按报错字样认的 |
| `Send` | `round.go` `run` 判断之后的 `makePlan`、`settle`（389–390），`sendBatch`（392，686–753；`sendEffects` 在 `rules.go` 607），`reportRun`（397，回执失败不算这一轮失败） |
| `EndRound` | `round.go` `round` 写 `rounds/<round_id>.json`（284–290），`defer releaseLock`（271） |
| `Doubling`、`GapTicks` | `rules.go` `gate`（1566–1603）。`streak`、`dbl`、`lastLogin` 就是它从 `rounds/` 往回数出的 `failed`、`doubling` 和最后一轮是不是登录类 |
| `JudgeAlone`、`Pack` | `rules.go` `judgeAlone`（236–242），`planRound` 末尾的装批循环（432–458） |
| `Judged`、`Record` | `rules.go` `judgeEffects`（544–588）一条候选的那一段；`Record` 另记 `lost`，代码里没有 |
| `Tick`、`Break`、`Restore` | 环境：过 30 分钟；world 令牌被拒或模型账号登录失效；本人重新登录 |
| `FaultStart`、`FaultEnd` | 环境：判断调用开始每次都失败（CLI 升级后不认判断才用的参数、服务一直报错），准备、送出、回执照常；故障过去（本人升级或退回 CLI、服务恢复） |

一步合成一个动作的依据：一轮持着 `round.lock`，同一时间别的钩子进程只能读增量、入队，`decide` 看到锁就不起；入队只写新的队列文件，后台轮只删它读到过的名字，先记 `delivered/` 再删队列文件。所以一轮里的每一步（一次调用加它的落盘）和钩子的入队交换顺序，结果不变。`decide` 先读 `rounds/`、再看锁、最后 `mkdir`，代码里不是一步：模型把前两样合成 `Decide`，`mkdir` 单独是 `Begin`，后一个钩子在两步之间看漏前一轮的情况由 `TwoHookRace` 走到。

## 4. 有意改了行为时，让模型跟上

- **拿掉或换掉一道防线**：在现有代码的配置里把对应开关设成 `FALSE`，跑 `check.py CaptureQueue`，看哪条规则失败。失败的那条就是这次改动的代价，要交给本人定，不能删规则。换上了另一道防线，就在 `.tla` 里写出它，在 `anchors.tsv` 钉上它的行，并加一份 `mutations/` 配置证明关掉它时规则会失败。
- **改了上限、间隔或失败分类**（`limitJudgeAlone`、`1800<<doubling`、`loginRound` 的类别）：改 `.tla` 里对应的常量或运算，改 `anchors.tsv` 里的行，再跑。
- **改了一轮的步骤或顺序**（比如把送出挪进判断循环、让两种格式各用一把锁）：改对应的动作，让每个不可分的步骤仍是代码里一个不可分的步骤，注释写明它对应的代码。补上了 `gaps/` 里的缺口就照第 3 步挪配置。
- 每份配置第二行或第三行的 `\* expect:` 写着期望结果，`check.py` 就按这一行判。新加配置也要写这一行。
- 确认模型仍然描述新提交的代码之后，再把下面的同步提交挪到那个提交，并更新步骤表的行号。没确认就不要挪。

## 范围与假设

核过的：一种格式、两条候选（毒条目和另一个会话的一条，入队先后两种都穷举，第二条可以在任何时刻入队）、两个同时跑的钩子、一次登录失效（失效期间可以连败任意多轮）、一次非登录类的调用失败（准备、判断、送出任一次）、一段判断调用的环境故障（可以连着任意多轮，在任何两步之间开始、结束，包括一轮的两批之间）。时间按 30 分钟一格，间隔 30 分钟、1、2、4 小时都走得到。在这个范围内，所有交错和模型、world 的各种答法都查过。一次通过只说明这个模型在这个范围内成立，不代表整个系统都对。

假设：

- 本人一直在用 Agent（钩子不断触发），时间在走，登录失效了本人终究会重新登录，环境故障终究会过去。模型怎么答、world 收不收不要求公平。
- 一轮不跨 30 分钟的格（硬时限 20 分钟），持锁期间不走表；轮不会被杀在半路（崩溃、`TERM`、锁过期被接手都不建模）。
- 入队的候选都当可判：会话里等后文（后面已有 3 条、会话结束、静默 30 分钟）那一段不建模；起轮的 `waited`（最早一条等满 30 分钟）也不建模，有条目就可以起。
- `failed_batches` 和失败的轮都写进 `rounds/`；`gate` 读得出全部记录（`rounds/` 坏了时 `roundsOfFormat` 当没有记录，这不建模）。
- world 没登录、模型照常时，判断照样能做；模型没登录时判断那次失败。两种都穷举，合成一个「登录失效」。
- 判断那次调用失败分三种建，报错归成哪一类（`CallClasses`）都穷举，现有代码不看它：登录失效、网络或模型服务一时不可用（`Break`、`Transient`），探针照样失败，整轮按那一类停下；跟着内容走的，就是毒条目的 `callFails`，探针成功；环境故障（`fault`），探针也失败，记别的类。一批的调用和紧跟着的探针合成一步：两次相隔几秒，故障在这两次之间开始或结束不建模。
- 前面的调用占了时间、后面那批没给满时间就超时（`Judge` 里 `bi > 1` 那一支）：留给判断的时间正好用完，探针调不了，这一批不记，到送出。第一批总给得满，因为准备最多用 limit/4。

没覆盖的：

- `screen_short` 的挡下与落地、前文存放、每周复核、运行回执的内容。
- 送出那次模型没调工具、world 返回 422 和 `IDEMPOTENCY_CONFLICT` 以外的错：代码里这一轮不算失败，条目留着，下一轮原样重送，没有次数上限（读代码得出，没进模型）。`IDEMPOTENCY_CONFLICT` 的读回也不建模。
- `run()` 开头的检查失败（配置变了、找不到程序、没装 world 插件），这时连 `settle` 都不做。
- 环境时好时坏，恰好让这一批的调用失败、紧跟着的探针成功：这一批照样记 `call_failed`。好的条目要这样撞上 3 到 5 次（单独成批的 3 次，和别的候选同批的 5 次）才会按 `judge_failed` 落盘（读代码推断，没进模型）。限流、过载、额度、5xx（`model_unavailable`）现在也走这条路：一次判断撞上限流、几秒后的探针恰好成功，这一批也记一笔。CLI 报出限流、过载之前多半自己先重试过几次，报出来的多半持续得比这几秒长（推断，没在本机核过 CLI 的重试次数）。
- 环境让回复读不出、调用本身却成功（例如 CLI 换了输出格式，最终答复取不到）：照旧按 `answer_unreadable` 记到这一批头上，不发探针。
- 两种格式共用一把锁；每批 60000 字、5 批、30 条的限制（两条候选碰不到）；`TwoHookRace` 里两轮的 `started_at` 落在同一秒时 `gate` 按 `round_id` 随机排先后，模型按结束先后记。
- 同一条目被重新读到（会话文件被改写）：钩子先列队列、后台轮先记 `delivered/` 再删队列文件，所以两边总有一边有它，什么都不写；只有 `delivered/` 里那一行读不出时才会重新入队，这不建模。

## 已知缺口（不是代码的承诺）

`gaps/TwoHookRace.cfg` 期望失败：`decide` 判间隔和 `enterLock` 建锁不是一步。两个钩子同时判了 `run`，前一个的整轮在后一个 `mkdir` 之前跑完、放了锁，后一个照样起一轮，不看刚写下的那份 `rounds/` 记录。窗口只有几微秒，前一轮要么一次调用都没有（开头的检查就失败），要么后一个进程恰好在这几微秒里被挂起；多起的那一轮多半没事可做，只花一次回执调用。不影响上面四条规则。

## 覆盖清单与同步提交

同步提交：`630e1d49c9f37c79fb958477d690cba40fd5547f`。这是 #508 合并出的提交（判断调用失败不论报成哪一类都先发探针，`classify` 的限流、额度、`/login` 几个字样加词边界；模型里是 `ProbeAnyClass`、`CallClasses`），2026-11-23 模型与步骤表的行号按它对过。2026-11 去掉旧前缀的改名只在这几个文件里做了同行替换（名字、路径、环境变量）和删掉认老技能名的分支，步骤表引用的行没动。

| 文件 | 函数 |
| --- | --- |
| `plugins/world-capture/launcher/round.go` | `decide`、`round`、`enterLock`、`releaseLock`、`run`、`makePlan`、`applyEffects`、`settle`、`judgeBudget`、`prepare`、`judgeBatch`、`judgeInput`、`probe`、`sendBatch`、`reportRun`（只看它不改 `failure`） |
| `plugins/world-capture/launcher/rules.go` | 常量 `limitBatches`、`limitBatch`、`limitJudgeAlone`；`judgeAlone`、`planRound`（候选、`due`、装批）、`settleEffects`、`judgeEffects`、`judgeOutcomeOf`、`sendEffects`、`prepareOutcomeOf`、`probeBatch`、`classify`（登录类与别的类：准备、送出那次的类定间隔；判断那次的类只进 `failed_batches` 的 `detail`，发不发探针不看它）、`gate` |
| `plugins/world-capture/launcher/capture.go` | `readIncrement`（入队） |
| `plugins/world-capture/launcher/main.go` | `worker`（先读增量、再 `decide`） |

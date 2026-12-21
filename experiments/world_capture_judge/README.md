# World Capture 新判断的离线验证（重构方案阶段 0）

后台轮现在把条目逐条交给模型判，看不到前后文。重构方案想改成按会话分组、带前后文、不带工具地判。这里在本机评测集上离线跑一遍新判断，量三件事：已知该记的条目抓到几条，新报出哪些条目，实际用量是多少。另外跑一遍同 Agent 小模型当粗筛的对照。线上的后台轮、world 和队列都不碰。

评测集是本人一台机器上 Claude Code 11/05–11/18 的会话，放在 `artifacts/capture-screen-eval-20261118/`，不进 git。`items.jsonl` 含会话原文，权限 600。下面几个脚本读写的都是这个目录，所以这里只放脚本和提示词。

```bash
node experiments/world_capture_judge/rejudge.mjs --dry-run                  # 只分批，打印批数和提示词字数
node experiments/world_capture_judge/rejudge.mjs                            # 判断，默认 sonnet，4 路并发
node experiments/world_capture_judge/rejudge.mjs --mode screen              # 粗筛对照，默认 haiku
node experiments/world_capture_judge/rejudge.mjs --tag r2                   # 同一判断再跑一轮，另存一份，量两轮的波动
node experiments/world_capture_judge/rejudge.mjs --batch '<batch_id>' --tag diag1   # 只重跑一批，诊断某几条为什么判 null
node experiments/world_capture_judge/report.mjs                             # 对照与用量；--judge sonnet-r2 看第二轮
node experiments/world_capture_judge/rejudge.mjs --tag v1 --with-items '<id 前缀,…>'   # 只跑含这些候选的批，多跑几轮
node experiments/world_capture_judge/recall.mjs                             # 每轮召回和逐条命中率
uv run --frozen python experiments/world_capture_judge/duplicates.py        # 重复写入的两道办法量一遍；从工作树跑加 --data <主检出的评测集目录>
```

- `rejudge.mjs` 每批调用一次 `claude -p`，带 `--tools ""`、`--setting-sources ""`，在临时目录里跑。每批结果追加一行到 `rejudge-<mode>-<model>.jsonl`。重跑时跳过已经成功的批，中断了接着跑同一条命令就行。
- 分批规则：一个会话按顺序切段，每批最多 30 条候选、6 万字，前后各多带 3 条前后文。候选是 300 字及以上的答复。用户消息和短答复只当前后文。续接摘要（`This session is being continued…`）不进任何一批。
- `judge-prompt.md` 的判断规则抄自 world 插件 `world-source-extract` 技能的两节，版本是 b1d9996。按方案改了三处：按会话读；时刻可以取前后三条里写明的钟点；不读工具。每批单独调用一次，所以「本轮前几批已交的不再交」和「被拒后重交」两条也去掉了。`recorded` 一律给 null，因为现在读到的已记事实里，已经有这批条目后来写进去的内容。
- `report.mjs` 在终端只打数字。逐条明细写到评测集目录的 `rejudge-report-<轮>.json`（权限 600），给本人逐条判断。
- `recall.mjs` 只算覆盖了全部相关批的轮。一条已知该记的算抓到，要么它自己交了非 null，要么评测集目录 `equivalents.json` 里人工认定说同一件事的条目交了。本人判定不算该记的条目列在同一目录的 `excluded.json`，读的时候从对照答案里剔掉。对照答案的读法在 `expected.mjs`，两个脚本共用。
- `duplicates.py` 量服务端对重复写入的两道办法（#63），认法直接用 `governed/world_app_source_duplicates.py`。它读两轮全量判断的结果，按 `fresh-labels.json` 的 `same_as` 和 `excluded.json` 还原哪几条说的是同一件事，条数和 ADR-0025 对不上就报错退出。然后按交出的先后回放照抄拒收，打印拒了几条、按条精度前后、误拒几条该记的事实；再在三档阈值下数疑似标注标出几对同一件事的、几对不同的事。不调用模型，只打印数字，不写文件。

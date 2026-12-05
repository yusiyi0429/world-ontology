# 公司取材的规模基准（#21）

量 `POST /v1/world/company-context` 在 100、1,000、1 万个对象的 scope 上的延迟，以及相关对象有几个不在第一页。数据全是合成的，播种经治理路径（prepare + commit），不裸写 `gov_*` 表。脚本说明见 `bench.py` 文件头。

## 跑法

在隔离验收库里另建专用库（见 `acceptance/isolated_db/README.md`），播种用迁移所有者，测量用应用角色。同目录的 `ondb.py <env.json> app|owner <工作树> <命令>` 是换库启动脚本：读专用库的私有 env，把连接串换进环境变量（owner 时 `DATABASE_URL` 换成迁移所有者的），`PYTHONPATH` 指向工作树后 exec，不打印连接串。

```sh
python3 ondb.py <专用库 env.json> owner <工作树> .venv/bin/python -m experiments.company_context_scale.bench \
  seed --sizes 100 1000 10000 --manifest <私有目录>/bench-manifest.json
python3 ondb.py <专用库 env.json> app <工作树> .venv/bin/python -m experiments.company_context_scale.bench \
  measure --manifest <私有目录>/bench-manifest.json --runs 15 --label <标签> --out <结果.json>
```

manifest 里有凭证（一天有效），放在 `.runtime-acceptance/` 这类仅本人可读的目录，不要提交、不要打印。量基线时让 `PYTHONPATH` 指向基线提交的 `src`（`git archive <提交> src` 解到别处）。

## 怎么读结果

- `latency_ms`：进程内 TestClient 的端到端延迟，含 HTTP 层与事务，不含网络。
- `not_in_page`：相关对象（每个话题 3 个目标 + 3 个关系邻居）不在第一页读到的对象里的个数。
- `not_in_pack`：相关对象没进上下文包的个数（第一页读到了，但被 `max_chars` 挤掉的也算）。
- 每档 scope 另有读隔离夹具自带的约 17 个对象（公司、Strategy、单元、目标、Mission 等），规模数不含它们。

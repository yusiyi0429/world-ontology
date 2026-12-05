"""公司取材（POST /v1/world/company-context）在几档规模上的延迟与漏排（#21 第 ②、③ 步）。数据全是合成的。

两个子命令，都在隔离验收库的专用库上跑（建库、换库见 README）：

- ``seed``：用迁移所有者身份。每档规模新建一个随机 tenant 的 scope（tests/read_isolation_fixture.py 的世界：两个
  责任单元加公司域），再经 HTTP 治理路径（prepare + commit）往两个单元的 Mission 下建 N 个 Task。其中两个话题各有
  3 个「目标」（标题与定义块带话题词）和 3 个「邻居」（文字不带话题词，``depends_on`` 指向一个目标），按建立顺序
  随机插在 N 个对象里。scope、凭证与目标写进 --manifest（0600，含凭证，不要提交、不要打印）。
- ``measure``：用应用角色。对每档、每个话题问题，按默认参数（object_limit 50、max_chars 60000）连发 --runs 次，
  记端到端延迟（进程内 TestClient，含 HTTP 层），以及相关对象（目标 + 邻居）有几个不在第一页读到的对象里
  （``not_in_page``）、几个没进上下文包（``not_in_pack``）。结果写 --out。

被测的是 PYTHONPATH 上的那份代码：量基线时指向基线提交的 src。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import statistics
import sys
import tempfile
import time
from typing import Any

WORDS = ("预算 排期 评审 文档 接口 发布 测试 迁移 权限 培训 招聘 报销 库存 质量 投诉 续约 价格 法务 安全 审计 运维 "
         "监控 告警 性能 容量 客户 交付 合同 周报 复盘 指标 看板 风险 延期 验收 灰度 回滚 配置 账号 流程").split()
# 两个话题的词不出现在 WORDS 里；问题里带一部分话题词和一些泛词。
TOPICS = {
    "customs": {"words": ("海关清关", "报关单据", "保税仓"), "en": "customs clearance",
                "question": "海关清关和报关单据最近卡在哪里，保税仓那边谁能帮忙？"},
    "payroll": {"words": ("薪资核算", "个税申报", "社保基数"), "en": "payroll",
                "question": "这个月薪资核算和个税申报有什么风险，社保基数调整谁在跟？"},
}
TARGETS_PER_TOPIC = 3


def _text(rng: random.Random, low: int, high: int) -> str:
    return "".join(rng.choice(WORDS) for _ in range(rng.randint(low, high)))


def _plan(size: int, rng: random.Random) -> list[dict[str, Any]]:
    """要建的对象，按建立顺序。普通对象只用泛词；目标带话题词；邻居紧跟在它的目标之后的任意位置。"""
    special = []
    for topic, spec in TOPICS.items():
        for index in range(TARGETS_PER_TOPIC):
            special.append({"role": "target", "topic": topic, "key": f"{topic}.target.{index}",
                            "title": f"{spec['words'][index]}{_text(rng, 1, 2)}",
                            "definition": f"{_text(rng, 4, 10)}{spec['words'][index]}{_text(rng, 4, 10)} {spec['en']}"})
            special.append({"role": "neighbor", "topic": topic, "key": f"{topic}.neighbor.{index}",
                            "depends_on": f"{topic}.target.{index}", "title": _text(rng, 2, 4),
                            "definition": _text(rng, 8, 20)})
    assert size >= len(special)
    plain = [{"role": "plain", "key": f"plain.{index}", "title": _text(rng, 2, 4), "definition": _text(rng, 8, 30)}
             for index in range(size - len(special))]
    order = plain[:]
    for item in special:
        if item["role"] == "target":
            order.insert(rng.randint(0, len(order)), item)
    for item in special:
        if item["role"] == "neighbor":
            after = next(i for i, other in enumerate(order) if other["key"] == item["depends_on"])
            order.insert(rng.randint(after + 1, len(order)), item)
    return order


def seed(sizes: list[int], manifest: Path, seed_value: int) -> None:
    import pytest  # noqa: F401  read_isolation_fixture 用 pytest.MonkeyPatch
    from memory_service_runtime.governed import db
    from tests.read_isolation_fixture import provision, seed as seed_world
    from tests.world_v03_fixture import DOCS

    os.environ["MIGRATION_DATABASE_URL"] = os.environ["DATABASE_URL"]
    provision.DOCS = DOCS
    rng = random.Random(seed_value)
    result = json.loads(manifest.read_text()) if manifest.exists() else {"scales": {}}
    for size in sizes:
        db._close_pool()
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            world = seed_world(Path(tmp))
        w, made = world.w, {}
        units = [("ua", "a_ic"), ("ub", "b_ic")]
        for index, item in enumerate(_plan(size, rng)):
            unit, who = units[index % 2]
            created = w.act(who, "world_create_object", params={
                "domain_id": world.domain[unit], "object_type": "Task", "payload": {
                    "title": item["title"], "parent_ref": w.ref(world.made[f"{unit}.mission"]),
                    "blocks": {"definition": {"text": item["definition"]}}}})
            made[item["key"]] = created["object_id"]
            if "depends_on" in item:
                w.act(who, "world_relate",
                      created["object_id"], {"field": "depends_on", "refs": [w.ref(made[item["depends_on"]])]})
            if index and index % 1000 == 0:
                print(f"size {size}: {index} objects, {time.monotonic() - started:.0f}s", flush=True)
        relevant = {topic: {"targets": [made[f"{topic}.target.{i}"] for i in range(TARGETS_PER_TOPIC)],
                            "neighbors": [made[f"{topic}.neighbor.{i}"] for i in range(TARGETS_PER_TOPIC)]}
                    for topic in TOPICS}
        result["scales"][str(size)] = {"scope_id": world.scope, "token": world.tokens["ceo"], "relevant": relevant,
                                       "fixture_objects": len(world.made), "seconds": round(time.monotonic() - started)}
        manifest.write_text(json.dumps(result, ensure_ascii=False))
        manifest.chmod(0o600)
        print(f"size {size}: seeded in {time.monotonic() - started:.0f}s", flush=True)
    db._close_pool()


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def measure(manifest: Path, runs: int, out: Path, label: str) -> None:
    from fastapi.testclient import TestClient
    from memory_service_app.main import app
    from memory_service_runtime.governed import db, world_company_context

    print("measuring", world_company_context.__file__, flush=True)
    data = json.loads(manifest.read_text())
    client = TestClient(app)
    report = {"label": label, "code": world_company_context.__file__, "runs": runs, "scales": {}}
    for size, scale in sorted(data["scales"].items(), key=lambda item: int(item[0])):
        headers = {"Authorization": f"Bearer {scale['token']}"}
        rows = {}
        for topic, spec in TOPICS.items():
            relevant = scale["relevant"][topic]
            wanted = set(relevant["targets"]) | set(relevant["neighbors"])
            latencies, last = [], None
            client.post("/v1/world/company-context", headers=headers, json={"question": spec["question"]})  # 预热
            for _ in range(runs):
                started = time.perf_counter()
                response = client.post("/v1/world/company-context", headers=headers, json={"question": spec["question"]})
                latencies.append((time.perf_counter() - started) * 1000)
                assert response.status_code == 200, response.text
                last = response.json()
            page = {item["object_id"] for item in last["context_pack"]["materials"]}
            page |= {gap["ref"].split("@")[0] for gap in last["gaps"] if "ref" in gap}
            page |= {ref.split("@")[0] for gap in last["gaps"] for ref in gap.get("omitted_refs", [])}
            packed = {ref.split("@")[0] for ref in last["retrieval"]["included_refs"]}
            rows[topic] = {
                "latency_ms": {"p50": round(statistics.median(latencies), 1), "p90": round(_percentile(latencies, 0.9), 1),
                               "max": round(max(latencies), 1), "min": round(min(latencies), 1)},
                "relevant": len(wanted),
                "not_in_page": {"targets": len(set(relevant["targets"]) - page),
                                "neighbors": len(set(relevant["neighbors"]) - page)},
                "not_in_pack": {"targets": len(set(relevant["targets"]) - packed),
                                "neighbors": len(set(relevant["neighbors"]) - packed)},
                "read_objects": last["retrieval"]["read_objects"], "scanned_headers": last["retrieval"]["scanned_headers"],
                "chars": last["context_pack"]["chars"], "inventory_complete": last["retrieval"]["inventory_complete"],
            }
            print(size, topic, json.dumps(rows[topic], ensure_ascii=False), flush=True)
        report["scales"][size] = rows
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1))
    db._close_pool()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 10000])
    s.add_argument("--manifest", type=Path, required=True)
    s.add_argument("--seed", type=int, default=21)
    m = sub.add_parser("measure")
    m.add_argument("--manifest", type=Path, required=True)
    m.add_argument("--runs", type=int, default=15)
    m.add_argument("--out", type=Path, required=True)
    m.add_argument("--label", required=True)
    args = parser.parse_args()
    if args.command == "seed":
        seed(args.sizes, args.manifest, args.seed)
    else:
        measure(args.manifest, args.runs, args.out, args.label)


if __name__ == "__main__":
    sys.exit(main())

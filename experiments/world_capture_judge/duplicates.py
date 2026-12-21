"""重复写入的两道办法（#63）在阶段 0 评测集上量一遍：照抄拒收（B）能去掉几条，疑似标注（C）标得出几对。

不调用模型，读两轮已有的判断结果和本人的标注；认法直接用服务端的 world_app_source_duplicates。评测集含会话原文，这里只打印数字。

    uv run --frozen python experiments/world_capture_judge/duplicates.py [--data <评测集目录>]
"""
import argparse
from itertools import combinations
import json
from pathlib import Path
import sys

from memory_service_runtime.governed import world_app_source_duplicates as duplicates


DATA = Path(__file__).resolve().parents[2] / "artifacts/capture-screen-eval-20261118"
THRESHOLDS = (0.30, 0.35, 0.40)
# ADR-0025「阶段 0 的证据」：每轮交出的条数、多交的条数、不该记的条数。对不上说明分组还原错了，后面的数字不能用。
ROUNDS = {"sonnet": (26, 6, 0), "sonnet-r2": (27, 3, 2)}


def load(data: Path, name: str):
    return json.loads((data / name).read_text())


def submitted(data: Path, judge: str) -> list[tuple[str, str, dict]]:
    """这一轮交出的非 null：批、条目、结果。同一批跑过几次时取最后一次成功的；先后照批完成的先后。"""
    rows = [json.loads(line) for line in (data / f"rejudge-judge-{judge}.jsonl").read_text().splitlines() if line]
    latest = {row["batch_id"]: row for row in rows if not row.get("error")}
    return [(batch, entry["item"], entry["result"]) for batch, row in latest.items()
            for entry in row["results"] if entry["result"]]


def percent(part: int, whole: int) -> str:
    return f"{part}/{whole}={part / whole:.0%}"


def measure(judge: str, rows: list[tuple[str, str, dict]], same_as: dict[str, str], unfit: set[str]) -> bool:
    def thing(item: str) -> str:
        while item in same_as:
            item = same_as[item]
        return item

    things = [thing(item) for _, item, _ in rows]
    unfit_things = {thing(item) for item in unfit}
    fit = sorted(set(things) - unfit_things)
    refused = sum(one in unfit_things for one in things)
    extra = len(rows) - refused - len(fit)
    print(f"{judge}：交出 {len(rows)} 条，多交 {extra}，不该记 {refused}；"
          f"按条 {percent(len(fit), len(rows))}，按事实 {percent(len(fit), len(set(things)))}")
    if (len(rows), extra, refused) != ROUNDS[judge]:
        print(f"  与 ADR-0025 的 {ROUNDS[judge]} 对不上，先查分组")
        return False

    facts = [duplicates.fact(item.split("@")[0], item, result["target_ref"].split("@")[0], result.get("value"))
             for _, item, result in rows]
    pairs = list(combinations(range(len(rows)), 2))
    same = [pair for pair in pairs if things[pair[0]] == things[pair[1]]]
    placed = {(a, b) for a, b in pairs
              if (facts[a].object_id, facts[a].criterion_id) == (facts[b].object_id, facts[b].criterion_id)}
    within = sum(rows[a][0] == rows[b][0] for a, b in same)
    print(f"  同一件事的对子 {len(same)}：同一批 {within}，跨批 {len(same) - within}；同目标同条目 {len(placed & set(same))}")

    kept: list[int] = []
    for at, fact in enumerate(facts):
        if not any(duplicates.copied(fact, facts[earlier]) for earlier in kept):
            kept.append(at)
    left = {things[at] for at in kept} - unfit_things
    print(f"  照抄拒收：拒 {len(rows) - len(kept)} 条，按条 {percent(len(fit), len(rows))} → {percent(len(left), len(kept))}，"
          f"该记的事实误拒 {len(fit) - len(left)}")

    likeness = {pair: duplicates.resemblance(facts[pair[0]], facts[pair[1]]) for pair in pairs}
    others = placed - set(same)
    for threshold in THRESHOLDS:
        flagged = {pair for pair, value in likeness.items() if value >= threshold}
        print(f"  疑似标注，阈值 {threshold:.2f}：同一件事 {len(flagged & set(same))}/{len(same)} 对，"
              f"不同的事 {len(flagged & others)}/{len(others)} 对（同目标同条目的）")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=DATA)
    data = parser.parse_args().data
    labels = load(data, "fresh-labels.json")
    same_as = {row["item"]: row["same_as"] for row in labels if row["same_as"]}
    unfit = {row["item"] for row in labels if row["label"] == "不算"} | {row["item"] for row in load(data, "excluded.json")}
    return 0 if all([measure(judge, submitted(data, judge), same_as, unfit) for judge in ROUNDS]) else 1


if __name__ == "__main__":
    sys.exit(main())

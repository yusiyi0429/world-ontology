"""本机采集选择（source_id 以 local-capture- 开头）的接收关与读目标（ADR-0024 决定四）。

这些关原先由 World Capture 组件在送出前把（packages/world-capture-host/extraction.mjs 的 inspect），拒绝原因的 code
照搬；读目标照 targets.mjs 的取法与上限。组件还比对原文、拒掉照抄 500 字以上原文的结果，服务端拿不到原文，这一条不在这里。
与组件不同的两处：「现在」是服务端时钟；所选目标读不到时不拒，照旧由处理生成 target_unknown 待办。组件没有的一条是重复写入
（#63，认法在 world_app_source_duplicates）：照抄已记事实的拒收，疑似的收下并记在导入上。
"""
from datetime import datetime, timedelta, timezone
import json
import re

from .errors import GovernedError
from .world_app_sources_guards import credential_like
from .world_app_sources_models import SourceChoice, SourceItem
from .world_v03_models import parse_ref
from . import world_app_source_duplicates as duplicates
from . import world_app_sources_store as sources
from . import world_v03_readers


PREFIX = "local-capture-"
FIELD_KEYS = {"Mission": "record/progress", "Task": "state/current_state"}
CRITERION_KINDS = {"outcome", "acceptance_criterion", "milestone", "plan_item"}
EVIDENCE = "world-source-evidence/0.1"
REPORT_LAG = timedelta(hours=24)
KEPT = 40
RECORDED_CHARS = 20000
LIMITS = {"criterion": 600, "capture": 1500, "daily": 4000, "other": 1500, "snapshot": 1500}

_TRANSCRIPT = re.compile(r"^\s*(?:user|assistant|human|system|ai|用户|助手)\s*[:：]", re.IGNORECASE | re.MULTILINE)
_LOCAL_PATH = re.compile(r"""(?:^|[\s"'`(=:：])(?:/Users/|/home/|/private/|/var/folders/|~/|[A-Za-z]:\\)""")


def is_local_capture(source_id: str) -> bool:
    return source_id.startswith(PREFIX)


def rejection(item: SourceItem, criteria: dict[str, list[str]], now: datetime) -> str | None:
    """criteria: 每个所选目标的 object_id -> 验收条目 id（没有条目是空表）。"""
    if item.occurred_at is None:
        return "occurred_at_missing"
    if item.occurred_at > now:
        return "invalid_increment"
    ids = criteria.get(parse_ref(item.target_ref)["object_id"]) if item.target_ref else None
    if ids is None:
        return "target_not_selected"
    # 内容类的关里凭据排第一：一条同时有几样毛病时，重判先知道要去掉凭据（不交 null），再按判断规则改别的。
    if credential_like(item):
        return "credential_like"
    values = item.value if isinstance(item.value, list) else [item.value]
    lead = duplicates.CRITERION_LEAD.match((values[0] if values else None) or "")
    if ids and (lead is None or lead.group(1) not in ids):
        return "criterion_unlinked"
    texts = [text for text in (item.quote, item.field_key, *values) if isinstance(text, str)]
    if any(len(_TRANSCRIPT.findall(text)) >= 2 for text in texts):
        return "conversation_copy"
    if any(_LOCAL_PATH.search(text) for text in texts):
        return "local_path"
    return None


def selected_ids(choice: SourceChoice) -> list[str]:
    return [str(value) for value in [*choice.target_task_ids, *choice.target_mission_ids]]


def _readable(conn, ctx, object_id):
    try:
        return world_v03_readers.read_object(conn, ctx, object_id)
    except GovernedError as exc:
        if exc.code != "NOT_FOUND":
            raise
        return None


def _target_id(item: SourceItem) -> str:
    return parse_ref(item.target_ref)["object_id"]


def fact_of(item: SourceItem, import_id: str | None = None) -> duplicates.Fact:
    return duplicates.fact(item.item_id, item.item_version, _target_id(item), item.value, import_id)


def recorded_facts(conn, ctx, items: list[SourceItem]) -> list[duplicates.Fact]:
    """本人已由本机采集记进这些条目所指目标、至今有效的事实；不分选择，Claude Code 与 Codex 记的互相看得到。"""
    targets = sorted({_target_id(item) for item in items if item.target_ref})
    if not targets:
        return []
    return [duplicates.fact(row["source_item_id"], row["source_version"], row["object_id"], row["value"], str(row["import_id"]))
            for row in sources.recorded_values(conn, ctx, PREFIX, targets)]


def refuse_unfit(conn, ctx, choice: SourceChoice, items: list[SourceItem], now: datetime,
                 recorded: list[duplicates.Fact]) -> None:
    """一批在一个事务里，有一条不合格就整批不进；错误里列出是哪几条，后台轮把它们从这一批去掉或改好后重送。
    只读条目指到的所选目标。别的关都过了的再查照抄：对着已记的，和同一批里排在前面、自己合格又会记成事实的。"""
    if not items:
        return
    mentioned = {_target_id(item) for item in items if item.target_ref}
    criteria = {}
    for object_id in selected_ids(choice):
        view = _readable(conn, ctx, object_id) if object_id in mentioned else None
        criteria[object_id] = [entry["id"] for entry in criteria_of(view)] if view else []
    known, rejected = list(recorded), []
    for item in items:
        code = rejection(item, criteria, now)
        if code is None:
            fact = fact_of(item)
            if any(duplicates.copied(fact, earlier) for earlier in known):
                code = "duplicate_fact"
            elif item.classification == "fact" and item.constraint == "none" and item.quote is not None:
                known.append(fact)  # 只会进待办的不算在前面，免得它挡掉后面真要记的那条
        if code:
            rejected.append({"item_id": item.item_id, "item_version": item.item_version, "code": code})
    if rejected:
        raise GovernedError("SOURCE_ITEMS_REJECTED", "Some local capture items do not fit the selected targets; "
                            "drop them from the batch or correct them, then resend it.", status=422,
                            details={"rejected": rejected})


def _clip(text, limit):
    return text[:limit]


def _instant(value):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _iso(moment):
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def criteria_of(view: dict) -> list[dict]:
    return [{"id": item["id"], "kind": item["type"], "text": _clip(item["text"], LIMITS["criterion"])}
            for block in (view.get("business") or {}).get("blocks") or []
            for item in block.get("components") or []
            if item.get("type") in CRITERION_KINDS and isinstance(item.get("id"), str) and item["id"]
            and isinstance(item.get("text"), str) and item["text"].strip()]


def _worded(text):
    if text.startswith("【日进展"):
        return "daily", _clip(text, LIMITS["daily"])
    content = None
    if text.startswith("{"):
        try:
            content = json.loads(text)
        except ValueError:
            content = None
    if not isinstance(content, dict) or content.get("format") != EVIDENCE:
        return "other", _clip(text, LIMITS["other"])
    value = content.get("value")
    if isinstance(value, list):
        value = "；".join(part for part in value if isinstance(part, str))
    return ("capture", _clip(value, LIMITS["capture"])) if isinstance(value, str) and value.strip() else None


def recorded_of(view: dict, events: list[dict], since: datetime) -> list[dict]:
    found = []
    for event in events:
        text = (event.get("content") or {}).get("text")
        moment = _instant(event.get("occurred_at"))
        if event.get("withdrawn_by") or not isinstance(text, str) or not text.strip() or moment is None or moment < since:
            continue
        fact = _worded(text)
        if fact:
            found.append((moment, *fact))
    latest = (view.get("records") or {}).get("latest_state") or {}
    progress = next((block for block in latest.get("blocks") or [] if block.get("id") == "progress"), None)
    for component in (progress or {}).get("components") or []:
        for entry in (component.get("attributes") or {}).get("entries") or []:
            moment = _instant(entry.get("at")) if isinstance(entry, dict) else None
            if moment is None or moment < since or not isinstance(entry.get("text"), str) or not entry["text"].strip():
                continue
            found.append((moment, "snapshot", _clip(entry["text"], LIMITS["snapshot"])))
    found.sort(key=lambda fact: fact[0])
    return [{"occurred_at": _iso(moment), "source": source, "text": text} for moment, source, text in found[-KEPT:]]


def within_budget(targets: list[dict]) -> list[dict]:
    """每批的所有目标共用一份字数预算，超了从最早的事实起丢。"""
    facts = sorted((fact for target in targets for fact in target.get("recorded") or []),
                   key=lambda fact: fact["occurred_at"])
    total = sum(len(fact["text"]) for fact in facts)
    dropped = set()
    for fact in facts:
        if total <= RECORDED_CHARS:
            break
        dropped.add(id(fact))
        total -= len(fact["text"])
    return [{**target, "recorded": [fact for fact in target["recorded"] if id(fact) not in dropped]}
            if target.get("recorded") is not None else target for target in targets]


def targets_view(conn, ctx, choice: SourceChoice, since: datetime) -> list[dict]:
    """每个所选目标的 ref、类型、标题、该写的 field_key、验收条目和 since 以来已记的事实。"""
    views = []
    for object_id in selected_ids(choice):
        view = world_v03_readers.read_object(conn, ctx, object_id)
        business = view["business"]
        events = world_v03_readers.events(conn, ctx, object_id, since)["events"]
        views.append({"ref": f"{business['object_id']}@{business['version']}", "type": business["object_type"],
                      "title": business.get("title") or "", "field_key": FIELD_KEYS.get(business["object_type"]),
                      "criteria": criteria_of(view), "recorded": recorded_of(view, events, since)})
    return within_budget(views)

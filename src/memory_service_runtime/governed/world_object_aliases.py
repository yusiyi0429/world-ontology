"""对象别名（#23，ADR-0034）：对象之外的一份单独记录（迁移 0075），不进 world 0.3 契约、不进对象修订，不是正式内容。

- ``normalize``、``match_key``：唯一的规范化。写进来的别名与查找的名字都过它；比较用 match_key（规范化后 casefold）。
- ``read``、``write``：一个绑在 0.3 的对象的当前别名（版本最大的一行；没有时版本 0、空清单）。只有能 full 读这个对象的人
  看得到、改得了，否则 404。谁能改借 world_revise_object 的判权（world_v03.check_activity_reviser），另加两条：只认人，
  有生命周期的对象到了终态不改。
- ``candidates``：一份来源选择授权的 Task、Mission 里，按标题与别名找候选，一个对象一条、带它最好的匹配依据，全部
  返回、不替调用者挑。能 full 读的对象才按别名匹配，只到 formal 的只按它能读的那一修订的标题。

import 层：服务层；引 world_v03（判权）、0.3 的读取与登记、world_read_policy（读隔离）与库、错误、模型基类。
"""
from __future__ import annotations

import unicodedata
from typing import Any, Literal

from pydantic import Field, StrictInt, StrictStr, field_validator

from . import db, world_read_policy, world_v03
from . import world_v03_readers as readers
from . import world_v03_registry as world_registry
from .errors import GovernedError
from .strict_types import ResponseModel, StrictModel
from .world_v03_models import CONTRACT_VERSION

MAX_ALIASES = 20
MAX_ALIAS_LENGTH = 60
# 相近匹配的下限，比的是 word_similarity(名字, 标题或别名)。起点 0.6 漏掉中文简称：标题「支付系统重构」，问「支付重构」
# 实测 0.4（连写的汉字在 pg_trgm 里是一个词，简称缺了中间的字，三元组就少一截）。取 0.4；同前缀的兄弟（「支付对账」
# 也是 0.4）因此成为候选，由调用者挑。实测见 ADR-0034。
SIMILAR_THRESHOLD = 0.4
_SURFACE = "world_object_aliases"


def normalize(text: str) -> str:
    """NFKC，去首尾空白，中间的连续空白并成一个空格。"""
    return " ".join(unicodedata.normalize("NFKC", text).split())


def match_key(text: str) -> str:
    return normalize(text).casefold()


def _has_control(text: str) -> bool:
    """规范化后还剩控制字符（NUL 之类，空白已经并掉）：库里的 text 存不下 NUL，一律当作不合法。"""
    return any(unicodedata.category(char) == "Cc" for char in text)


def _invalid(message: str) -> GovernedError:
    return GovernedError("INVALID_REQUEST", message, status=422)


class AliasesWrite(StrictModel):
    """一次改动给出完整的新清单（可以是空的，表示清空）；expected_version 是调用者读到的当前版本，还没有别名时是 0。"""
    aliases: list[StrictStr] = Field(max_length=MAX_ALIASES)
    expected_version: StrictInt = Field(ge=0)

    @field_validator("aliases")
    @classmethod
    def normalized(cls, values: list[str]) -> list[str]:
        cleaned = [normalize(value) for value in values]
        if any(not 1 <= len(value) <= MAX_ALIAS_LENGTH or _has_control(value) for value in cleaned):
            raise ValueError(f"each alias is 1 to {MAX_ALIAS_LENGTH} characters after normalization, "
                             "without control characters")
        if len({match_key(value) for value in cleaned}) != len(cleaned):
            raise ValueError("aliases repeat one another (compared case-insensitively after normalization)")
        return cleaned


class ObjectAliases(ResponseModel):
    object_id: str
    version: int
    aliases: list[str]
    recorded_by: str | None
    recorded_at: str | None


class Candidate(ResponseModel):
    ref: str  # <object_id>@<调用者能读的那一修订的版本>
    type: Literal["Task", "Mission"]
    title: str
    match: Literal["exact", "similar"]
    matched_on: Literal["title", "alias"]
    matched_text: str
    score: float


class Candidates(ResponseModel):
    selection_id: str
    selection_version: int
    name: str
    candidates: list[Candidate]
    truncated: bool


def _current(conn: Any, ctx: Any, object_id: str) -> dict[str, Any]:
    row = conn.execute("""SELECT object_id, version, aliases, recorded_by, recorded_at FROM gov_world_object_aliases
                           WHERE scope_id=%s AND object_id=%s ORDER BY version DESC LIMIT 1""",
                       (ctx.scope_id, object_id)).fetchone()
    return db.jsonable(row) if row else {"object_id": object_id, "version": 0, "aliases": [], "recorded_by": None,
                                         "recorded_at": None}


def _readable(reading: world_read_policy.Reading, object_id: str) -> dict[str, Any]:
    """调用者能 full 读、绑在 0.3 的对象行；别的一律 404（看不见同不存在）。"""
    target = reading.require_full(object_id)
    if target.contract != CONTRACT_VERSION:
        raise GovernedError("NOT_FOUND")
    return target.head


def read(conn: Any, ctx: Any, object_id: str) -> dict[str, Any]:
    with world_read_policy.reading(conn, ctx, _SURFACE) as reading:
        head = _readable(reading, object_id)
    return _current(conn, ctx, head["object_id"])


def write(conn: Any, ctx: Any, object_id: str, body: AliasesWrite) -> dict[str, Any]:
    """同一份清单（规范化后逐条相同）不记新版本，回当前的，所以带旧 expected_version 重试也是幂等的。"""
    db.require_write(ctx)
    with world_read_policy.reading(conn, ctx, _SURFACE) as reading:
        head = _readable(reading, object_id)
    if ctx.principal_type != "human":
        raise GovernedError("FORBIDDEN", "Only a person changes object aliases in this version.")
    world_v03.check_activity_reviser(conn, ctx, head)
    terminal = world_registry.registry()["lifecycles"].get(head["object_type"], {}).get("terminal", [])
    if terminal and readers.lifecycle(conn, ctx, head)["status"] in terminal:
        raise GovernedError("INVALID_STATE", "A closed or cancelled object's aliases are not changed.")
    current = _current(conn, ctx, head["object_id"])
    if body.aliases == current["aliases"]:
        return current
    if body.expected_version != current["version"]:
        raise GovernedError("VERSION_CONFLICT", f"The aliases are at version {current['version']}.")
    row = conn.execute("""INSERT INTO gov_world_object_aliases (scope_id, object_id, version, aliases, recorded_by)
                          VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
                          RETURNING object_id, version, aliases, recorded_by, recorded_at""",
                       (ctx.scope_id, head["object_id"], current["version"] + 1, body.aliases,
                        ctx.principal_id)).fetchone()
    if row is None:
        raise GovernedError("VERSION_CONFLICT", "The aliases changed concurrently.")
    return db.jsonable(row)


# 候选池：选择点名的 Task、Mission，加上按域选的域里此刻的 Task、Mission；服务（agent）两种都要此刻在对象所在域有生效
# 指派，本人点名的不查（同 world_app_sources_guards.target_in_choice，#55，这里按集合查）。再与读隔离取交集。别名只给能
# full 读的行。
_POOL = """SELECT o.object_id, o.object_type, o.domain_id, r.object_version AS version, r.revision_id,
                  r.payload->>'title' AS title, r.payload->'external_refs' AS external_refs, a.aliases
             FROM gov_objects o
             JOIN gov_object_revisions r ON r.scope_id=o.scope_id AND r.revision_id=o.latest_revision_id
             JOIN LATERAL (SELECT protocol_id, contract_version FROM gov_object_protocol_bindings
                            WHERE scope_id=o.scope_id AND object_id=o.object_id
                            ORDER BY binding_version DESC, recorded_at DESC, binding_id DESC LIMIT 1) b ON true
             LEFT JOIN LATERAL (SELECT x.aliases FROM gov_world_object_aliases x
                                 WHERE x.scope_id=o.scope_id AND x.object_id=o.object_id
                                 ORDER BY x.version DESC LIMIT 1) a ON {full}
            WHERE o.scope_id=%s AND b.protocol_id='world' AND b.contract_version=%s
              AND o.object_type IN ('Task','Mission')
              AND ((%s AND o.object_id = ANY(%s::uuid[]))
                   OR ((o.object_id = ANY(%s::uuid[]) OR o.domain_id = ANY(%s::uuid[]))
                       AND EXISTS (SELECT 1 FROM gov_role_assignments g
                                    WHERE g.scope_id=o.scope_id AND g.principal_id=%s AND g.domain_id=o.domain_id
                                      AND g.active AND g.valid_from<=clock_timestamp()
                                      AND (g.valid_to IS NULL OR g.valid_to>clock_timestamp()))))
              AND {visible}"""


def candidates(conn: Any, ctx: Any, selected: dict[str, Any], name: str, limit: int) -> dict[str, Any]:
    """selected 是 world_app_sources_store.selection 给的那份选择（已核过还有效）。先精确（标题或别名，按 match_key），
    再相近（word_similarity 不低于 SIMILAR_THRESHOLD）；排序：精确在前，分数高的在前，再按对象 id。"""
    wanted = match_key(name)
    if not wanted or _has_control(wanted):
        raise _invalid("The name is empty after normalization or has control characters.")
    choice = selected["payload"]["choice"]
    named = [*choice["target_task_ids"], *choice.get("target_mission_ids", [])]
    with world_read_policy.reading(conn, ctx, _SURFACE) as reading:
        visible = reading.objects_condition("o") or ("TRUE", [])
        full = reading.objects_condition("o", full_only=True) or ("TRUE", [])  # 没有读策略与 shadow 时都是 full
        params = [*full[1], ctx.scope_id, CONTRACT_VERSION, ctx.principal_type != "agent", named, named,
                  choice.get("target_domain_ids", []), ctx.principal_id, *visible[1]]
        rows = reading.listed([db.jsonable(row) for row in conn.execute(
            _POOL.format(full=full[0], visible=visible[0]), params, prepare=False).fetchall()])
    texts = {(row["object_id"], on, text) for row in rows
             for on, text in [("title", row["title"] or ""), *(("alias", alias) for alias in row["aliases"] or [])]}
    keys = sorted({match_key(text) for _, _, text in texts} - {wanted})
    scores = {item["k"]: item["score"] for item in conn.execute(
        "SELECT k, round(word_similarity(%s, k)::numeric, 4)::float8 AS score FROM unnest(%s::text[]) AS k",
        (wanted, keys)).fetchall()} if keys else {}
    best: dict[str, tuple] = {}
    for object_id, on, text in texts:
        exact = match_key(text) == wanted
        score = 1.0 if exact else scores[match_key(text)]
        if not exact and score < SIMILAR_THRESHOLD:
            continue
        rank = (exact, score, on == "title", text)
        if object_id not in best or rank > best[object_id][0]:
            best[object_id] = (rank, on, text)
    heads = {row["object_id"]: row for row in rows}
    found = sorted(best.items(), key=lambda item: (not item[1][0][0], -item[1][0][1], item[0]))
    return {"selection_id": str(selected["selection_id"]), "selection_version": selected["version"],
            "name": normalize(name),
            "candidates": [{"ref": f"{object_id}@{heads[object_id]['version']}", "type": heads[object_id]["object_type"],
                            "title": heads[object_id]["title"], "match": "exact" if rank[0] else "similar",
                            "matched_on": on, "matched_text": text, "score": rank[1]}
                           for object_id, (rank, on, text) in found[:limit]],
            "truncated": len(found) > limit}

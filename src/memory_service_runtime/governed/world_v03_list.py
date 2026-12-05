"""world/0.3 的列对象与按外部引用查找（契约 0.3 第 15.2 节，同 0.2；ADR-0011 决定 1）。

照 0.2 的列对象（world_v02_list）复制，0.2 的模块不动。``GET /v1/world/objects`` 在有对象绑定在 0.3 的 scope 分派到
这里（``applies``）：原地升级把 scope 里每个 world 对象都追加绑定到 0.3，按 0.3 供给的 scope 只建 0.3 的对象，所以
「有 0.3 的绑定」就是「这个 scope 按 0.3」；直接看绑定，绑定在 0.3 的对象就不会落进 0.2 的列对象、被当成 0.1 推导。
还没有对象的 0.3 scope 走 0.2 的模块，结果同样是空列表。

筛选、分页、游标与对象头同 0.2；筛选参数由路由按 0.2 的白名单与 ``world_v02_list.filters`` 先校验（两版登记的对象
类型相同，测试核对）。生命周期与类型名按每个对象绑定的契约版本取：0.3 对象按跨版本的推导（world_v03_readers），
0.2、0.1 对象各按自己的版本；类别按 0.3 登记的三层。

装了读策略的 scope（ADR-0029）：调用者看得见什么由路由开的 ``Reading``（world_read_policy）判，enforce 时在 SQL 里只列
full 与 formal 的行（状态快照只列 full 的），不计条数；formal 的行表头取正式内容指针那一修订、不给活动属性
external_refs，所以按外部引用查找只找能 full 读的；按单元筛的单元要至少 formal，否则 404。没给 ``reading`` 时照旧。

公司取材（world_company_context）的一页对象由 ``ranked_objects`` 取：候选与表头同列对象，按问题先打分、再截断取页。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from . import db, list_query, world_read_policy
from . import world_v01_readers as v01
from . import world_v01_registry as v01_registry
from . import world_v02_readers as v02
from . import world_v02_registry as v02_registry
from . import world_v03_readers as v03
from . import world_v03_registry as world_registry
from .errors import GovernedError
from .world_v03_models import CONTRACT_VERSION

ENDPOINT = "world_objects"  # 同 0.2：scope 升级前签出的游标升级后照样能接着翻
_LIFECYCLE = {CONTRACT_VERSION: v03.lifecycle, v02.CONTRACT_VERSION: v02.lifecycle, "world/0.1": v01.lifecycle}
_REGISTRY = {CONTRACT_VERSION: world_registry, v02.CONTRACT_VERSION: v02_registry, "world/0.1": v01_registry}


def _invalid(message: str) -> GovernedError:
    return GovernedError("INVALID_REQUEST", message, status=422)


def applies(conn: Any, ctx: Any) -> bool:
    """这个 scope 有 world 对象绑定在 0.3。"""
    return conn.execute(
        """SELECT EXISTS (SELECT 1 FROM gov_object_protocol_bindings
                           WHERE scope_id=%s AND protocol_id='world' AND contract_version=%s) AS bound""",
        (ctx.scope_id, CONTRACT_VERSION)).fetchone()["bound"]


# 周期口径（补 42）：某对象最新修订的载荷里 field 指向的对象，它的最新修订的载荷。
_LATEST_PAYLOAD = ("(SELECT x.payload FROM gov_objects y JOIN gov_object_revisions x"
                   " ON x.scope_id=y.scope_id AND x.revision_id=y.latest_revision_id"
                   " WHERE y.scope_id=o.scope_id AND y.object_id=({payload}->'{field}'->>'object_id')::uuid)")


def _up(payload: str, field: str) -> str:
    return _LATEST_PAYLOAD.format(payload=payload, field=field)


_PERIOD = f"""CASE o.object_type
    WHEN 'PeriodGoal' THEN r.payload->>'period'
    WHEN 'StateSnapshot' THEN r.payload->>'period'
    WHEN 'Mission' THEN {_up('r.payload', 'goal_ref')}->>'period'
    WHEN 'Task' THEN {_up(_up('r.payload', 'parent_ref'), 'goal_ref')}->>'period'
    WHEN 'Activity' THEN {_up(_up(_up('r.payload', 'parent_ref'), 'parent_ref'), 'goal_ref')}->>'period' END"""


# 列对象与公司取材共用的表头：本 scope 的 world 对象、它的最新修订与当前绑定。
_HEAD = """SELECT o.object_id, o.object_type, o.domain_id, o.created_at, o.object_version,
                  r.object_version AS version, r.revision_id, r.payload->>'title' AS title,
                  r.payload->'external_refs' AS external_refs, b.contract_version
             FROM gov_objects o
             JOIN gov_object_revisions r ON r.scope_id=o.scope_id AND r.revision_id=o.latest_revision_id
             JOIN LATERAL (SELECT protocol_id, contract_version FROM gov_object_protocol_bindings
                            WHERE scope_id=o.scope_id AND object_id=o.object_id
                            ORDER BY binding_version DESC, recorded_at DESC, binding_id DESC LIMIT 1) b ON true
            WHERE o.scope_id=%s AND b.protocol_id='world'"""


def _cursor_key(ctx: Any, given: dict[str, Any], cursor: str | None) -> list[str] | None:
    """游标里是上一页最后一项的（建立时刻, 对象 id）；游标须是本端点、本 scope、本调用者、同一组筛选签出的。"""
    raw = list_query.decode_cursor(cursor, ENDPOINT, ctx, given)
    if raw is None:
        return None
    try:
        if len(raw) != 2 or not all(isinstance(item, str) for item in raw):
            raise ValueError
        datetime.fromisoformat(raw[0].replace("Z", "+00:00"))
        return [raw[0], db._uuid(raw[1])]
    except (ValueError, GovernedError):
        raise _invalid("The supplied cursor is not valid for this read.") from None


def _domain(conn: Any, ctx: Any, given: dict[str, Any], reading: world_read_policy.Reading) -> str | None:
    """按单元筛即按它所在的域：单元须是本 scope 的 world 对象（否则 404，看不见的同样），且是责任单元；域须是本 scope 的域。"""
    if given["unit_id"] is not None:
        target = reading.target(given["unit_id"])
        reading.require(target, world_read_policy.Access.FORMAL)
        unit = target.head
        if unit["object_type"] != "ResponsibilityUnit":
            raise _invalid("unit_id names a responsibility unit.")
        return unit["domain_id"]
    if given["domain_id"] is not None and conn.execute(
            "SELECT 1 FROM gov_domains WHERE scope_id=%s AND domain_id=%s",
            (ctx.scope_id, given["domain_id"])).fetchone() is None:
        raise GovernedError("NOT_FOUND")
    return given["domain_id"]


def list_objects(conn: Any, ctx: Any, given: dict[str, Any], limit: int, cursor: str | None, *,
                 reading: world_read_policy.Reading | None = None) -> dict[str, Any]:
    db._assignments(conn, ctx)  # scope 内没有任何生效指派的调用者是 403（同取对象）
    reading = reading or world_read_policy.Reading(conn, ctx, None, ENDPOINT)
    domain = _domain(conn, ctx, given, reading)
    key = _cursor_key(ctx, given, cursor)
    sql = _HEAD
    params: list[Any] = [ctx.scope_id]
    if domain is not None:
        sql += " AND o.domain_id=%s"
        params.append(domain)
    if given["type"] is not None:
        sql += " AND o.object_type=%s"
        params.append(given["type"])
    if given["external_system"] is not None:
        probe = {"system": given["external_system"]}
        if given["external_id"] is not None:
            probe["id"] = given["external_id"]
        sql += " AND r.payload ? 'external_refs' AND r.payload->'external_refs' @> %s"
        params.append(Jsonb([probe]))
    if given["period"] is not None:
        sql += f" AND {_PERIOD} = %s"
        params.append(given["period"])
    if key is not None:
        sql += " AND (o.created_at, o.object_id) > (%s::timestamptz, %s::uuid)"
        params.extend(key)
    by_external = given["external_system"] is not None  # 外部引用是活动属性：formal 级看不到，也不能拿来筛
    visible = reading.objects_condition("o", full_only=by_external)
    if visible is not None:
        sql += " AND " + visible[0]
        params.extend(visible[1])
    sql += " ORDER BY o.created_at, o.object_id LIMIT %s"
    params.append(limit + 1)
    rows = reading.listed([db.jsonable(row) for row in conn.execute(sql, params).fetchall()], full_only=by_external)
    more, rows = len(rows) > limit, rows[:limit]
    derived = {row["object_id"]: _LIFECYCLE[row["contract_version"]](conn, ctx, row) for row in rows}
    last = rows[-1] if rows else None
    return {"items": [header(row, derived[row["object_id"]]) for row in rows],
            "next_cursor": list_query.encode_cursor(ENDPOINT, ctx, given, [last["created_at"], last["object_id"]])
            if more and last else None}


def ranked_objects(conn: Any, ctx: Any, question: str, limit: int, offset: int, *,
                   reading: world_read_policy.Reading) -> dict[str, Any]:
    """公司取材的一页对象头：在 scope 里全部可读的对象（同列对象，不含状态快照）上按问题打分，再截断取页。

    分数是 word_similarity(问题, 对象文字)（迁移 0074 的 gov_world_search_text），加上关系相连的候选里最高分的一半，
    两个方向都算。文字与关系只取调用者读得到的那一修订：能 full 读的取最新修订、全部块；只到 formal 的取正式内容指针
    那一修订的正式块，还没有正式内容（或绑在 0.2、0.1，只认 full）的只取标题。不然排序本身就把他看不到的文字漏出去。
    同分按建立时刻、对象 id。返回本页表头与下一页的 offset（没有下一页为 None）。"""
    db._assignments(conn, ctx)  # 同列对象：scope 内没有生效指派是 403
    visible = reading.objects_condition("o") or ("TRUE", [])
    full = reading.objects_condition("g", full_only=True) or ("TRUE", [])  # 没有读策略与 shadow 时都是 full
    formal = {kind: sorted(world_read_policy.formal_block_ids(kind)) for kind in world_registry.object_types()}
    fields = sorted({item["field"] for spec in world_registry.registry()["objects"] for item in spec["relation_fields"]})
    sql = f"""WITH c AS ({_HEAD} AND o.object_type <> 'StateSnapshot' AND {visible[0]}),
        s AS (SELECT g.object_id, t.payload, word_similarity(%s, gov_world_search_text(t.payload, CASE
                       WHEN f.full_read THEN NULL
                       WHEN g.effective_revision_id IS NULL OR c.contract_version <> %s THEN '{{}}'::text[]
                       ELSE ARRAY(SELECT jsonb_array_elements_text(%s::jsonb -> g.object_type)) END)) AS score
                FROM c JOIN gov_objects g ON g.scope_id=%s AND g.object_id=c.object_id
                CROSS JOIN LATERAL (SELECT {full[0]} AS full_read) f
                JOIN gov_object_revisions t ON t.scope_id=g.scope_id AND t.revision_id=CASE WHEN f.full_read
                     THEN g.latest_revision_id ELSE COALESCE(g.effective_revision_id, g.latest_revision_id) END),
        pins AS (SELECT s.object_id::text AS source, p.pin->>'object_id' AS target
                   FROM s CROSS JOIN unnest(%s::text[]) AS rel(field)
                   CROSS JOIN LATERAL jsonb_array_elements(CASE jsonb_typeof(s.payload->rel.field)
                       WHEN 'array' THEN s.payload->rel.field WHEN 'object' THEN jsonb_build_array(s.payload->rel.field)
                       ELSE '[]'::jsonb END) AS p(pin)
                  WHERE jsonb_typeof(p.pin) = 'object'),
        near AS (SELECT l.object_id, max(n.score) AS score
                   FROM (SELECT source AS object_id, target AS other FROM pins
                         UNION ALL SELECT target, source FROM pins) l
                   JOIN s n ON n.object_id::text = l.other GROUP BY l.object_id)
        SELECT c.* FROM c JOIN s ON s.object_id=c.object_id LEFT JOIN near ON near.object_id=c.object_id::text
         ORDER BY s.score + 0.5 * COALESCE(near.score, 0) DESC, c.created_at, c.object_id OFFSET %s LIMIT %s"""
    params = [ctx.scope_id, *visible[1], question, CONTRACT_VERSION, Jsonb(formal), ctx.scope_id, *full[1], fields,
              offset, limit + 1]
    # 不用服务端预备语句：同一连接上执行多次后 PG 改用通用计划，1 万个对象的 scope 上从约 0.2 s 变成约 3 s（#21 实测）。
    rows = reading.listed([db.jsonable(row) for row in conn.execute(sql, params, prepare=False).fetchall()])
    more, rows = len(rows) > limit, rows[:limit]
    return {"items": [header(row, _LIFECYCLE[row["contract_version"]](conn, ctx, row)) for row in rows],
            "next_offset": offset + limit if more else None}


def header(row: dict[str, Any], lifecycle: dict[str, Any] | None) -> dict[str, Any]:
    """对象头（契约第 15.2 节）。类型的中文名按对象绑定的版本取登记；类别按类型名取 0.3 登记的三层。0.3 对象的生命周期
    另带 ``upgraded_from``（契约 0.3 第 1.3 节，同取对象），0.2、0.1 对象照它们的版本没有这一项。"""
    spec = _REGISTRY[row["contract_version"]].object_spec(row["object_type"])
    category = world_registry.category(world_registry.object_spec(row["object_type"])["category"])
    return {"object_id": row["object_id"], "object_type": row["object_type"], "type_display_name": spec["display_name"],
            "category": {"id": category["id"], "display_name": category["display_name"]}, "title": row["title"],
            "version": row["version"], "revision_id": row["revision_id"], "object_version": row["object_version"],
            "lifecycle": lifecycle and {key: lifecycle[key] for key in ("status", "display_name", "event_id", "upgraded_from")
                                        if key in lifecycle},
            "domain_id": row["domain_id"], "external_refs": row["external_refs"] or [],
            "contract_version": row["contract_version"]}

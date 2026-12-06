"""对象别名（#23，ADR-0034）：对象之外的一份单独记录（迁移 0075），不进 world 0.3 契约、不进对象修订，不是正式内容。

- ``normalize``、``match_key``：唯一的规范化。写进来的别名都过它；比较用 match_key（规范化后 casefold）。
- ``read``、``write``：一个绑在 0.3 的对象的当前别名（版本最大的一行；没有时版本 0、空清单）。只有能 full 读这个对象的人
  看得到、改得了，否则 404。谁能改借 world_revise_object 的判权（world_v03.check_activity_reviser），另加两条：只认人，
  有生命周期的对象到了终态不改。

import 层：服务层；引 world_v03（判权）、0.3 的读取与登记、world_read_policy（读隔离）与库、错误、模型基类。
"""
from __future__ import annotations

import unicodedata
from typing import Any

from pydantic import Field, StrictInt, StrictStr, field_validator

from . import db, world_read_policy, world_v03
from . import world_v03_readers as readers
from . import world_v03_registry as world_registry
from .errors import GovernedError
from .strict_types import ResponseModel, StrictModel
from .world_v03_models import CONTRACT_VERSION

MAX_ALIASES = 20
MAX_ALIAS_LENGTH = 60
_SURFACE = "world_object_aliases"


def normalize(text: str) -> str:
    """NFKC，去首尾空白，中间的连续空白并成一个空格。"""
    return " ".join(unicodedata.normalize("NFKC", text).split())


def match_key(text: str) -> str:
    return normalize(text).casefold()


def _has_control(text: str) -> bool:
    """规范化后还剩控制字符（NUL 之类，空白已经并掉）：库里的 text 存不下 NUL，一律当作不合法。"""
    return any(unicodedata.category(char) == "Cc" for char in text)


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

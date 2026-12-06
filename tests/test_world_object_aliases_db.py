"""对象别名的读与改（#23，ADR-0034），在隔离库上测。

世界是读隔离的那个（tests/read_isolation_fixture.py：公司域加单元甲 ua、单元乙 ub），多一个 Agent：bot 在 ua 持 AGENT
（有门对象的活动属性它按修订规则改得了，用来看别名只认人）。a_ic 在 ua 下多建四个 Task（中文标题、英文标题、备用、
一个随后取消的），别名都经 HTTP 写：

- ua.task 「代号甲」「老项目」，ua.mission 「老项目」（a_ic，Mission DRI）；
- ub.task 「代号甲」「老项目」（b_ic）。

装读策略、发授权走控制面（迁移所有者），标 owner。
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from memory_service_runtime.governed import control
from tests import read_isolation_fixture as fixture
from tests.test_read_isolation_db import _cmd, _grant, _install

pytestmark = [pytest.mark.db, pytest.mark.owner]

AGENTS = {
    "bot": {"type": "agent", "display_name": "Synthetic co-agent of unit A", "roles": {"ua": ["AGENT"]}},
}
TASKS = (("pay", "支付系统重构"), ("pay_en", "Payment system refactor"), ("spare", "合成 Task（备用）"),
         ("cancelled", "合成 Task（已取消）"))


def _put(world, who: str, key: str, aliases: list[str], expected_version: int):
    return world.w.clients[who].put(f"/v1/world-app/objects/{world.made[key]}/aliases",
                                    json={"aliases": aliases, "expected_version": expected_version})


def _get(world, who: str, key: str):
    return world.w.clients[who].get(f"/v1/world-app/objects/{world.made[key]}/aliases")


@contextmanager
def _enforced(world, tmp_path_factory):
    """装 enforce 的读策略，给出发授权的函数；退出时撤掉发过的授权，回到 shadow（答案与没有读策略一字不差）。"""
    grants: list[str] = []
    _install(world, tmp_path_factory, "enforce")
    try:
        yield lambda principal, level, **target: grants.append(_grant(world, principal, level, **target))
    finally:
        for grant in grants:
            _cmd(control.revoke_read, scope_id=world.scope, grant_id=grant)
        _install(world, tmp_path_factory, "shadow")


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    patch = pytest.MonkeyPatch()
    patch.setattr(fixture, "SPEC", {**fixture.SPEC, "principals": {**fixture.SPEC["principals"], **AGENTS}})
    try:
        with fixture.seeded(tmp_path_factory) as seeded:
            w, made = seeded.w, seeded.made
            for key, title in TASKS:
                made[key] = w.act("a_ic", "world_create_object", params={
                    "domain_id": seeded.domain["ua"], "object_type": "Task",
                    "payload": {"blocks": {}, "title": title, "parent_ref": w.ref(made["ua.mission"])}})["object_id"]
            w.act("a_ic", "world_cancel", made["cancelled"], {})
            for who, key, aliases in (("a_ic", "ua.task", ["代号甲", "老项目"]), ("a_ic", "ua.mission", ["老项目"]),
                                      ("b_ic", "ub.task", ["代号甲", "老项目"])):
                response = _put(seeded, who, key, aliases, 0)
                assert response.status_code == 200, response.text
            yield seeded
    finally:
        patch.undo()


# ------------------------------------------------------------------ 改与读
def test_a_responsible_person_records_versions_and_may_clear_them(world):
    body = _get(world, "ceo", "ua.task").json()
    assert (body["version"], body["aliases"], body["recorded_by"]) == (1, ["代号甲", "老项目"], world.pid["a_ic"])
    assert body["recorded_at"]
    assert _get(world, "a_ic", "spare").json() == {"object_id": world.made["spare"], "version": 0, "aliases": [],
                                                    "recorded_by": None, "recorded_at": None}
    first = _put(world, "a_ic", "spare", ["  ＰＡＹ　v2 "], 0)
    assert (first.status_code, first.json()["version"], first.json()["aliases"]) == (200, 1, ["PAY v2"])
    cleared = _put(world, "a_ic", "spare", [], 1)
    assert (cleared.status_code, cleared.json()["version"], cleared.json()["aliases"]) == (200, 2, [])
    assert _get(world, "a_ic", "spare").json()["version"] == 2


def test_the_same_list_again_records_no_version_even_with_a_stale_expected_version(world):
    again = _put(world, "a_ic", "ua.task", [" 代号甲", "老项目 "], 0)
    assert again.status_code == 200, again.text
    assert (again.json()["version"], again.json()["aliases"]) == (1, ["代号甲", "老项目"])
    assert _get(world, "a_ic", "ua.task").json()["version"] == 1


def test_a_different_list_on_a_stale_version_is_a_version_conflict(world):
    stale = _put(world, "a_ic", "ua.task", ["代号乙"], 0)
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "VERSION_CONFLICT")
    assert _get(world, "a_ic", "ua.task").json()["aliases"] == ["代号甲", "老项目"]


@pytest.mark.parametrize("who, key", [("mover", "ua.task"), ("b_ic", "ua.task"), ("a_ic", "ub.task")])
def test_a_person_who_cannot_revise_the_object_is_refused(world, who, key):
    refused = _put(world, who, key, ["别人的简称"], 1)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "FORBIDDEN")


def test_an_agent_is_refused_even_where_it_could_revise_the_activity_attributes(world):
    # bot 在 ua 持 AGENT：有门对象（Mission）只改活动属性的修订它做得了，别名这一版仍只认人。
    refused = _put(world, "bot", "ua.mission", ["机器人起的名"], 1)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "FORBIDDEN")
    assert _get(world, "a_ic", "ua.mission").json()["aliases"] == ["老项目"]


def test_a_cancelled_object_keeps_its_aliases(world):
    refused = _put(world, "a_ic", "cancelled", ["取消了的"], 0)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "INVALID_STATE")


@pytest.mark.parametrize("aliases", [["甲", " 甲"], ["Pay", "PAY"], ["长" * 61], [f"名{n}" for n in range(21)],
                                     ["空字符\x00"]])
def test_repeated_or_overlong_aliases_are_refused(world, aliases):
    refused = _put(world, "a_ic", "pay", aliases, 0)
    assert refused.status_code == 422, refused.text
    assert _get(world, "a_ic", "pay").json()["version"] == 0


def test_an_unknown_object_is_not_found(world):
    response = world.w.clients["a_ic"].put("/v1/world-app/objects/00000000-0000-4000-8000-000000000000/aliases",
                                          json={"aliases": ["无"], "expected_version": 0})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "NOT_FOUND")


def test_only_a_full_reader_reads_or_changes_aliases(world, tmp_path_factory):
    with _enforced(world, tmp_path_factory) as grant:
        assert _get(world, "a_ic", "ub.task").status_code == 404  # 看不见
        grant("a_ic", "formal", domain=world.domain["ub"])
        for response in (_get(world, "a_ic", "ub.task"), _put(world, "a_ic", "ub.task", ["formal 读者起的名"], 1)):
            assert (response.status_code, response.json()["error"]["code"]) == (404, "NOT_FOUND")
        assert _get(world, "b_ic", "ub.task").json()["aliases"] == ["代号甲", "老项目"]
    assert _get(world, "a_ic", "ub.task").json()["aliases"] == ["代号甲", "老项目"]  # shadow 同没有读策略

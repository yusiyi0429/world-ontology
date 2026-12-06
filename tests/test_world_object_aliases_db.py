"""对象别名与按名字找候选（#23，ADR-0034），在隔离库上测。

世界是读隔离的那个（tests/read_isolation_fixture.py：公司域加单元甲 ua、单元乙 ub），多两个 Agent：bot 在 ua 持 AGENT
（有门对象的活动属性它按修订规则改得了，用来看别名只认人），courier 在 ua、ub 都持 AGENT，配成按域（只选 ua）授权的
来源服务。a_ic 在 ua 下多建四个 Task（中文标题、英文标题、备用、一个随后取消的），别名都经 HTTP 写：

- ua.task 「代号甲」「老项目」，ua.mission 「老项目」（a_ic，Mission DRI）；
- ub.task 「代号甲」「老项目」（b_ic），不在 a_ic 的选择 sel_a 里，也不在 courier 按域选的 ua 里。

a_ic 有两份个人来源选择：sel_a 点名 ua 的 Task、Mission，sel_b 只点名 ub.task（没有读策略时建的，读隔离收紧后看它）。
装读策略、发授权、撤指派、配来源服务走控制面（迁移所有者），标 owner。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from memory_service_runtime.governed import control
from tests import read_isolation_fixture as fixture
from tests.test_read_isolation_db import _cmd, _grant, _install

pytestmark = [pytest.mark.db, pytest.mark.owner]

AGENTS = {
    "bot": {"type": "agent", "display_name": "Synthetic co-agent of unit A", "roles": {"ua": ["AGENT"]}},
    "courier": {"type": "agent", "display_name": "Synthetic source service", "roles": {"ua": ["AGENT"], "ub": ["AGENT"]}},
}
TASKS = (("pay", "支付系统重构"), ("pay_en", "Payment system refactor"), ("spare", "合成 Task（备用）"),
         ("cancelled", "合成 Task（已取消）"))


def _now(**delta) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


def _choice(**targets) -> dict:
    return {"source": {"adapter": "work-increment/0.1", "source_id": "synthetic-alias-meeting",
                       "locator": "meeting:synthetic-alias"},
            "version_scope": "selected_snapshot", "selected_snapshot": "minutes-v1", "audience": "current_scope_members",
            "read_evidence": {"kind": "own_material", "reference": "dialogue:synthetic-alias-read"},
            "transfer_evidence": {"kind": "own_material", "reference": "dialogue:synthetic-alias-transfer"},
            "target_task_ids": [], **targets}


def _select(world, who: str, **targets) -> dict:
    client = world.w.clients[who]
    request = client.post("/v1/world-app/sources/prepare", json={"choice": _choice(**targets)}).json()["request"]
    selected = client.post("/v1/world-app/sources", json={"request": request, "confirmation": {
        "mode": "current_dialogue", "decision": "confirm", "approved_digest": request["digest"],
        "text": "Allow this synthetic meeting into these Tasks.", "confirmed_at": _now()}})
    assert selected.status_code == 200, selected.text
    return selected.json()["selection"]


def _configure_courier(world, tmp_path_factory, expected_version: int = 0, **targets) -> None:
    path = tmp_path_factory.mktemp("courier") / "choice.json"
    path.write_text(json.dumps({**_choice(**(targets or {"target_domain_ids": [world.domain["ua"]]})),
                                "read_evidence": {"kind": "provider_grant", "reference": "test:source-read"},
                                "transfer_evidence": {"kind": "source_owner_approval", "reference": "test:source-transfer"}}),
                    encoding="utf-8")
    _cmd(control.configure_source_service, scope_id=world.scope, principal_id=world.pid["courier"], expected_version=expected_version,
         choice_json=str(path), valid_until=_now(days=1), reviewer_id=world.pid["a_dri"], maintainer_id=world.pid["ceo"])


def _put(world, who: str, key: str, aliases: list[str], expected_version: int):
    return world.w.clients[who].put(f"/v1/world-app/objects/{world.made[key]}/aliases",
                                    json={"aliases": aliases, "expected_version": expected_version})


def _get(world, who: str, key: str):
    return world.w.clients[who].get(f"/v1/world-app/objects/{world.made[key]}/aliases")


def _found(world, who: str, selection: dict, name: str, **params) -> dict:
    response = world.w.clients[who].get(f"/v1/world-app/sources/{selection['selection_id']}/candidates",
                                        params={"name": name, **params})
    assert response.status_code == 200, response.text
    return response.json()


def _serviced(world, name: str) -> dict:
    response = world.w.clients["courier"].get("/v1/world-service/sources/candidates", params={"name": name})
    assert response.status_code == 200, response.text
    return response.json()


def _hits(world, body: dict) -> list[tuple]:
    keys = {object_id: key for key, object_id in world.made.items()}
    return [(keys[item["ref"].split("@")[0]], item["match"], item["matched_on"], item["matched_text"])
            for item in body["candidates"]]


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


@contextmanager
def _revoked(world, who: str, unit: str):
    """撤 who 在 unit 的指派（同 test_read_isolation_db 的撤权栅栏），退出时还原。"""
    scope, person = world.scope, world.pid[who]
    with control._connect() as conn:
        control._begin(conn, scope)
        control._require_scope(conn, scope, lock=True)
        rows = conn.execute("SELECT assignment_id, valid_to FROM gov_role_assignments WHERE scope_id=%s"
                            " AND principal_id=%s AND domain_id=%s AND active", (scope, person, world.domain[unit])).fetchall()
        conn.execute("UPDATE gov_role_assignments SET valid_to=clock_timestamp()-interval '1 second'"
                     " WHERE scope_id=%s AND assignment_id = ANY(%s)", (scope, [row["assignment_id"] for row in rows]))
        control._advance_epoch(conn, scope)
    try:
        yield
    finally:
        with control._connect() as conn:
            control._begin(conn, scope)
            control._require_scope(conn, scope, lock=True)
            for row in rows:
                conn.execute("UPDATE gov_role_assignments SET valid_to=%s WHERE scope_id=%s AND assignment_id=%s",
                             (row["valid_to"], scope, row["assignment_id"]))
            control._advance_epoch(conn, scope)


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
            seeded.sel_a = _select(seeded, "a_ic", target_task_ids=[made[key] for key in ("ua.task", "pay", "pay_en")],
                                   target_mission_ids=[made["ua.mission"]])
            seeded.sel_b = _select(seeded, "a_ic", target_task_ids=[made["ub.task"]])
            _configure_courier(seeded, tmp_path_factory)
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


# ------------------------------------------------------------------ 找候选
def test_an_alias_finds_its_task_among_the_selected_targets_only(world):
    body = _found(world, "a_ic", world.sel_a, "代号甲")
    assert _hits(world, body) == [("ua.task", "exact", "alias", "代号甲")]  # ub.task 也叫代号甲，但没被选
    assert (body["selection_id"], body["selection_version"], body["name"], body["truncated"]) == (
        world.sel_a["selection_id"], world.sel_a["version"], "代号甲", False)
    head = world.w.read(world.made["ua.task"])["business"]
    assert body["candidates"][0] == {"ref": f"{world.made['ua.task']}@{head['object_version']}", "type": "Task",
                                     "title": "合成 Task ua", "match": "exact", "matched_on": "alias",
                                     "matched_text": "代号甲", "score": 1.0}


def test_a_shared_alias_returns_every_selected_object_and_the_limit_says_it_cut(world):
    body = _found(world, "a_ic", world.sel_a, " 老项目 ")
    assert sorted(_hits(world, body)) == [("ua.mission", "exact", "alias", "老项目"),
                                          ("ua.task", "exact", "alias", "老项目")]
    cut = _found(world, "a_ic", world.sel_a, "老项目", limit=1)
    assert (len(cut["candidates"]), cut["truncated"]) == (1, True)
    assert cut["candidates"][0] == min(body["candidates"], key=lambda item: item["ref"])


def test_titles_match_exactly_ignoring_case_and_similarly_by_word_similarity(world):
    assert _hits(world, _found(world, "a_ic", world.sel_a, "PAYMENT SYSTEM REFACTOR")) == [
        ("pay_en", "exact", "title", "Payment system refactor")]
    short = _found(world, "a_ic", world.sel_a, "支付重构")["candidates"]
    assert [(item["match"], item["matched_on"], item["matched_text"], item["score"]) for item in short] == [
        ("similar", "title", "支付系统重构", 0.4)]
    english = _found(world, "a_ic", world.sel_a, "payment refactor")["candidates"]
    assert [(item["title"], item["match"], item["score"]) for item in english] == [
        ("Payment system refactor", "similar", 0.7083)]
    assert _found(world, "a_ic", world.sel_a, "登录重构")["candidates"] == []


def test_a_cleared_alias_no_longer_matches(world):
    version = _get(world, "a_ic", "pay_en").json()["version"]
    assert _put(world, "a_ic", "pay_en", ["英文版"], version).status_code == 200
    assert _hits(world, _found(world, "a_ic", world.sel_a, "英文版")) == [("pay_en", "exact", "alias", "英文版")]
    assert _put(world, "a_ic", "pay_en", [], version + 1).status_code == 200
    assert _found(world, "a_ic", world.sel_a, "英文版")["candidates"] == []


def test_a_domain_wide_service_finds_only_objects_in_its_domains_where_it_still_holds_a_role(world):
    assert _hits(world, _serviced(world, "代号甲")) == [("ua.task", "exact", "alias", "代号甲")]  # ub 不在所选的域
    assert sorted(_hits(world, _serviced(world, "老项目"))) == [("ua.mission", "exact", "alias", "老项目"),
                                                                ("ua.task", "exact", "alias", "老项目")]
    with _revoked(world, "courier", "ua"):  # 还在 ub 持 AGENT，凭证照样认
        assert _serviced(world, "代号甲")["candidates"] == []
        assert _serviced(world, "合成 Task ua")["candidates"] == []
    assert _hits(world, _serviced(world, "代号甲")) == [("ua.task", "exact", "alias", "代号甲")]


def test_a_service_finds_a_named_task_only_while_it_holds_a_role_in_that_domain(world, tmp_path_factory):
    """#55：服务点名的 Task 与按域选的一样，要服务此刻在 Task 所在域有生效指派（同 target_in_choice）。"""
    _configure_courier(world, tmp_path_factory, 1, target_task_ids=[world.made["ua.task"]])
    try:
        assert _hits(world, _serviced(world, "代号甲")) == [("ua.task", "exact", "alias", "代号甲")]
        with _revoked(world, "courier", "ua"):  # 还在 ub 持 AGENT，凭证照样认
            assert _serviced(world, "代号甲")["candidates"] == []
    finally:
        _configure_courier(world, tmp_path_factory, 2)


def test_a_person_cannot_use_the_service_entry_and_a_service_cannot_use_the_personal_one(world):
    refused = world.w.clients["a_ic"].get("/v1/world-service/sources/candidates", params={"name": "代号甲"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "SOURCE_SERVICE_RESTRICTED")
    refused = world.w.clients["courier"].get(f"/v1/world-app/sources/{world.sel_a['selection_id']}/candidates",
                                             params={"name": "代号甲"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "SOURCE_SERVICE_RESTRICTED")


def test_a_revoked_selection_has_no_candidates(world):
    selection = _select(world, "a_ic", target_task_ids=[world.made["ua.task"]])
    client = world.w.clients["a_ic"]
    revoked = client.post(f"/v1/world-app/sources/{selection['selection_id']}/revoke",
                          json={"expected_version": selection["version"]})
    assert revoked.status_code == 200, revoked.text
    refused = client.get(f"/v1/world-app/sources/{selection['selection_id']}/candidates", params={"name": "代号甲"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "SOURCE_AUTHORIZATION_CHANGED")


@pytest.mark.parametrize("params", [{"name": "  "}, {"name": "甲\x00"}, {"name": "甲", "limit": 0},
                                    {"name": "甲", "limit": 51}, {"name": "甲", "since": "x"}, {}])
def test_a_lookup_needs_a_name_and_a_bounded_limit(world, params):
    response = world.w.clients["a_ic"].get(f"/v1/world-app/sources/{world.sel_a['selection_id']}/candidates",
                                           params=params)
    assert response.status_code == 422, response.text


def test_a_formal_reader_matches_by_title_only_and_never_sees_alias_text(world, tmp_path_factory):
    with _enforced(world, tmp_path_factory) as grant:
        assert _found(world, "a_ic", world.sel_b, "合成 Task ub")["candidates"] == []  # 看不见：点名了也不在池里
        grant("a_ic", "formal", domain=world.domain["ub"])
        assert _found(world, "a_ic", world.sel_b, "代号甲")["candidates"] == []
        by_title = world.w.clients["a_ic"].get(f"/v1/world-app/sources/{world.sel_b['selection_id']}/candidates",
                                               params={"name": "合成 Task ub"})
        assert _hits(world, by_title.json()) == [("ub.task", "exact", "title", "合成 Task ub")]
        assert "代号甲" not in by_title.text and "老项目" not in by_title.text
        assert _hits(world, _found(world, "a_ic", world.sel_a, "代号甲")) == [("ua.task", "exact", "alias", "代号甲")]
    assert _hits(world, _found(world, "a_ic", world.sel_b, "代号甲")) == [("ub.task", "exact", "alias", "代号甲")]

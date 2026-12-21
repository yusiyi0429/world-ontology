"""本机采集选择经 HTTP 接收时的关与读目标（ADR-0024 决定四），隔离的应用角色库。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from tests.test_task_writeback_db import world, seeded_world  # noqa: F401


pytestmark = [pytest.mark.db, pytest.mark.owner]
# 凭据样例在运行时拼出来，源码里不出现完整的形状（免得推送被 secret scanning 拦下）。
TOKEN = "gh" + "p_" + "A1b2C3d4E5f6G7h8" * 2 + "I9j0"
DSN = "postgres" + "://report:" + "S3cret" + "pass@db.example.com/sales"


def _now(minutes=0):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def _select(client, task, source_id):
    choice = {"source": {"adapter": "work-increment/0.1", "source_id": source_id, "locator": f"local-capture:{source_id}"},
              "version_scope": "authorized_increments", "target_task_ids": [task], "audience": "current_scope_members",
              "history": {"start_at": _now(-7 * 24 * 60), "end_at": None,
                          "calendar_reference": "dialogue:synthetic-local-history", "time_zone": "UTC"},
              "read_evidence": {"kind": "own_material", "reference": "dialogue:synthetic-local-read"},
              "transfer_evidence": {"kind": "own_material", "reference": "dialogue:synthetic-local-transfer"}}
    request = client.post("/v1/world-app/sources/prepare", json={"choice": choice}).json()["request"]
    selected = client.post("/v1/world-app/sources", json={"request": request, "confirmation": {
        "mode": "current_dialogue", "decision": "confirm", "approved_digest": request["digest"],
        "text": "Allow this synthetic local capture folder, continuously, into this company.", "confirmed_at": _now()}})
    assert selected.status_code == 200, f"HTTP {selected.status_code}"
    return selected.json()["selection"]


def _item(w, task, n, **changes):
    item = {"item_id": f"entry-{n:064x}", "item_version": f"{n:064x}", "classification": "fact", "target_ref": w.ref(task),
            "field_key": "state/current_state", "value": f"【local-criterion】Synthetic local check {n} passed.",
            "quote": "Synthetic local check passed.", "occurred_at": _now(-30)}
    item.update(changes)
    return item


def _body(selection, source_id, items):
    return {"selection_version": selection["version"], "increment": {
        "source_id": source_id, "snapshot_version": "local-capture-snapshot", "batch_id": f"batch-{uuid4()}",
        "source_ready_at": _now(-1), "items": items}}


def _with_criterion(world):
    w = world.w
    task = w.create("owner", "Task", "eo", {"title": "Synthetic local capture target", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    w.act("ic", "world_revise_object", task, {"payload": {"blocks": {"definition": {"components": [
        {"id": "local-criterion", "type": "acceptance_criterion", "text": "Synthetic: the local check passes."},
    ]}}}})
    return task


def test_an_unfit_local_capture_batch_stores_nothing_and_names_each_refused_item(world):
    w, client = world.w, world.w.clients["ic"]
    task = _with_criterion(world)
    source_id = f"local-capture-claude-{uuid4().hex[:12]}"
    selection = _select(client, task, source_id)
    items = [_item(w, task, 1), _item(w, task, 2, value="Synthetic progress without its criterion."),
             _item(w, task, 3, occurred_at=_now(30)), _item(w, task, 4, quote="Saved in /Users/someone/notes.md")]

    refused = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, items))

    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "SOURCE_ITEMS_REJECTED"
    assert [(entry["item_id"], entry["code"]) for entry in error["rejected"]] == [
        (items[1]["item_id"], "criterion_unlinked"), (items[2]["item_id"], "invalid_increment"),
        (items[3]["item_id"], "local_path")]
    listed = client.get("/v1/world-app/sources/imports", params={"selection_id": selection["selection_id"]})
    assert listed.json()["items"] == []

    accepted = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, items[:1]))
    assert accepted.status_code == 200, f"HTTP {accepted.status_code}"
    first = accepted.json()["imports"][0]

    # 目标的验收条目改了以后，原样重放已收下的那一条仍返回原导入，不被新条目卡住。
    w.act("ic", "world_revise_object", task, {"payload": {"blocks": {"definition": {"components": [
        {"id": "renamed-criterion", "type": "acceptance_criterion", "text": "Synthetic: a renamed criterion."},
    ]}}}})
    replay = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, items[:1]))
    assert replay.status_code == 200, f"HTTP {replay.status_code}"
    assert replay.json()["imports"][0]["import_id"] == first["import_id"]

    # 同一版本换了内容：这道关不管它，照旧由幂等键报冲突。
    changed = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports",
                          json=_body(selection, source_id, [{**items[0], "quote": "Different synthetic quote."}]))
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_a_local_capture_item_with_credential_like_text_is_named_and_the_batch_stores_nothing(world):
    w, client = world.w, world.w.clients["ic"]
    task = _with_criterion(world)
    source_id = f"local-capture-codex-{uuid4().hex[:12]}"
    selection = _select(client, task, source_id)
    items = [_item(w, task, 11), _item(w, task, 12, quote=f"Synthetic deploy used token {TOKEN} today.")]

    refused = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, items))

    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "SOURCE_ITEMS_REJECTED"
    assert [(entry["item_id"], entry["code"]) for entry in error["rejected"]] == [(items[1]["item_id"], "credential_like")]
    assert TOKEN not in refused.text
    listed = client.get("/v1/world-app/sources/imports", params={"selection_id": selection["selection_id"]})
    assert listed.json()["items"] == []

    # 去掉凭据后同一版本重交，照常收下。
    items[1]["quote"] = "Synthetic deploy used a rotated token today."
    accepted = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, items))
    assert accepted.status_code == 200, f"HTTP {accepted.status_code}"
    assert len(accepted.json()["imports"]) == 2


def _send(client, selection, source_id, *items):
    return client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, list(items)))


def _accepted(response):
    assert response.status_code == 200, response.text
    return response.json()["imports"]


def _said(text):
    return {"value": f"【local-criterion】{text}", "quote": text}


def _two_captures(world):
    """本人的两种 Agent 各有一个本机采集选择，选的是同一个目标。"""
    client, task = world.w.clients["ic"], _with_criterion(world)
    return task, *((source_id, _select(client, task, source_id))
                   for source_id in (f"local-capture-{agent}-{uuid4().hex[:12]}" for agent in ("claude", "codex")))


def test_a_copy_of_a_recorded_local_capture_fact_is_refused_across_agents_until_it_is_dropped(world):
    w, client = world.w, world.w.clients["ic"]
    task, (claude_id, claude), (codex_id, codex) = _two_captures(world)
    [first] = _accepted(_send(client, claude, claude_id, _item(w, task, 1, **_said("登录接口冒烟通过。"))))
    assert first["status"] == "completed" and "suspected_duplicates" not in first
    copy, other = _item(w, task, 2, **_said("登录接口 冒烟通过")), _item(w, task, 3, **_said("报表导出改成异步任务"))

    refused = _send(client, codex, codex_id, copy, other)

    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "SOURCE_ITEMS_REJECTED"
    assert error["rejected"] == [{"item_id": copy["item_id"], "item_version": copy["item_version"], "code": "duplicate_fact"}]
    assert "登录接口" not in refused.text
    listed = client.get("/v1/world-app/sources/imports", params={"selection_id": codex["selection_id"]})
    assert listed.json()["items"] == []
    [kept] = _accepted(_send(client, codex, codex_id, other))
    assert kept["status"] == "completed" and "suspected_duplicates" not in kept
    # 又发生了一次的，写明与上一次的区别后照收。
    [again] = _accepted(_send(client, codex, codex_id, {**copy, **_said("登录接口 冒烟通过（16:20 回滚后重跑）"), "occurred_at": _now(-5)}))
    assert again["status"] == "completed"


def test_of_two_copies_in_one_batch_only_the_later_one_is_named(world):
    w, client = world.w, world.w.clients["ic"]
    task, (source_id, selection), _ = _two_captures(world)
    unfit = _item(w, task, 1, **_said("登录接口冒烟通过"), occurred_at=_now(30))
    first, second = (_item(w, task, n, **_said("登录接口冒烟通过")) for n in (2, 3))

    refused = _send(client, selection, source_id, unfit, first, second)

    # 自己就不合格的那条不算在前面。
    assert [(entry["item_id"], entry["code"]) for entry in refused.json()["error"]["rejected"]] == [
        (unfit["item_id"], "invalid_increment"), (second["item_id"], "duplicate_fact")]
    assert len(_accepted(_send(client, selection, source_id, first))) == 1


@pytest.mark.parametrize("unrecorded", [{"classification": "suggestion"}, {"constraint": "upstream_blocked"}, {"quote": None}])
def test_an_earlier_item_in_the_batch_that_will_only_wait_does_not_hold_back_the_fact(world, unrecorded):
    w, client = world.w, world.w.clients["ic"]
    task, (source_id, selection), _ = _two_captures(world)
    waiting = _item(w, task, 1, **{**_said("报表导出改成异步任务"), **unrecorded})

    held, recorded = _accepted(_send(client, selection, source_id, waiting, _item(w, task, 2, **_said("报表导出改成异步任务"))))

    assert held["status"] == "pending" and recorded["status"] == "completed"


def test_the_same_item_sent_again_is_not_its_own_copy(world):
    w, client = world.w, world.w.clients["ic"]
    task, (source_id, selection), _ = _two_captures(world)
    item = _item(w, task, 1, **_said("登录接口冒烟通过"))
    [first] = _accepted(_send(client, selection, source_id, item))

    replay, fresh = _accepted(_send(client, selection, source_id, item, _item(w, task, 2, **_said("报表导出改成异步任务"))))
    assert (replay["import_id"], replay["version"]) == (first["import_id"], first["version"])
    assert "suspected_duplicates" not in replay and "suspected_duplicates" not in fresh
    # 重新选择来源后重交同一条，照旧认出已经记过，不当成照抄。
    revoked = client.post(f"/v1/world-app/sources/{selection['selection_id']}/revoke", json={"expected_version": selection["version"]})
    assert revoked.status_code == 200
    [reused] = _accepted(_send(client, _select(client, task, source_id), source_id, item))
    assert reused["import_id"] != first["import_id"] and reused["source_record_reused"] is True
    assert "suspected_duplicates" not in reused


def test_a_corrected_or_unrecorded_fact_does_not_hold_back_the_same_words(world):
    w, client = world.w, world.w.clients["ic"]
    task, (source_id, selection), _ = _two_captures(world)
    [wrong] = _accepted(_send(client, selection, source_id, _item(w, task, 1, **_said("登录接口冒烟通过"))))
    w.act("ic", "world_record_event", params={"category": "correction", "subject_refs": [w.ref(task)], "occurred_at": _now(),
        "supersedes_event_id": wrong["source_receipt"]["result"]["event_id"], "content": {"text": "那一次其实没有跑完。"}})
    [again] = _accepted(_send(client, selection, source_id, _item(w, task, 2, **_said("登录接口冒烟通过"))))
    assert again["source_receipt"] and "suspected_duplicates" not in again

    [held] = _accepted(_send(client, selection, source_id, _item(w, task, 3, **_said("报表导出改成异步任务"), classification="suggestion")))
    assert held["status"] == "pending"
    [recorded] = _accepted(_send(client, selection, source_id, _item(w, task, 4, **_said("报表导出改成异步任务"))))
    assert recorded["source_receipt"] and "suspected_duplicates" not in recorded


def test_facts_that_differ_in_a_number_or_a_negation_are_all_recorded_without_a_note(world):
    w, client = world.w, world.w.clients["ic"]
    task, (claude_id, claude), (codex_id, codex) = _two_captures(world)
    pairs = [("数据迁移完成 50%", "数据迁移完成 80%"), ("支付接口未上线", "支付接口已上线"),
             ("第一批用例通过", "第二批用例通过"), ("The gateway is online", "The gateway is not online")]
    _accepted(_send(client, claude, claude_id, *(_item(w, task, n, **_said(first)) for n, (first, _) in enumerate(pairs, 1))))

    later = _accepted(_send(client, codex, codex_id, *(_item(w, task, n, **_said(second)) for n, (_, second) in enumerate(pairs, 11))))

    assert len(later) == len(pairs) and all(row["source_receipt"] for row in later)
    assert not any("suspected_duplicates" in row for row in later)


def test_the_same_thing_in_other_words_is_recorded_with_the_pair_noted_for_review(world):
    w, client = world.w, world.w.clients["ic"]
    task, (claude_id, claude), (codex_id, codex) = _two_captures(world)
    [first] = _accepted(_send(client, claude, claude_id, _item(w, task, 1, **_said("登录接口冒烟用例全部通过（实测）"))))

    items = [_item(w, task, 2, **_said("实测：登录接口的冒烟用例全部通过")), _item(w, task, 3, **_said("登录接口冒烟用例全部通过了，实测"))]
    second, third = _accepted(_send(client, codex, codex_id, *items))

    assert second["status"] == third["status"] == "completed"
    [noted] = second["suspected_duplicates"]
    assert (noted["import_id"], noted["item_id"], noted["item_version"]) == (
        first["import_id"], first["source_item_id"], first["source_version"])
    assert 0.35 <= noted["similarity"] <= 1
    # 同一批里排在前面的也指得到，最像的在前。
    assert {entry["import_id"] for entry in third["suspected_duplicates"]} == {first["import_id"], second["import_id"]}
    scores = [entry["similarity"] for entry in third["suspected_duplicates"]]
    assert scores == sorted(scores, reverse=True)
    listed = client.get("/v1/world-app/sources/imports", params={"selection_id": codex["selection_id"]}).json()["items"]
    assert {row["import_id"]: row["suspected_duplicates"] for row in listed} == {
        row["import_id"]: row["suspected_duplicates"] for row in (second, third)}


def test_other_sources_neither_check_nor_count_for_copies(world):
    w, client = world.w, world.w.clients["ic"]
    task, (local_id, local), _ = _two_captures(world)
    source_id = f"capture:{uuid4()}"
    selection = _select(client, task, source_id)
    copies = _accepted(_send(client, selection, source_id, *(_item(w, task, n, **_said("登录接口冒烟通过")) for n in (1, 2))))
    assert len(copies) == 2 and not any("suspected_duplicates" in row for row in copies)

    [captured] = _accepted(_send(client, local, local_id, _item(w, task, 3, **_said("登录接口冒烟通过"))))
    assert "suspected_duplicates" not in captured


def test_other_sources_refuse_credential_like_text_too(world):
    w, client = world.w, world.w.clients["ic"]
    task = _with_criterion(world)
    source_id = f"capture:{uuid4()}"
    selection = _select(client, task, source_id)
    items = [_item(w, task, 21, value="Synthetic progress."),
             _item(w, task, 22, value=["Synthetic report moved.", f"Read it from {DSN}"])]

    refused = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, items))

    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "SOURCE_ITEMS_REJECTED" and "local capture" not in error["message"]
    assert [(entry["item_id"], entry["code"]) for entry in error["rejected"]] == [(items[1]["item_id"], "credential_like")]
    assert "S3cretpass" not in refused.text
    listed = client.get("/v1/world-app/sources/imports", params={"selection_id": selection["selection_id"]})
    assert listed.json()["items"] == []


def test_a_clarification_that_adds_credential_like_text_is_refused(world):
    w, client = world.w, world.w.clients["ic"]
    task = _with_criterion(world)
    source_id = f"capture:{uuid4()}"
    selection = _select(client, task, source_id)
    item = _item(w, task, 31, field_key=None, quote=None, value="Synthetic progress.")
    held = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports",
                       json=_body(selection, source_id, [item])).json()["imports"][0]
    assert held["status"] == "pending"
    path = f"/v1/world-app/sources/imports/{held['import_id']}/clarify"

    refused = client.post(path, json={"expected_version": held["version"], "field_key": "state/current_state",
                                      "quote": f"Synthetic progress, pushed with {TOKEN}."})

    assert refused.status_code == 422
    assert refused.json()["error"]["rejected"] == [{"item_id": item["item_id"], "item_version": item["item_version"],
                                                     "code": "credential_like"}]
    assert TOKEN not in refused.text
    clarified = client.post(path, json={"expected_version": held["version"], "field_key": "state/current_state",
                                        "quote": "Synthetic progress, pushed."})
    assert clarified.status_code == 200, f"HTTP {clarified.status_code}"


def test_other_sources_keep_their_existing_pending_route_for_an_unselected_target(world):
    w, client = world.w, world.w.clients["ic"]
    task = _with_criterion(world)
    source_id = f"capture:{uuid4()}"
    selection = _select(client, task, source_id)
    item = _item(w, task, 5, target_ref=w.ref(world.made["M_est"]), value="Synthetic progress.")

    response = client.post(f"/v1/world-app/sources/{selection['selection_id']}/imports", json=_body(selection, source_id, [item]))

    assert response.status_code == 200, f"HTTP {response.status_code}"
    assert response.json()["imports"][0]["status"] == "pending"


def test_targets_returns_what_the_component_gave_the_agent(world):
    w, client = world.w, world.w.clients["ic"]
    task = _with_criterion(world)
    source_id = f"local-capture-codex-{uuid4().hex[:12]}"
    selection = _select(client, task, source_id)
    w.act("ic", "world_record_event", params={"category": "other", "subject_refs": [w.ref(task)], "occurred_at": _now(-60),
                                               "content": {"text": "Synthetic recorded fact."}})
    w.act("ic", "world_record_event", params={"category": "other", "subject_refs": [w.ref(task)], "occurred_at": _now(-3 * 24 * 60),
                                               "content": {"text": "Synthetic older fact."}})

    response = client.get(f"/v1/world-app/sources/{selection['selection_id']}/targets", params={"since": _now(-24 * 60)})
    early = client.get(f"/v1/world-app/sources/{selection['selection_id']}/targets", params={"since": _now(-30 * 24 * 60)})
    assert early.status_code == 200 and early.json()["since"] == selection["choice"]["history"]["start_at"].replace("+00:00", "Z")

    assert response.status_code == 200, f"HTTP {response.status_code}"
    body = response.json()
    assert body["selection_version"] == selection["version"]
    [target] = body["targets"]
    current = w.read(task)["business"]
    assert target["ref"] == f"{task}@{current['version']}"
    assert (target["type"], target["field_key"]) == ("Task", "state/current_state")
    assert target["criteria"] == [{"id": "local-criterion", "kind": "acceptance_criterion", "text": "Synthetic: the local check passes."}]
    assert [fact["text"] for fact in target["recorded"]] == ["Synthetic recorded fact."]
    assert client.get(f"/v1/world-app/sources/{selection['selection_id']}/targets", params={"other": "x"}).status_code == 422

    revoked = client.post(f"/v1/world-app/sources/{selection['selection_id']}/revoke", json={"expected_version": selection["version"]})
    assert revoked.status_code == 200
    after = client.get(f"/v1/world-app/sources/{selection['selection_id']}/targets")
    assert after.status_code == 403 and after.json()["error"]["code"] == "SOURCE_AUTHORIZATION_CHANGED"
    stranger = world.w.clients["owner"].get(f"/v1/world-app/sources/{selection['selection_id']}/targets")
    assert stranger.status_code == 404

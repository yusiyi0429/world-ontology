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
            "field_key": "state/current_state", "value": "【local-criterion】Synthetic local check passed.",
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

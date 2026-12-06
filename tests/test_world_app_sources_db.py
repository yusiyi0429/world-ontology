"""Source permissions and routing through HTTP on an isolated application-role database."""
from datetime import datetime, timedelta, timezone
from copy import deepcopy
from uuid import uuid4

import pytest

from tests.test_task_writeback_db import world, seeded_world  # noqa: F401
from tests.test_world_v03_lifecycle_db import _run
from memory_service_runtime.governed import canon, checkpoints, control
from memory_service_runtime.governed.errors import GovernedError


pytestmark = [pytest.mark.db, pytest.mark.owner]


@pytest.fixture(scope="module", autouse=True)
def source_router():
    from memory_service_app.main import app
    from memory_service_runtime.governed.world_app_sources_routes import router

    original = list(app.router.routes)
    if not any(getattr(route, "path", None) == "/v1/world-app/sources/prepare" for route in original):
        app.include_router(router)
    yield
    app.router.routes[:] = original
    app.openapi_schema = None


def _choice(task):
    return {"source": {"adapter": "work-increment/0.1", "source_id": "work:report-one", "locator": "https://example.invalid/work/report-one"},
            "version_scope": "authorized_increments", "target_task_ids": [task], "audience": "current_scope_members",
            "history": {"start_at": (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(), "end_at": None,
                        "calendar_reference": "dialogue:synthetic-source-history", "time_zone": "UTC"},
            "read_evidence": {"kind": "own_material", "reference": "dialogue:source-read-consent"},
            "transfer_evidence": {"kind": "source_owner_approval", "reference": "dialogue:source-transfer-consent"}}


def _confirm(request):
    return {"request": request, "confirmation": {"mode": "current_dialogue", "decision": "confirm", "approved_digest": request["digest"],
            "text": "Allow this source and these necessary increments in the displayed company and Tasks.",
            "confirmed_at": datetime.now(timezone.utc).isoformat()}}


def _select(client, task, *, source=None, history=None):
    choice = _choice(task)
    if source:
        choice["source"] = source
        if source["adapter"] == "tianshu-meeting-v2.sample":
            choice.update(version_scope="selected_snapshot", selected_snapshot="snapshot-1")
            choice.pop("history")
    if history is not None:
        choice["history"] = history
    preview = client.post("/v1/world-app/sources/prepare", json={"choice": choice})
    assert preview.status_code == 200, f"HTTP {preview.status_code}"
    selected = client.post("/v1/world-app/sources", json=_confirm(preview.json()["request"]))
    assert selected.status_code == 200, f"HTTP {selected.status_code}"
    return selected.json()["selection"]


def _increment(w, task, *, item_id, field="state/current_state", value="A necessary progress increment.", classification="fact"):
    moment = datetime.now(timezone.utc).isoformat()
    return {"selection_version": 1, "increment": {"source_id": "work:report-one", "snapshot_version": "snapshot-1", "batch_id": f"batch:{item_id}",
        "source_ready_at": moment, "items": [{"item_id": item_id, "item_version": "v1", "classification": classification,
            "target_ref": w.ref(task), "field_key": field, "value": value, "quote": "A necessary bounded source statement.",
            "occurred_at": moment, "locator": f"message:{item_id}", "links": []}]}}


def _prepared_definition(world, name):
    w, client = world.w, world.w.clients["ic"]
    task = w.create("owner", "Task", "eo", {"title": "Synthetic source approval", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    selected = _select(client, task)
    body = _increment(w, task, item_id=name, field="new:definition/outcome", value="A concrete proposed outcome.")
    response = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert response.status_code == 200
    record = response.json()["imports"][0]
    assert record["status"] == "task_prepared"
    return task, selected, body, record


def _select_mission(client, mission):
    choice = {**_choice(mission), "target_task_ids": [], "target_mission_ids": [mission]}
    preview = client.post("/v1/world-app/sources/prepare", json={"choice": choice})
    assert preview.status_code == 200, preview.text
    selected = client.post("/v1/world-app/sources", json=_confirm(preview.json()["request"]))
    assert selected.status_code == 200, selected.text
    return selected.json()["selection"]


def test_a_person_cannot_select_targets_by_domain(world):
    """按域授权只给控制面批准的来源服务（#22）；本人的选择照旧逐个点名，预览和提交两条路都拒。"""
    from memory_service_runtime.governed import canon

    client, eo = world.w.clients["ic"], world.ids["domains"]["eo"]
    widened = {**_choice(world.made["T_assigned"]), "target_domain_ids": [eo]}
    refused = client.post("/v1/world-app/sources/prepare", json={"choice": widened})
    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "INVALID_REQUEST")
    preview = client.post("/v1/world-app/sources/prepare", json={"choice": _choice(world.made["T_assigned"])})
    request = {**preview.json()["request"], "choice": {**preview.json()["request"]["choice"], "target_domain_ids": [eo]}}
    request["digest"] = canon.digest({key: value for key, value in request.items() if key != "digest"})
    submitted = client.post("/v1/world-app/sources", json=_confirm(request))
    assert (submitted.status_code, submitted.json()["error"]["code"]) == (422, "INVALID_REQUEST")
    assert client.get("/v1/world-app/sources").json()["items"] == []


def test_source_read_transfer_and_business_decisions_are_separate_and_selection_is_person_bound(world):
    client, task = world.w.clients["ic"], world.made["T_assigned"]
    choice = _choice(task)
    missing = client.post("/v1/world-app/sources/prepare", json={"choice": {**choice, "transfer_evidence": None}})
    assert missing.status_code == 200, f"HTTP {missing.status_code}"
    assert missing.json()["status"] == "source_permission_missing" and missing.json()["request"] is None
    assert missing.json()["missing"] == ["transfer_evidence"]
    preview = client.post("/v1/world-app/sources/prepare", json={"choice": choice})
    assert preview.status_code == 200, f"HTTP {preview.status_code}"
    request = preview.json()["request"]
    assert request["binding"] == {"scope_id": world.ids["scope_id"], "principal_id": world.pid["ic"]}
    assert client.get("/v1/world-app/sources").json()["items"] == []
    submission = _confirm(request)
    saved = client.post("/v1/world-app/sources", json=submission)
    assert saved.status_code == 200, f"HTTP {saved.status_code}"
    selected = saved.json()["selection"]
    assert selected["status"] == "active" and selected["version"] == 1
    assert selected["authorization_basis"] == "reported_current_dialogue"
    again = client.post("/v1/world-app/sources", json=submission)
    assert again.json()["selection"]["selection_id"] == selected["selection_id"]
    assert world.w.clients["owner"].get(f"/v1/world-app/sources/{selected['selection_id']}").status_code == 404
    assert world.w.read(task)["business"]["plan_confirmation"]["confirmed_event_id"] is None
    revoked = client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1})
    assert revoked.status_code == 200, f"HTTP {revoked.status_code}"
    assert revoked.json()["selection"]["status"] == "revoked" and revoked.json()["selection"]["version"] == 2


def test_a_window_confirmation_is_recorded_as_the_component_window_not_as_a_dialogue(world):
    client, task = world.w.clients["ic"], world.made["T_assigned"]
    choice = {**_choice(task), "source": {"adapter": "work-increment/0.1", "source_id": "local-capture-codex-window",
                                          "locator": "local-capture:local-capture-codex-window"},
              "transfer_evidence": {"kind": "own_material", "reference": "world-capture:window/transfer"}}
    request = client.post("/v1/world-app/sources/prepare", json={"choice": choice}).json()["request"]
    submission = _confirm(request)
    submission["confirmation"].update(mode="component_window", text="在 World Capture 窗口点了「确认并开始采集」。")
    saved = client.post("/v1/world-app/sources", json=submission)
    assert saved.status_code == 200, f"HTTP {saved.status_code}"
    selected = saved.json()["selection"]
    assert selected["authorization_basis"] == "reported_component_window"
    assert selected["confirmation"]["mode"] == "component_window"
    assert client.post("/v1/world-app/sources", json=submission).json()["selection"]["selection_id"] == selected["selection_id"]
    # The same request confirmed elsewhere is another decision, not a replay of the window confirmation.
    submission["confirmation"]["mode"] = "current_dialogue"
    assert client.post("/v1/world-app/sources", json=submission).status_code != 200
    unknown = _confirm(request)
    unknown["confirmation"]["mode"] = "agent_claimed"
    assert client.post("/v1/world-app/sources", json=unknown).status_code == 422


def test_an_authorized_ordinary_increment_updates_actual_task_state_without_confirming_completion(world):
    client, task = world.w.clients["ic"], world.made["T_prog"]
    selected = _select(client, task)
    moment = datetime.now(timezone.utc).isoformat()
    body = {"selection_version": 1, "increment": {"source_id": "work:report-one", "snapshot_version": "snapshot-1", "batch_id": "batch-1",
        "source_ready_at": moment, "items": [{"item_id": "progress-1", "item_version": "v1", "classification": "fact",
            "target_ref": world.w.ref(task), "field_key": "state/current_state", "value": "Synthetic interface passed; not formally complete.",
            "quote": "The interface passed; formal completion remains undecided.", "occurred_at": moment,
            "locator": "message:progress-1", "links": ["https://example.invalid/progress-1"]}]}}
    result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert result.status_code == 200, f"HTTP {result.status_code}"
    imported = result.json()["imports"][0]
    assert imported["status"] == "completed" and result.json()["business_successes"] == 1
    assert imported["result"]["status"] == "written_unconfirmed_state"
    read = client.get(f"/v1/task-writeback/tasks/{task}").json()
    current = next(block["value"] for block in read["task"]["records"]["latest_state"]["blocks"] if block["id"] == "current_state")
    assert current["text"] == "Synthetic interface passed; not formally complete."
    assert read["task"]["records"]["lifecycle"]["status"] == "in_progress"
    assert current["refs"][0]["ref"] == f"event:{imported['source_receipt']['result']['event_id']}"
    replay = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert replay.status_code == 200, f"HTTP {replay.status_code}"
    assert replay.json()["imports"][0]["result"]["receipt"]["receipt_id"] == imported["result"]["receipt"]["receipt_id"]
    revoked = client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1})
    assert revoked.status_code == 200
    observed = client.get(f"/v1/world-app/sources/imports/{imported['import_id']}/result")
    assert observed.status_code == 200, f"HTTP {observed.status_code}"
    assert observed.json()["source_authorization_current"] is False
    assert observed.json()["task_verification"]["recorded"] is True
    world.w.act("ic", "world_record_event", params={"category": "other", "subject_refs": [world.w.ref(task)],
        "occurred_at": datetime.now(timezone.utc).isoformat(), "content": {"text": "Synthetic later independent knowledge."}})
    current = client.get(f"/v1/world-app/sources/imports/{imported['import_id']}/result")
    assert current.status_code == 200
    assert current.json()["observation_status"] == "later_knowledge_requires_review"


def test_unknown_placement_offers_actual_readable_candidates_without_copying_the_source_again(world):
    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    selected = _select(client, task)
    body = _increment(w, task, item_id="locate-readable-field", field=None)
    imported = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    assert imported["status"] == "pending"
    candidate = next(c for c in imported["pending"]["candidates"] if c.get("field_key") == "state/current_state")
    assert candidate["task_title"] == w.read(task)["business"]["title"]
    assert candidate["target_ref"] == w.ref(task)
    assert candidate["label"] == "当前进展" and candidate["reason"]
    assert imported["pending"]["missing_fields"] == ["field_key"]
    work = client.get(f"/v1/world-app/work-items/{imported['work_item']['item_id']}").json()["item"]
    assert world.pid["ic"] not in work["pending"]["summary"]
    assert work["pending"]["candidates"] == imported["pending"]["candidates"]
    assert work["handler"]["role"] == "current_person"
    assert imported["item"]["quote"] == body["increment"]["items"][0]["quote"]
    assert imported["item"]["field_key"] is None


@pytest.mark.parametrize("field,status", [("state/current_state", "completed"), ("new:definition/outcome", "task_prepared")])
def test_clarification_supplies_only_the_missing_position_and_continues_the_original_work_item(world, field, status):
    client, w = world.w.clients["ic"], world.w
    task = w.create("owner", "Task", "eo", {"title": "Synthetic source clarification",
        "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    selected = _select(client, task)
    body = _increment(w, task, item_id="clarify-position-" + canon.digest(field)[:12], field=None)
    held = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    path = f"/v1/world-app/sources/imports/{held['import_id']}"
    assert client.post(path + "/clarify", json={"expected_version": held["version"], "field_key": "x" * 301}).status_code == 422
    refused = client.post(path + "/clarify", json={"expected_version": held["version"], "field_key": field,
                                                   "quote": "A different invented quotation."})
    assert refused.status_code == 422
    clarified = client.post(path + "/clarify", json={"expected_version": held["version"], "field_key": field})
    assert clarified.status_code == 200, clarified.text
    actual = clarified.json()["import"]
    assert actual["import_id"] == held["import_id"] and actual["source_hash"] == held["source_hash"]
    assert actual["original_item"] == held["item"] and actual["status"] == status
    assert actual["work_item"]["item_id"] == held["work_item"]["item_id"]
    work_path = f"/v1/world-app/work-items/{held['work_item']['item_id']}"
    work = client.get(work_path).json()["item"]
    if status == "completed":
        assert work["status"] == "completed" and work["pending"] is None
        verified = client.get(work_path + "/result")
        assert verified.status_code == 200 and verified.json()["verification"]["recorded"] is True
    else:
        assert work["status"] == "prepared" and work["request"] == actual["task_request"]
        assert work.get("submission") is None
    assert client.post(path + "/clarify", json={"expected_version": held["version"], "field_key": field}).status_code == 409


@pytest.mark.parametrize("code,status,handler", [
    ("TEMPORARILY_UNAVAILABLE", 503, "maintainer"), ("FORBIDDEN", 403, "responsible_authority"),
    ("SOURCE_HISTORY_REQUIRED", 403, "current_person"),
])
def test_source_failures_retain_intent_and_name_the_real_handler(world, monkeypatch, code, status, handler):
    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    selected = _select(client, task)
    body = _increment(w, task, item_id=f"handler-{code}")

    def fail(name, _context):
        if name == "world_source_event_intent_saved":
            raise GovernedError(code, "Synthetic interrupted source processing.", status=status)

    monkeypatch.setattr(checkpoints, "checkpoint", fail)
    response = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert response.status_code == 200, response.text
    imported = response.json()["imports"][0]
    assert imported["handler"]["role"] == handler
    assert imported["status"] in {"blocked", "pending"} and response.json()["business_successes"] == 0
    assert datetime.fromisoformat(imported["item"]["occurred_at"]) == datetime.fromisoformat(body["increment"]["items"][0]["occurred_at"])
    assert imported["handler"]["next_step"]
    if handler == "responsible_authority":
        assert imported["handler"]["principal_id"] == world.pid["ic"]
    elif handler == "maintainer":
        assert imported["handler"].get("principal_id") is None
    if imported.get("work_item"):
        work = client.get(f"/v1/world-app/work-items/{imported['work_item']['item_id']}").json()["item"]
        assert work["handler"] == imported["handler"]
    if handler == "maintainer":
        assert imported["retryable"] is True
        monkeypatch.setattr(checkpoints, "checkpoint", lambda *_args: None)
        retry = client.post(f"/v1/world-app/sources/imports/{imported['import_id']}/retry",
                            json={"expected_version": imported["version"]})
        assert retry.status_code == 200, retry.text
        resumed = retry.json()["import"]
        assert resumed["status"] == "completed" and resumed["source_hash"] == imported["source_hash"]
        replay = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
        assert replay["source_receipt"] == resumed["source_receipt"]


@pytest.mark.parametrize("window", ["world_source_fact_recorded", "world_source_task_prepared", "world_source_state_committed"])
def test_interrupted_source_recovery_keeps_the_original_receipts_and_never_repeats_business_effects(world, monkeypatch, window):
    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    selected = _select(client, task)
    body = _increment(w, task, item_id=f"recover-original-{window}")

    def interrupt(name, _context):
        if name == window:
            raise GovernedError("TEMPORARILY_UNAVAILABLE", "Synthetic interrupted response.", status=503)

    monkeypatch.setattr(checkpoints, "checkpoint", interrupt)
    held = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    assert held["status"] == "blocked" and held["retryable"] is True
    path = f"/v1/world-app/sources/imports/{held['import_id']}"
    if window == "world_source_state_committed":
        assert client.get(path + "/result").json()["task_verification"]["recorded"] is True
    monkeypatch.setattr(checkpoints, "checkpoint", lambda *_args: None)
    result = client.post(path + "/retry", json={"expected_version": held["version"]})
    assert result.status_code == 200, result.text
    actual = result.json()["import"]
    assert actual["status"] == "completed" and actual["source_receipt"] == held["source_receipt"]
    if held.get("task_request"):
        assert actual["task_request"] == held["task_request"]
    events = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    replay = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    assert replay["result"]["receipt"] == actual["result"]["receipt"]
    assert client.get(f"/v1/world/objects/{task}/events").json()["events"] == events


def test_source_clarification_rechecks_selection_and_current_person(world):
    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    selected = _select(client, task)
    body = _increment(w, task, item_id="clarification-revoked", field=None)
    held = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    path = f"/v1/world-app/sources/imports/{held['import_id']}"
    assert w.clients["owner"].post(path + "/clarify", json={"expected_version": held["version"], "field_key": "state/current_state"}).status_code == 404
    client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1})
    assert client.post(path + "/clarify", json={"expected_version": held["version"], "field_key": "state/current_state"}).status_code == 403


def test_another_authorized_selection_can_reuse_the_same_fact_with_its_known_event_pointer(world):
    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    selected = _select(client, task)
    body = _increment(w, task, item_id="event-pointer-reuse", value="Synthetic stable source fact.")
    original = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    assert original["status"] == "completed"
    history = {**selected["choice"]["history"], "calendar_reference": "dialogue:another-authorized-selection"}
    another = _select(client, task, history=history)
    assert another["selection_id"] != selected["selection_id"]
    body["increment"]["items"][0]["source_event_ref"] = f"event:{original['source_receipt']['result']['event_id']}"
    events = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    reused = client.post(f"/v1/world-app/sources/{another['selection_id']}/imports", json=body)
    assert reused.status_code == 200, reused.text
    actual = reused.json()["imports"][0]
    assert actual["status"] == "completed" and actual["source_record_reused"] is True
    assert actual["source_receipt"] == original["source_receipt"]
    assert client.get(f"/v1/world/objects/{task}/events").json()["events"] == events


def test_clarifying_an_existing_dependency_finishes_the_original_pending_item_without_modifying_it(world):
    client, w, task = world.w.clients["ic"], world.w, world.made["T_assigned"]
    dependency = w.ref(world.made["T_unassigned"])
    w.act("ic", "world_relate", task, {"field": "depends_on", "refs": [dependency]})
    selected = _select(client, task)
    body = _increment(w, task, item_id="clarify-existing-dependency", field=None, value=[dependency])
    held = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    version = w.read(task)["business"]["object_version"]
    response = client.post(f"/v1/world-app/sources/imports/{held['import_id']}/clarify",
        json={"expected_version": held["version"], "field_key": "depends_on"})
    assert response.status_code == 200, response.text
    actual = response.json()["import"]
    assert actual["status"] == "completed" and actual["meaning"] == "already_present"
    assert w.read(task)["business"]["object_version"] == version
    work = client.get(f"/v1/world-app/work-items/{held['work_item']['item_id']}").json()["item"]
    assert work["status"] == "completed" and work["pending"] is None
    assert work.get("submission") is None and work["result"]["recorded"] is False


def test_a_durable_clarification_can_resume_by_id_after_the_process_stops(world, monkeypatch):
    from memory_service_runtime.governed import world_app_sources_engine as engine

    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    selected = _select(client, task)
    body = _increment(w, task, item_id="clarify-process-stopped", field=None, value="Synthetic resumed clarification.")
    held = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    path = f"/v1/world-app/sources/imports/{held['import_id']}"
    with monkeypatch.context() as patch:
        def stopped(*_args):
            raise RuntimeError("Synthetic process exited after the durable clarification.")
        patch.setattr(engine, "process_import", stopped)
        with pytest.raises(RuntimeError, match="Synthetic process exited"):
            client.post(path + "/clarify", json={"expected_version": held["version"], "field_key": "state/current_state"})
    saved = client.get(path + "/result").json()["import"]
    assert saved["status"] == "received"
    response = client.post(path + "/retry", json={"expected_version": saved["version"]})
    assert response.status_code == 200, response.text
    assert response.json()["import"]["status"] == "completed"
    assert response.json()["import"]["work_item"]["item_id"] == held["work_item"]["item_id"]


def test_source_completion_does_not_overwrite_another_clients_replacement_request(world, monkeypatch):
    from tests.test_world_app_requests_db import personal_plan_request

    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    _other_task, replacement, _confirmation = personal_plan_request(world)
    selected = _select(client, task)
    body = _increment(w, task, item_id="clarify-replaced-concurrently", field=None, value="Synthetic independent progress.")
    held = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body).json()["imports"][0]
    work_path = f"/v1/world-app/work-items/{held['work_item']['item_id']}"

    def replace(name, _context):
        if name == "world_source_state_committed":
            changed = client.post(work_path + "/request", json={"expected_version": held["work_item"]["version"], "request": replacement})
            assert changed.status_code == 200, changed.text

    monkeypatch.setattr(checkpoints, "checkpoint", replace)
    response = client.post(f"/v1/world-app/sources/imports/{held['import_id']}/clarify",
        json={"expected_version": held["version"], "field_key": "state/current_state"})
    assert response.status_code == 200, response.text
    assert response.json()["import"]["status"] == "completed"
    assert response.json()["import"]["work_item_changed"] is True
    work = client.get(work_path).json()["item"]
    assert work["status"] == "prepared" and work["request"] == replacement
    assert work.get("result") is None and work.get("submission") is None


@pytest.mark.parametrize("field,status", [("state/blockers", "pending"), ("state/current_state", "completed")])
def test_reusing_a_chat_fact_requires_the_exact_field_as_well_as_the_same_value(world, field, status):
    w, client = world.w, world.w.clients["ic"]
    task = w.create("owner", "Task", "eo", {"title": "Synthetic Chat field reuse", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    selected = _select(client, task, source={"adapter": "chat-task-handoff/0.1", "source_id": "work:report-one",
                                           "locator": "chat-proposal:progress-field"})
    body = _increment(w, task, item_id="chat-progress-field", field=field, value="The same bounded progress statement.")
    item = body["increment"]["items"][0]
    event_id = w.act("ic", "world_record_event", params={"category": "other", "subject_refs": [item["target_ref"]],
        "occurred_at": item["occurred_at"], "content": {"text": canon.canonicalize({"taskRepair": item["item_id"],
            "taskId": task, "source": {"version": item["item_version"], "quote": item["quote"]},
            "proposedChange": {"field": "当前进展", "value": item["value"]}, "classification": "fact"}).decode("utf-8")}})["event_id"]
    item["source_event_ref"] = f"event:{event_id}"
    before = client.get(f"/v1/task-writeback/tasks/{task}").json()
    events = client.get(f"/v1/world/objects/{task}/events").json()["events"]

    result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)

    assert result.status_code == 200, f"HTTP {result.status_code}"
    imported = result.json()["imports"][0]
    assert imported["status"] == status
    after = client.get(f"/v1/task-writeback/tasks/{task}").json()
    if status == "pending":
        assert imported["pending"]["code"] == "SOURCE_EVIDENCE_MISMATCH"
        assert imported["pending"]["reason"] == "semantic_conflict"
        assert imported["handler"]["principal_id"] == world.pid["ic"]
        work = client.get(f"/v1/world-app/work-items/{imported['work_item']['item_id']}").json()["item"]
        assert work["status"] == "pending" and work["pending"]["reason"] == "semantic_conflict"
        assert after["task"]["records"]["latest_state"] == before["task"]["records"]["latest_state"]
        assert client.get(f"/v1/world/objects/{task}/events").json()["events"] == events
    else:
        assert imported["source_receipt"]["result"]["event_id"] == event_id
        state = after["task"]["records"]["latest_state"]
        assert next(block["value"]["text"] for block in state["blocks"] if block["id"] == "current_state") == item["value"]
        assert next(block["value"] for block in state["blocks"] if block["id"] == "blockers") is None
        assert len(client.get(f"/v1/world/objects/{task}/events").json()["events"]) == len(events) + 1


@pytest.mark.parametrize("component_id,duplicate_label", [("step-a", True), ("step-b", True), ("step-b", False)])
def test_a_chat_display_label_must_identify_one_exact_plan_component(world, component_id, duplicate_label):
    w, client = world.w, world.w.clients["ic"]
    task = w.create("owner", "Task", "eo", {"title": "Synthetic Chat component identity", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    w.act("ic", "world_revise_object", task, {"payload": {"blocks": {"plan": {"components": [
        {"id": "step-a", "type": "plan_item", "text": "Repeated activity" if duplicate_label else "First activity",
         "attributes": {"finish_date": "2026-10-30"}},
        {"id": "step-b", "type": "plan_item", "text": "Repeated activity", "attributes": {"finish_date": "2026-10-30"}},
    ]}}}})
    selected = _select(client, task, source={"adapter": "chat-task-handoff/0.1", "source_id": "work:report-one",
                                           "locator": "chat-proposal:plan-components"})
    body = _increment(w, task, item_id=f"chat-plan-{component_id}-{duplicate_label}",
                      field=f"plan/{component_id}/finish_date", value="2026-11-01")
    item = body["increment"]["items"][0]
    event_id = w.act("ic", "world_record_event", params={"category": "other", "subject_refs": [item["target_ref"]],
        "occurred_at": item["occurred_at"], "content": {"text": canon.canonicalize({"taskRepair": item["item_id"],
            "taskId": task, "source": {"version": item["item_version"], "quote": item["quote"]},
            "proposedChange": {"field": "Repeated activity · 完成时间", "value": item["value"]},
            "classification": "fact"}).decode("utf-8")}})["event_id"]
    item["source_event_ref"] = f"event:{event_id}"
    before = w.read(task)["business"]
    events = client.get(f"/v1/world/objects/{task}/events").json()["events"]

    result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)

    assert result.status_code == 200, f"HTTP {result.status_code}"
    imported = result.json()["imports"][0]
    assert imported["status"] == ("pending" if duplicate_label else "task_prepared")
    work = client.get(f"/v1/world-app/work-items/{imported['work_item']['item_id']}").json()["item"]
    assert w.read(task)["business"] == before
    assert client.get(f"/v1/world/objects/{task}/events").json()["events"] == events
    if duplicate_label:
        assert imported["pending"]["code"] == "SOURCE_EVIDENCE_AMBIGUOUS"
        assert imported["pending"]["reason"] == "semantic_conflict"
        assert imported["handler"]["principal_id"] == world.pid["ic"]
        assert work["status"] == "pending" and work["pending"]["reason"] == "semantic_conflict"
        assert imported.get("task_request") is None
    else:
        assert imported["source_receipt"]["result"]["event_id"] == event_id
        assert work["status"] == "prepared"
        submitted = client.post(f"/v1/world-app/work-items/{work['item_id']}/submit", json={
            "expected_version": work["version"], "confirmation": _confirm(work["request"])["confirmation"]})
        assert submitted.status_code == 200, f"HTTP {submitted.status_code}"
        old = {c["id"]: c for b in before["blocks"] if b["id"] == "plan" for c in b["components"]}
        after = {c["id"]: c for b in w.read(task)["business"]["blocks"] if b["id"] == "plan" for c in b["components"]}
        assert after["step-a"]["attributes"] == old["step-a"]["attributes"]
        assert after["step-b"]["attributes"] == {**old["step-b"]["attributes"], "finish_date": "2026-11-01"}


def test_empty_increment_creates_only_an_operational_receipt_and_keeps_original_times(world):
    client, task = world.w.clients["ic"], world.made["T_assigned"]
    selected = _select(client, task)
    before = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    ready_at = datetime.now(timezone.utc).isoformat()
    body = {"selection_version": 1, "increment": {"source_id": "work:report-one", "snapshot_version": "empty-v1",
            "batch_id": "empty-batch-1", "source_ready_at": ready_at, "items": []}}
    first = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    second = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert first.status_code == second.status_code == 200
    record = first.json()["imports"][0]
    assert record["status"] == "empty" and first.json()["business_successes"] == 0
    assert second.json()["imports"][0]["import_id"] == record["import_id"]
    assert second.json()["imports"][0]["created_at"] == record["created_at"]
    assert datetime.fromisoformat(record["source_ready_at"]) == datetime.fromisoformat(ready_at)
    after = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    assert after == before


def test_revoked_or_wrong_company_source_does_not_even_store_the_received_increment(world):
    client, task = world.w.clients["ic"], world.made["T_assigned"]
    selected = _select(client, task)
    body = {"selection_version": 1, "increment": {"source_id": "work:report-one", "snapshot_version": "v1",
            "batch_id": "batch-denied", "origin_scope_id": str(uuid4()), "items": [{
                "item_id": "not-admitted", "item_version": "v1", "classification": "fact", "quote": "Necessary but not admitted excerpt."}]}}
    wrong = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert wrong.status_code == 403 and wrong.json()["error"]["code"] == "SOURCE_SCOPE_MISMATCH"
    assert client.get("/v1/world-app/sources/imports", params={"selection_id": selected["selection_id"]}).json()["items"] == []
    client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1})
    body["increment"].pop("origin_scope_id")
    revoked = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert revoked.status_code == 403 and revoked.json()["error"]["code"] == "SOURCE_AUTHORIZATION_CHANGED"
    assert client.get("/v1/world-app/sources/imports", params={"selection_id": selected["selection_id"]}).json()["items"] == []


def test_a_fact_label_does_not_approve_a_plan_field_and_the_saved_request_is_used_after_personal_decision(world):
    w, client = world.w, world.w.clients["ic"]
    task = w.create("owner", "Task", "eo", {"title": "Synthetic source plan", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    w.act("ic", "world_revise_object", task, {"payload": {"blocks": {"plan": {"components": [
        {"id": "step-zero", "type": "plan_item", "text": "A retained dependency step"}, {
        "id": "source-act", "type": "plan_item", "text": "A retained activity", "attributes": {
            "start_date": "2026-10-28", "finish_date": "2026-10-30", "executor": "Synthetic executor",
            "depends_on": ["step-zero"], "expected_output": "A retained expected output"},
        "artifacts": ["https://example.invalid/retained-material"]}]}}}})
    selected = _select(client, task)
    body = _increment(w, task, item_id="plan-source-1", field="plan/source-act/finish_date", value="2026-11-01")
    imported = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert imported.status_code == 200, f"HTTP {imported.status_code}"
    record = imported.json()["imports"][0]
    assert record["status"] == "task_prepared" and imported.json()["business_successes"] == 0
    before = next(c for b in w.read(task)["business"]["blocks"] if b["id"] == "plan" for c in b["components"] if c["id"] == "source-act")
    assert before["attributes"]["finish_date"] == "2026-10-30"
    work = client.get(f"/v1/world-app/work-items/{record['work_item']['item_id']}").json()["item"]
    assert work["status"] == "prepared" and work["request"]["digest"] == record["task_request"]["digest"]
    confirmation = _confirm(work["request"])["confirmation"]
    submitted = client.post(f"/v1/world-app/work-items/{work['item_id']}/submit", json={"expected_version": work["version"], "confirmation": confirmation})
    assert submitted.status_code == 200, f"HTTP {submitted.status_code}"
    after = next(c for b in w.read(task)["business"]["blocks"] if b["id"] == "plan" for c in b["components"] if c["id"] == "source-act")
    assert after["attributes"] == {**before["attributes"], "finish_date": "2026-11-01"}
    assert after["artifacts"] == before["artifacts"]
    observed = client.get(f"/v1/world-app/sources/imports/{record['import_id']}/result")
    assert observed.status_code == 200
    assert observed.json()["task_verification"]["recorded"] is True
    assert observed.json()["task_verification"]["readback"] == "verified"


@pytest.mark.parametrize("classification,field,value,reason", [
    ("suggestion", "state/current_state", "Maybe try another approach.", "needs_decision"),
    ("question", "state/current_state", "Should this be blocked?", "needs_decision"),
    ("unknown", "state/current_state", "Unclassified.", "needs_decision"),
    ("fact", "unknown/field", "No guessed placement.", "semantic_conflict"),
])
def test_unresolved_material_is_a_persistent_concrete_pending_item_not_a_guessed_task_change(world, classification, field, value, reason):
    w, client, task = world.w, world.w.clients["ic"], world.made["T_assigned"]
    selected = _select(client, task)
    before = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    body = _increment(w, task, item_id=f"pending-{classification}-{field.replace('/', '-')}", field=field, value=value, classification=classification)
    result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert result.status_code == 200, f"HTTP {result.status_code}"
    record = result.json()["imports"][0]
    assert record["status"] == "pending" and record["pending"]["reason"] == reason
    assert record["handler"]["principal_id"] == world.pid["ic"]
    pending = client.get(f"/v1/world-app/work-items/{record['work_item']['item_id']}").json()["item"]
    assert pending["status"] == "pending" and pending["pending"]["reason"] == reason
    assert client.get(f"/v1/world/objects/{task}/events").json()["events"] == before


@pytest.mark.parametrize("window,source_recorded", [("world_source_event_intent_saved", False), ("world_source_task_prepared", True)])
def test_revocation_between_phases_is_rechecked_inside_the_actual_business_transaction(world, monkeypatch, window, source_recorded):
    client, w = world.w.clients["ic"], world.w
    task = w.create("owner", "Task", "eo", {"title": "Synthetic revocation window", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    selected = _select(client, task)
    body = _increment(w, task, item_id=f"revoked-{window}")
    before = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    used = False

    def boundary(name, metadata=None):
        nonlocal used
        if name == window and not used:
            used = True
            response = client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1})
            assert response.status_code == 200

    monkeypatch.setattr(checkpoints, "checkpoint", boundary)
    result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert result.status_code == 200, f"HTTP {result.status_code}"
    imported = result.json()["imports"][0]
    assert imported["status"] == "pending" and imported["pending"]["code"] == "SOURCE_AUTHORIZATION_CHANGED"
    assert result.json()["business_successes"] == 0
    events = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    assert len(events) - len(before) == (1 if source_recorded else 0)
    assert w.read(task)["records"]["latest_state"] is None


def test_after_state_commit_a_new_client_recovers_original_result_without_another_write(world, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from memory_service_app.main import app

    class LostReply(Exception):
        pass

    client, w = world.w.clients["ic"], world.w
    task = w.create("owner", "Task", "eo", {"title": "Synthetic interrupted source write", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", task, {"principal_id": world.pid["ic"]})
    selected = _select(client, task)
    body = _increment(w, task, item_id="lost-source-result")
    observed = {}

    def boundary(name, metadata=None):
        if name == "world_source_state_committed":
            observed.update(metadata)
            raise LostReply()

    monkeypatch.setattr(checkpoints, "checkpoint", boundary)
    with pytest.raises(LostReply):
        client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    monkeypatch.setattr(checkpoints, "checkpoint", lambda *_args, **_kwargs: None)
    path = tmp_path / "source-client-b.token"
    _run(control.issue_credential, scope_id=world.ids["scope_id"], principal_id=world.pid["ic"], label="synthetic-source-client-b",
         expires_in_days=1, token_file=str(path))
    second = TestClient(app, headers={"Authorization": f"Bearer {path.read_text().strip()}"})
    path.unlink()
    proof = second.get(f"/v1/world-app/sources/imports/{observed['import_id']}/result")
    assert proof.status_code == 200
    assert proof.json()["task_verification"]["recorded"] is True
    assert proof.json()["task_verification"]["receipt"]["receipt_id"] == observed["receipt_id"]
    finished = second.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert finished.status_code == 200
    assert finished.json()["imports"][0]["result"]["receipt"]["receipt_id"] == observed["receipt_id"]
    events = second.get(f"/v1/world/objects/{task}/events").json()["events"]
    assert len([event for event in events if event["action"] == "world_refresh_state"]) == 1


def test_an_already_saved_important_request_cannot_write_after_source_revocation(world):
    task, selected, _body, record = _prepared_definition(world, "important-revoked")
    client = world.w.clients["ic"]
    revoked = client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1})
    assert revoked.status_code == 200
    submitted = client.post(f"/v1/world-app/work-items/{record['work_item']['item_id']}/submit", json={
        "expected_version": record["work_item"]["version"], "confirmation": _confirm(record["task_request"])["confirmation"]})
    assert submitted.status_code == 403 and submitted.json()["error"]["code"] == "SOURCE_AUTHORIZATION_CHANGED"
    assert not next(block for block in world.w.read(task)["business"]["blocks"] if block["id"] == "definition")["components"]


def test_recomputing_a_digest_cannot_upgrade_a_managed_request_baseline_under_the_old_key(world):
    task, _selected, _body, record = _prepared_definition(world, "managed-baseline")
    w, client = world.w, world.w.clients["ic"]
    w.act("ic", "world_record_event", params={"category": "other", "subject_refs": [w.ref(task)],
        "occurred_at": datetime.now(timezone.utc).isoformat(), "content": {"text": "Synthetic independent new information."}})
    request = deepcopy(record["task_request"])
    request["command"]["baseline"]["event_count"] += 1
    request["command"]["approval_digest"] = canon.digest({key: value for key, value in request["command"].items() if key != "approval_digest"})
    request["digest"] = canon.digest({key: value for key, value in request.items() if key != "digest"})
    refused = client.post("/v1/world-app/task-changes/actions", json=_confirm(request))
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "SOURCE_REQUEST_MISMATCH"
    assert not next(block for block in w.read(task)["business"]["blocks"] if block["id"] == "definition")["components"]


def test_changed_source_version_is_pending_and_blocks_old_queued_approval_without_overwriting_history(world):
    task, selected, body, record = _prepared_definition(world, "changed-material")
    client = world.w.clients["ic"]
    newer = deepcopy(body)
    newer["increment"]["snapshot_version"] = "snapshot-2"
    newer["increment"]["batch_id"] = "changed-material-batch-2"
    newer["increment"]["items"][0]["item_version"] = "v2"
    newer["increment"]["items"][0]["value"] = "A different proposal needs version reconciliation."
    result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=newer)
    assert result.status_code == 200
    newer_record = result.json()["imports"][0]
    assert newer_record["status"] == "pending" and newer_record["pending"]["code"] == "source_version_relation_unknown"
    refused = client.post(f"/v1/world-app/work-items/{record['work_item']['item_id']}/submit", json={
        "expected_version": record["work_item"]["version"], "confirmation": _confirm(record["task_request"])["confirmation"]})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "SOURCE_VERSION_UNRESOLVED"
    assert client.get(f"/v1/action-receipts/{record['source_receipt']['receipt_id']}").status_code == 200
    assert not next(block for block in world.w.read(task)["business"]["blocks"] if block["id"] == "definition")["components"]


@pytest.mark.parametrize("instance,code", [("tk", "source_instance_read_only"), ("mvp", "pending_contract_unverified")])
def test_unnegotiated_meeting_samples_and_tk_read_only_cannot_be_promoted_by_claimed_confirmation(world, instance, code):
    client, task = world.w.clients["ic"], world.made["T_assigned"]
    selected = _select(client, task, source={"adapter": "tianshu-meeting-v2.sample", "source_id": "work:report-one",
        "locator": "meeting:synthetic-42", "instance": instance})
    body = _increment(world.w, task, item_id=f"meeting-{instance}", classification="decision")
    before = client.get(f"/v1/world/objects/{task}/events").json()["events"]
    result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert result.status_code == 200
    imported = result.json()["imports"][0]
    assert imported["status"] == "pending" and imported["pending"]["code"] == code
    assert result.json()["business_successes"] == 0
    assert client.get(f"/v1/world/objects/{task}/events").json()["events"] == before

def test_mission_source_fact_records_once_without_changing_business_or_lifecycle(world):
    client, w, mission = world.w.clients["ic"], world.w, world.made["M_est"]
    before = w.read(mission)
    selected = _select_mission(client, mission)
    body = _increment(w, mission, item_id="mission-engineering-progress", field="record/progress")
    path = f"/v1/world-app/sources/{selected['selection_id']}/imports"
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    imported = response.json()["imports"][0]
    assert imported["status"] == "completed"
    assert imported["result"]["status"] == "recorded_unconfirmed_fact"
    event_id = imported["source_receipt"]["result"]["event_id"]
    after = w.read(mission)
    assert after["business"] == before["business"]
    assert after["records"]["lifecycle"] == before["records"]["lifecycle"]
    assert after["records"]["latest_state"] == before["records"]["latest_state"]
    replay = client.post(path, json=body).json()["imports"][0]
    assert replay["source_receipt"]["receipt_id"] == imported["source_receipt"]["receipt_id"]
    proof_path = f"/v1/world-app/sources/imports/{imported['import_id']}/result"
    proof = client.get(proof_path).json()
    assert proof["fact_verification"]["readback"] == "verified"
    assert proof["fact_verification"]["formality"] == "unconfirmed_fact"
    assert proof["source_record"]["event"]["event_id"] == event_id
    assert proof["current_mission"]["business"] == before["business"]
    another = _select_mission(client, mission)
    reused = client.post(f"/v1/world-app/sources/{another['selection_id']}/imports", json=body).json()["imports"][0]
    assert reused["status"] == "completed" and reused["source_record_reused"] is True
    assert reused["source_receipt"]["receipt_id"] == imported["source_receipt"]["receipt_id"]
    assert client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1}).status_code == 200
    assert client.get(proof_path).json()["source_authorization_current"] is False
    blocked = _increment(w, mission, item_id="mission-after-revoke", field="record/progress")
    assert client.post(path, json=blocked).status_code == 403


@pytest.mark.parametrize("classification,field", [("decision", "record/progress"), ("fact", "definition"), ("fact", "state/current_state")])
def test_mission_source_does_not_change_a_definition_state_or_make_a_gate_decision(world, classification, field):
    client, w, mission = world.w.clients["ic"], world.w, world.made["M_est"]
    selected = _select_mission(client, mission)
    before = w.read(mission)
    body = _increment(w, mission, item_id="mission-bounded-" + canon.digest([classification, field])[:12],
                      field=field, classification=classification)
    response = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert response.status_code == 200, response.text
    imported = response.json()["imports"][0]
    assert imported["status"] == "pending" and imported.get("source_receipt") is None
    assert w.read(mission)["business"] == before["business"]
    assert w.read(mission)["records"] == before["records"]


def test_mission_source_selection_checks_type_and_current_target_version(world):
    client, w, mission = world.w.clients["ic"], world.w, world.made["M_cand"]
    wrong = {**_choice(mission), "target_task_ids": [], "target_mission_ids": [world.made["T_prog"]]}
    assert client.post("/v1/world-app/sources/prepare", json={"choice": wrong}).status_code == 422
    selected = _select_mission(client, mission)
    body = _increment(w, mission, item_id="mission-stale-version", field="record/progress")
    body["increment"]["items"][0]["target_ref"] = f"{mission}@999"
    response = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert response.status_code == 200, response.text
    imported = response.json()["imports"][0]
    assert imported["status"] == "pending" and imported["pending"]["code"] == "target_version_changed"
    assert imported.get("source_receipt") is None


def test_mission_source_revocation_before_recording_prevents_the_actual_fact_write(world, monkeypatch):
    client, mission = world.w.clients["ic"], world.made["M_cand"]
    selected = _select_mission(client, mission)
    body = _increment(world.w, mission, item_id="mission-revocation-window", field="record/progress")
    before = client.get(f"/v1/world/objects/{mission}/events").json()["events"]

    def boundary(name, metadata=None):
        if name == "world_source_event_intent_saved":
            assert client.post(f"/v1/world-app/sources/{selected['selection_id']}/revoke", json={"expected_version": 1}).status_code == 200

    monkeypatch.setattr(checkpoints, "checkpoint", boundary)
    response = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports", json=body)
    assert response.status_code == 200, response.text
    imported = response.json()["imports"][0]
    assert imported["status"] == "pending" and imported["pending"]["code"] == "SOURCE_AUTHORIZATION_CHANGED"
    assert imported.get("source_receipt") is None
    assert client.get(f"/v1/world/objects/{mission}/events").json()["events"] == before


def test_a_person_named_target_does_not_depend_on_a_role_in_its_domain(world):
    """#55 只收紧来源服务：本人点名的目标不因本人在目标域没有指派而变成「不在选择里」，记事实仍按 scope 判权；
    刷状态照旧按域判，没有指派就停在 FORBIDDEN，不是 target_unknown。"""
    client, w, task = world.w.clients["ic"], world.w, world.made["T_prog"]
    eo, company = world.ids["domains"]["eo"], world.ids["domains"]["company"]
    selected = _select(client, task)

    def owner(sql, *args):
        with control._connect() as conn:
            control._begin(conn, world.ids["scope_id"])
            cursor = conn.execute(sql, args)
            return cursor.fetchall() if cursor.description else None

    held = owner("""SELECT assignment_id FROM gov_role_assignments WHERE scope_id=%s AND principal_id=%s
        AND domain_id=%s AND active""", world.ids["scope_id"], world.pid["ic"], eo)
    kept = owner("""INSERT INTO gov_role_assignments (scope_id,principal_id,domain_id,role) VALUES (%s,%s,%s,'IC')
        RETURNING assignment_id""", world.ids["scope_id"], world.pid["ic"], company)
    owner("UPDATE gov_role_assignments SET active=false WHERE scope_id=%s AND assignment_id = ANY(%s)",
          world.ids["scope_id"], [row["assignment_id"] for row in held])
    try:
        before = client.get(f"/v1/world/objects/{task}/events").json()["events"]
        result = client.post(f"/v1/world-app/sources/{selected['selection_id']}/imports",
                             json=_increment(w, task, item_id="person-without-domain-role"))
        assert result.status_code == 200, f"HTTP {result.status_code}"
        imported = result.json()["imports"][0]
        assert (imported["status"], imported["pending"]["code"]) == ("pending", "FORBIDDEN"), imported
        assert len(client.get(f"/v1/world/objects/{task}/events").json()["events"]) == len(before) + 1
    finally:
        owner("UPDATE gov_role_assignments SET active=true WHERE scope_id=%s AND assignment_id = ANY(%s)",
              world.ids["scope_id"], [row["assignment_id"] for row in held])
        owner("UPDATE gov_role_assignments SET active=false WHERE scope_id=%s AND assignment_id=%s",
              world.ids["scope_id"], kept[0]["assignment_id"])

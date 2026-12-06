"""Bounded service control-plane configuration and generic-route denials on the isolated app role."""
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest

from tests.test_task_writeback_db import world, seeded_world  # noqa: F401
from tests.test_world_v03_lifecycle_db import _run
from memory_service_runtime.governed import control, db, world_source_services as bounded
from memory_service_runtime.governed.errors import GovernedError


pytestmark = [pytest.mark.db, pytest.mark.owner]


def _token(w, who):
    return w.clients[who].headers["Authorization"].removeprefix("Bearer ")


def _choice(**targets):
    return {"source": {"adapter": "work-increment/0.1", "source_id": "synthetic-nexus-meeting", "locator": "meeting:synthetic-nexus"},
        "version_scope": "selected_snapshot", "selected_snapshot": "minutes-v1", "audience": "current_scope_members",
        "read_evidence": {"kind": "provider_grant", "reference": "test:source-read"},
        "transfer_evidence": {"kind": "source_owner_approval", "reference": "test:source-transfer"}, "target_task_ids": [], **targets}


def _configure(world, tmp_path, **changes):
    w, task = world.w, world.made["T_prog"]
    with db.transaction(_token(w, "ceo")) as (conn, ctx):
        current = conn.execute("SELECT version FROM gov_world_source_services WHERE scope_id=%s AND principal_id=%s ORDER BY version DESC LIMIT 1",
                               (ctx.scope_id, world.pid["agent"])).fetchone()
    path = tmp_path / "choice.json"
    path.write_text(json.dumps(changes.pop("choice", _choice(target_task_ids=[task]))))
    configured = _run(control.configure_source_service, scope_id=world.ids["scope_id"], principal_id=world.pid["agent"],
        expected_version=current["version"] if current else 0, choice_json=str(path),
        valid_until=changes.pop("valid_until", (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()),
        reviewer_id=world.pid["dri"], maintainer_id=world.pid["owner"], **changes)
    w.clients["agent"].headers["If-World-Source-Selection"] = f"{configured['selection_id']}@{configured['selection_version']}"
    return configured


def _fact(w, task, key):
    return {**w.body("world_record_event", params={"category": "meeting", "subject_refs": [w.ref(task)],
        "occurred_at": datetime.now(timezone.utc).isoformat(), "content": {"text": "Synthetic new service fact."},
        "declaration": {"scene": w.ref(task), "trigger": "Synthetic source service", "human_acceptance": {"required": False}}}), "idempotency_key": key}


def test_configuration_is_atomic_audited_agent_owned_and_does_not_grant_generic_writes(world, tmp_path):
    w, task, client = world.w, world.made["T_prog"], world.w.clients["agent"]
    grant = _configure(world, tmp_path)
    with db.transaction(_token(w, "agent")) as (conn, ctx):
        assert ctx.source_service["version"] == grant["version"]
        assert ctx.source_service["currently_valid"] is True
        selection = conn.execute("SELECT principal_id,payload FROM gov_world_app_source_selections WHERE scope_id=%s AND selection_id=%s",
                                 (ctx.scope_id, grant["selection_id"])).fetchone()
        assert str(selection["principal_id"]) == world.pid["agent"]
        assert selection["payload"]["authorization_basis"] == "control_plane_approved_service"
        assert conn.execute("SELECT has_table_privilege(current_user,'gov_world_source_services','INSERT') AS allowed").fetchone()["allowed"] is False
        audit = conn.execute("SELECT event_type FROM gov_protocol_control_events WHERE scope_id=%s AND event_id=%s",
                             (ctx.scope_id, grant["event_id"])).fetchone()
        assert audit["event_type"] == "source_service.configured"
    # Company-wide reads remain available, including a Task not selected for writes.
    assert client.get(f"/v1/world/objects/{world.made['T_assigned']}").status_code == 200
    command = _fact(w, task, "synthetic-service-generic-write")
    for endpoint in ("/v1/actions/prepare", "/v1/actions"):
        result = client.post(endpoint, json=command)
        assert (result.status_code, result.json()["error"]["code"]) == (403, "SOURCE_SERVICE_RESTRICTED")
    with bounded.service_operation(_token(w, "agent")):
        with db.transaction(_token(w, "agent")) as (conn, ctx):
            bounded.require_service(conn, ctx, write=True)


def test_disabled_service_remains_restricted_and_an_inflight_binding_is_not_reused(world, tmp_path):
    w, client = world.w, world.w.clients["agent"]
    grant = _configure(world, tmp_path)
    with bounded.service_operation(_token(w, "agent")):
        disabled = _run(control.disable_source_service, scope_id=world.ids["scope_id"], principal_id=world.pid["agent"],
                        expected_version=grant["version"])
        with db.transaction(_token(w, "agent")) as (_conn, ctx):
            assert ctx.source_service["version"] == disabled["version"]
            assert not ctx.source_service["currently_valid"]
            with pytest.raises(GovernedError) as refused:
                db.require_write(ctx)
            assert refused.value.code == "SOURCE_SERVICE_RESTRICTED"
    assert client.get(f"/v1/world/objects/{world.made['T_assigned']}").status_code == 200
    answer = client.post("/v1/actions", json=_fact(w, world.made["T_prog"], "synthetic-disabled-service-write"))
    assert (answer.status_code, answer.json()["error"]["code"]) == (403, "SOURCE_SERVICE_RESTRICTED")


def test_invalid_expiry_does_not_leave_a_source_selection_or_binding(world, tmp_path):
    with db.transaction(_token(world.w, "ceo")) as (conn, ctx):
        before = conn.execute("SELECT count(*) AS n FROM gov_world_app_source_selections WHERE scope_id=%s AND principal_id=%s",
                              (ctx.scope_id, world.pid["agent"])).fetchone()["n"]
    with pytest.raises(control.ControlError) as refused:
        _configure(world, tmp_path, valid_until=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    assert refused.value.code == "INVALID_REQUEST"
    with db.transaction(_token(world.w, "ceo")) as (conn, ctx):
        after = conn.execute("SELECT count(*) AS n FROM gov_world_app_source_selections WHERE scope_id=%s AND principal_id=%s",
                             (ctx.scope_id, world.pid["agent"])).fetchone()["n"]
    assert before == after


def test_renewal_reuses_the_source_choice_and_a_changed_choice_revokes_the_old_permission(world, tmp_path):
    first = _configure(world, tmp_path)
    renewed = _configure(world, tmp_path)
    assert renewed["version"] == first["version"] + 1
    assert renewed["selection_id"] == first["selection_id"]
    choice = json.loads((tmp_path / "choice.json").read_text())
    choice["target_task_ids"] = [world.made["T_assigned"]]
    changed = _configure(world, tmp_path, choice=choice)
    assert changed["selection_id"] != first["selection_id"]
    with db.transaction(_token(world.w, "agent")) as (conn, ctx):
        old = conn.execute("""SELECT status FROM gov_world_app_source_selections
            WHERE scope_id=%s AND principal_id=%s AND selection_id=%s ORDER BY version DESC LIMIT 1""",
            (ctx.scope_id, ctx.principal_id, first["selection_id"])).fetchone()
    assert old["status"] == "revoked"


def _increment(world, grant, task, item_id, value="Synthetic Nexus interface check passed."):
    moment = datetime.now(timezone.utc).isoformat()
    return {"selection_version": grant["selection_version"], "increment": {
        "source_id": "synthetic-nexus-meeting", "snapshot_version": "minutes-v1", "batch_id": f"batch:{item_id}",
        "source_ready_at": moment, "items": [{"item_id": item_id, "item_version": "v1", "classification": "fact",
            "target_ref": world.w.ref(task), "field_key": "state/current_state", "value": value,
            "quote": "The interface check passed; business completion has not been confirmed.", "occurred_at": moment,
            "locator": "meeting:synthetic-nexus#conclusion-one", "links": []}]}}


def _service_import(world, grant, task, item_id, value="Synthetic Nexus interface check passed."):
    answer = world.w.clients["agent"].post("/v1/world-service/sources/imports", json=_increment(world, grant, task, item_id, value))
    assert answer.status_code == 200, answer.text
    return answer.json()["imports"][0]


def test_bounded_meeting_fact_reaches_task_state_and_reuses_the_original_receipts(world, tmp_path):
    w, task, client = world.w, world.made["T_prog"], world.w.clients["agent"]
    grant = _configure(world, tmp_path)
    before = w.read(task)
    body = _increment(world, grant, task, "service-field-placement")
    answer = client.post("/v1/world-service/sources/imports", json=body)
    assert answer.status_code == 200, answer.text
    imported = answer.json()["imports"][0]
    assert imported["status"] == "completed", imported
    assert imported["result"]["readback"] == "verified"
    assert imported["source_receipt"]["actor_id"] == imported["result"]["receipt"]["actor_id"] == world.pid["agent"]
    read = client.get(f"/v1/world-service/sources/imports/{imported['import_id']}/result")
    assert read.status_code == 200, read.text
    observed = read.json()
    assert observed["source_record"]["event"]["category"] == "meeting"
    assert observed["task_verification"]["readback"] == "verified"
    assert observed["source_record"]["event"]["principal"]["principal_type"] == "agent"
    after = w.read(task)
    assert after["records"]["lifecycle"] == before["records"]["lifecycle"]
    blocks = {b["id"]: b["value"] for b in after["records"]["latest_state"]["blocks"]}
    assert "Synthetic Nexus interface check passed." in blocks["current_state"]["text"]
    if before["records"]["latest_state"]:
        old = {b["id"]: b["value"] for b in before["records"]["latest_state"]["blocks"]}
        for key, value in old.items():
            if key != "current_state":
                assert blocks[key] == value
    again = client.post("/v1/world-service/sources/imports", json=body)
    assert again.status_code == 200, again.text
    replayed = again.json()["imports"][0]
    assert replayed["import_id"] == imported["import_id"]
    assert replayed["source_receipt"]["receipt_id"] == imported["source_receipt"]["receipt_id"]
    assert replayed["result"]["receipt"]["receipt_id"] == imported["result"]["receipt"]["receipt_id"]
    # Even the exact valid state command cannot be replayed through a general write route.
    refused = client.post("/v1/task-writeback/actions", json=imported["task_request"]["command"])
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "SOURCE_SERVICE_RESTRICTED")


def test_a_domain_choice_covers_a_task_created_after_it_and_no_task_outside_the_domain(world, tmp_path):
    """#22：按域授权在提交时按目标此刻所在的域判，选择之后新建的 Task 自动算进；别的域的不算，动作照旧只有记事实和刷新状态。"""
    w, eo = world.w, world.ids["domains"]["eo"]
    grant = _configure(world, tmp_path, choice=_choice(target_domain_ids=[eo]))
    with db.transaction(_token(w, "agent")) as (conn, ctx):
        stored = conn.execute("SELECT payload FROM gov_world_app_source_selections WHERE scope_id=%s AND selection_id=%s",
                              (ctx.scope_id, grant["selection_id"])).fetchone()["payload"]["choice"]
    assert (stored["target_task_ids"], stored["target_domain_ids"]) == ([], [eo])
    created = w.act("owner", "world_create_object", params={"domain_id": eo, "object_type": "Task",
        "payload": {"blocks": {}, "title": "合成 Task（按域授权之后新建）", "parent_ref": w.ref(world.made["M_est"])}})
    imported = _service_import(world, grant, created["object_id"], "service-domain-new-task", "Synthetic domain-wide progress.")
    assert imported["status"] == "completed", imported
    assert imported["result"]["receipt"]["actor_id"] == world.pid["agent"]
    blocks = {b["id"]: b["value"] for b in w.read(created["object_id"])["records"]["latest_state"]["blocks"]}
    assert "Synthetic domain-wide progress." in blocks["current_state"]["text"]
    command = _fact(w, created["object_id"], "synthetic-domain-service-generic-write")
    refused = w.clients["agent"].post("/v1/actions", json=command)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "SOURCE_SERVICE_RESTRICTED")

    other = _configure(world, tmp_path, choice=_choice(target_domain_ids=[world.ids["domains"]["company"]]))
    outside = _service_import(world, other, world.made["T_prog"], "service-domain-outside")
    assert (outside["status"], outside["pending"]["code"]) == ("pending", "target_unknown"), outside


def _event_ids(world, object_id):
    response = world.w.clients["ceo"].get(f"/v1/world/objects/{object_id}/events")
    assert response.status_code == 200, response.text
    return {event["event_id"] for event in response.json()["events"]}


def test_a_domain_choice_does_not_cover_other_object_types_in_the_domain(world, tmp_path):
    w, goal = world.w, world.made["P1"]
    with db.transaction(_token(w, "ceo")) as (conn, ctx):
        domain = str(conn.execute("SELECT domain_id FROM gov_objects WHERE scope_id=%s AND object_id=%s",
                                  (ctx.scope_id, goal)).fetchone()["domain_id"])
    grant = _configure(world, tmp_path, choice=_choice(target_domain_ids=[domain]))
    imported = _service_import(world, grant, goal, "service-domain-other-type")
    assert (imported["status"], imported["pending"]["code"]) == ("pending", "target_unknown"), imported


def test_configuration_names_only_domains_of_this_company(world, tmp_path):
    with pytest.raises(control.ControlError) as refused:
        _configure(world, tmp_path, choice=_choice(target_domain_ids=[str(uuid4())]))
    assert refused.value.code == "INVALID_REQUEST"


@pytest.mark.parametrize("by", ["domain", "named"])
def test_a_service_that_lost_its_role_in_the_domain_cannot_write_there(world, tmp_path, by):
    """P7：来源选择不放大服务主体自己的权限。服务在域里的角色被撤（别处还有角色，凭证照样认）后，域里的对象不再算选中，
    按域选的和点名选的一样（#55）：状态不刷，会议事实也不记（记事实本身按 scope 判权，挡在来源选择这一层）。"""
    eo, company = world.ids["domains"]["eo"], world.ids["domains"]["company"]
    targets = {"target_domain_ids": [eo]} if by == "domain" else {"target_task_ids": [world.made["T_prog"]]}
    grant = _configure(world, tmp_path, choice=_choice(**targets))

    def owner(sql, *args):
        with control._connect() as conn:
            control._begin(conn, world.ids["scope_id"])
            cursor = conn.execute(sql, args)
            return cursor.fetchall() if cursor.description else None

    held = owner("""SELECT assignment_id FROM gov_role_assignments WHERE scope_id=%s AND principal_id=%s
        AND domain_id=%s AND active""", world.ids["scope_id"], world.pid["agent"], eo)
    kept = owner("""INSERT INTO gov_role_assignments (scope_id,principal_id,domain_id,role) VALUES (%s,%s,%s,'AGENT')
        RETURNING assignment_id""", world.ids["scope_id"], world.pid["agent"], company)
    owner("UPDATE gov_role_assignments SET active=false WHERE scope_id=%s AND assignment_id = ANY(%s)",
          world.ids["scope_id"], [row["assignment_id"] for row in held])
    try:
        before = world.w.read(world.made["T_prog"])["records"]["latest_state"]
        events = _event_ids(world, world.made["T_prog"])
        imported = _service_import(world, grant, world.made["T_prog"], "service-domain-after-revocation", "Synthetic write after revocation.")
        assert _event_ids(world, world.made["T_prog"]) == events
        assert world.w.read(world.made["T_prog"])["records"]["latest_state"] == before
        assert (imported["status"], imported["pending"]["code"]) == ("pending", "target_unknown"), imported
        assert "target_ref" in imported["pending"]["missing_fields"]
        assert not [c for c in imported["pending"]["candidates"] if world.made["T_prog"] in c["target_ref"]]
    finally:
        owner("UPDATE gov_role_assignments SET active=true WHERE scope_id=%s AND assignment_id = ANY(%s)",
              world.ids["scope_id"], [row["assignment_id"] for row in held])
        owner("UPDATE gov_role_assignments SET active=false WHERE scope_id=%s AND assignment_id=%s",
              world.ids["scope_id"], kept[0]["assignment_id"])


def test_a_domain_policy_without_the_service_role_stops_its_meeting_facts(world, tmp_path):
    """#56：服务能记什么按目标所在域此刻的激活策略判。域策略不再给 AGENT 记事实，点名选中的 Task 也记不进，角色不写在代码里。"""
    eo, task = world.ids["domains"]["eo"], world.made["T_prog"]
    grant = _configure(world, tmp_path)
    with control._connect() as conn:
        control._begin(conn, world.ids["scope_id"])
        current = conn.execute("""SELECT content FROM gov_activation_policies WHERE scope_id=%s AND domain_id=%s
            ORDER BY policy_seq DESC LIMIT 1""", (world.ids["scope_id"], eo)).fetchone()["content"]

    def install(content):
        path = tmp_path / "activation.json"
        path.write_text(json.dumps(content))
        _run(control.install_activation_policy, scope_id=world.ids["scope_id"], domain_id=eo, content_json=str(path))

    roles = current["action_roles"]
    install({**current, "action_roles": {**roles, "world_record_event": [r for r in roles["world_record_event"] if r != "AGENT"]}})
    try:
        events = _event_ids(world, task)
        imported = _service_import(world, grant, task, "service-policy-without-agent", "Synthetic write without the policy role.")
        assert _event_ids(world, task) == events
        assert (imported["status"], imported["pending"]["code"]) == ("pending", "FORBIDDEN"), imported
    finally:
        install(current)

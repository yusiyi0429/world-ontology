from datetime import datetime, timezone

import pytest

from tests.test_task_writeback_db import world, seeded_world  # noqa: F401


pytestmark = [pytest.mark.db, pytest.mark.owner]


@pytest.fixture(scope="module", autouse=True)
def company_context_router():
    from memory_service_app.main import app
    from memory_service_runtime.governed.world_company_context_routes import router

    original = list(app.router.routes)
    if not any(getattr(route, "path", None) == "/v1/world/company-context" for route in original):
        app.include_router(router)
    yield
    app.router.routes[:] = original
    app.openapi_schema = None


def test_http_company_materials_include_other_peoples_dependency_and_report_actual_sources(world):
    w = world.w
    interface = w.create("owner", "Task", "eo", {"title": "Synthetic cross-person API", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    rollout = w.create("owner", "Task", "eo", {"title": "Synthetic dependent rollout", "parent_ref": w.ref(world.made["M_est"])})["object_id"]
    w.act("owner", "world_assign", interface, {"principal_id": world.pid["owner"]})
    w.act("owner", "world_assign", rollout, {"principal_id": world.pid["ic"]})
    w.act("owner", "world_relate", rollout, {"field": "depends_on", "refs": [w.ref(interface)]})
    occurred = datetime.now(timezone.utc).isoformat()
    event = w.act("agent", "world_record_event", params={"category": "meeting", "subject_refs": [w.ref(interface), w.ref(rollout)],
        "occurred_at": occurred, "content": {"text": "Synthetic: rollout waits for the other person's schema decision."},
        "declaration": {"scene": w.ref(interface), "trigger": "Synthetic company-context case", "human_acceptance": {"required": False}}})
    w.act("agent", "world_refresh_state", params={"payload": {
        "subject_ref": w.ref(interface), "title": "Synthetic schema wait", "payload_type": "execution_state", "as_of": occurred,
        "source_event_refs": [f"event:{event['event_id']}"], "blocks": {"blockers": {"text": "Schema decision pending."}}},
        "declaration": {"scene": w.ref(interface), "trigger": "Synthetic company-context case", "human_acceptance": {"required": False}}})
    with world.session() as (conn, ctx):
        before = conn.execute("SELECT count(*) AS n FROM gov_action_receipts WHERE scope_id=%s", (ctx.scope_id,)).fetchone()["n"]
    response = w.clients["agent"].post("/v1/world/company-context", json={
        "question": "Why is the dependent rollout blocked and who can help?", "object_limit": 100, "max_chars": 200000})
    assert response.status_code == 200, response.text
    result = response.json()
    text = result["context_pack"]["markdown"]
    assert "Synthetic cross-person API" in text and "Synthetic dependent rollout" in text
    assert "Synthetic IC" in text and "Synthetic Mission Owner" in text
    assert "depends_on" in text and "Schema decision pending." in text
    assert f"event:{event['event_id']}" in text and occurred[:19] in text
    assert world.extra["company"] in text  # Company domain is read along with the E&O execution work.
    assert result["scope"]["scope_id"] == world.ids["scope_id"]
    assert response.headers["cache-control"] == "no-store"
    with world.session() as (conn, ctx):
        after = conn.execute("SELECT count(*) AS n FROM gov_action_receipts WHERE scope_id=%s", (ctx.scope_id,)).fetchone()["n"]
    assert after == before


def test_http_paging_does_not_present_a_window_as_a_complete_company(world):
    client = world.w.clients["agent"]
    body = {"question": "What work is blocked?", "object_limit": 1}
    first = client.post("/v1/world/company-context", json=body)
    assert first.status_code == 200, first.text
    first = first.json()
    assert first["retrieval"]["inventory_complete"] is False
    cursor = first["retrieval"]["next_cursor"]
    assert cursor
    second = client.post("/v1/world/company-context", json={**body, "cursor": cursor})
    assert second.status_code == 200, second.text
    assert second.json()["retrieval"]["inventory_complete"] is False
    changed_question = client.post("/v1/world/company-context", json={**body, "question": "Different query", "cursor": cursor})
    assert changed_question.status_code == 422
    unknown = client.post("/v1/world/company-context?company_id=other", json=body)
    assert unknown.status_code == 422


def test_http_ranks_the_matching_object_and_what_depends_on_it_before_the_rest(world):
    w = world.w
    parent = w.ref(world.made["M_est"])
    for index in range(3):
        w.create("owner", "Task", "eo", {"title": f"Synthetic unrelated chore {index}", "parent_ref": parent})
    match = w.create("owner", "Task", "eo", {"title": "Synthetic zephyr ledger reconciliation", "parent_ref": parent,
        "blocks": {"definition": {"text": "Reconcile the zephyr ledger before the quarterly close."}}})["object_id"]
    neighbour = w.create("owner", "Task", "eo", {"title": "Synthetic follow-up", "parent_ref": parent})["object_id"]
    w.act("owner", "world_relate", neighbour, {"field": "depends_on", "refs": [w.ref(match)]})
    response = w.clients["agent"].post("/v1/world/company-context", json={
        "question": "zephyr ledger reconciliation", "object_limit": 3, "max_chars": 200000})
    assert response.status_code == 200, response.text
    result = response.json()
    ranked = [item["object_id"] for item in result["context_pack"]["materials"]]
    # 建在最后的对象排进了第一页；与它相连的是 depends_on 它的 Task 和它的上级（parent_ref），排在其余对象前
    assert ranked[0] == match and set(ranked[1:]) == {neighbour, world.made["M_est"]}
    assert result["retrieval"]["next_cursor"]

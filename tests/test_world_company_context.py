import base64
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

from pydantic import ValidationError
import pytest

from memory_service_runtime.governed import world_company_context as context
from memory_service_runtime.governed.errors import GovernedError


def _object(title, person, domain, *, text="A recorded progress fact."):
    object_id, person_id = str(uuid4()), str(uuid4())
    ref = f"{object_id}@1"
    header = {"object_id": object_id, "object_type": "Task", "domain_id": domain,
              "version": 1, "contract_version": "world/0.3"}
    view = {"business": {"object_id": object_id, "object_type": "Task", "version": 1, "revision_id": str(uuid4()), "title": title,
                        "formal": {"lifecycle_status": "draft", "effective_revision_id": None},
                        "relations": [], "referenced_by": [], "blocks": [
                            {"ref": f"{ref}#definition", "kind": "definition", "class": "formal", "text": text,
                             "empty": False, "value": {"text": text}}]},
            "identity": {"responsible": {"principals": [{"principal_id": person_id, "display_name": person}]}},
            "records": {"lifecycle": {"status": "in_progress"}, "latest_state": None, "open_issues": []}}
    return header, view


@pytest.fixture
def company(monkeypatch):
    ctx = SimpleNamespace(scope_id=str(uuid4()), tenant_id="synthetic-company", company_id=str(uuid4()), principal_id=str(uuid4()))
    a, av = _object("Deploy client", "Alice", str(uuid4()), text="Client rollout depends on the separate API deliverable.")
    b, bv = _object("API interface", "Bob", str(uuid4()), text="Interface implementation is waiting for a schema decision.")
    av["business"]["relations"] = [{"field": "depends_on", "value": [{"object_id": b["object_id"], "ref": f"{b['object_id']}@1"}]}]
    bv["business"]["referenced_by"] = [{"field": "depends_on", "source": {"object_id": a["object_id"], "ref": f"{a['object_id']}@1"}}]
    event_id = str(uuid4())
    bv["records"]["latest_state"] = {"object_id": str(uuid4()), "as_of": "2026-11-01T02:00:00Z",
                                           "blocks": [{"id": "blockers", "value": {"text": "Schema decision pending."}}]}
    event = {"event_id": event_id, "action": "world_record_event", "occurred_at": "2026-11-01T01:00:00Z",
             "recorded_at": "2026-11-01T01:05:00Z", "content": {"text": "Bob reported that the schema decision is pending."},
             "corrected_by": [], "withdrawn_by": []}
    views = {a["object_id"]: av, b["object_id"]: bv}
    listed = []

    def ranked_objects(conn, actual_ctx, question, limit, offset, reading=None):
        assert actual_ctx is ctx
        listed.append((limit, offset))
        return {"items": [a, b], "next_offset": None}

    monkeypatch.setattr(context.world_v03_list, "ranked_objects", ranked_objects)
    monkeypatch.setattr(context.readers, "read_object", lambda conn, actual_ctx, oid: views[oid])
    monkeypatch.setattr(context, "_events", lambda conn, actual_ctx, oid, since, until, limit: ([event] if oid == b["object_id"] else [], False))
    return SimpleNamespace(ctx=ctx, a=a, b=b, av=av, bv=bv, views=views, listed=listed, event_id=event_id)


def test_cross_person_dependency_evidence_enters_the_model_materials(company):
    result = context.build(None, company.ctx, context.CompanyContextRequest(question="Why is Alice's rollout blocked?"))
    model_materials = result["context_pack"]["markdown"]
    assert "Alice" in model_materials and "Bob" in model_materials
    assert company.a["domain_id"] in model_materials and company.b["domain_id"] in model_materials
    assert "depends_on" in model_materials and "Schema decision pending" in model_materials
    assert f"event:{company.event_id}" in model_materials and "2026-11-01T01:00:00Z" in model_materials
    assert f"{company.b['object_id']}@1#definition" in model_materials
    assert "未经确认" in model_materials and "原因推断、冲突和未知须标明" in model_materials
    assert result["scope"]["scope_id"] == company.ctx.scope_id
    assert result["retrieval"]["inventory_complete"] is True
    assert company.listed == [(50, 0)]
    assert result["retrieval"]["external_materials"] == "not_read_by_this_endpoint"


def test_budget_omissions_remain_visible_and_do_not_claim_complete_materials(company):
    company.bv["business"]["blocks"][0]["value"]["text"] = "oversize " * 1000
    result = context.build(None, company.ctx, context.CompanyContextRequest(question="API", max_chars=4000))
    assert result["context_pack"]["chars"] <= 4000
    gap = next(gap for gap in result["gaps"] if gap["reason"] == "character_budget")
    assert f"{company.b['object_id']}@1" in gap["omitted_refs"]
    assert gap["retrieve"] == "world_get_context"
    assert result["retrieval"]["inventory_complete"] is True
    assert result["retrieval"]["page_materials_complete"] is False


def _rekeyed(cursor, key):
    body = json.loads(base64.urlsafe_b64decode(cursor))
    return base64.urlsafe_b64encode(json.dumps({**body, "k": key}).encode()).decode()


def test_continuations_bind_question_company_and_person_and_keep_partial_coverage(company, monkeypatch):
    def paged(conn, ctx, question, limit, offset, reading=None):
        if offset == 0:
            return {"items": [company.a], "next_offset": 1}
        assert offset == 1
        return {"items": [company.b], "next_offset": None}

    monkeypatch.setattr(context.world_v03_list, "ranked_objects", paged)
    first = context.build(None, company.ctx, context.CompanyContextRequest(question="API", object_limit=1))
    cursor = first["retrieval"]["next_cursor"]
    assert cursor and first["retrieval"]["inventory_complete"] is False
    second = context.build(None, company.ctx, context.CompanyContextRequest(question="API", object_limit=1, cursor=cursor))
    assert second["retrieval"]["next_cursor"] is None
    assert second["retrieval"]["inventory_complete"] is False
    assert any(gap["reason"] == "company_page_only" for gap in second["gaps"])
    for field in ("scope_id", "principal_id"):
        changed = deepcopy(company.ctx)
        setattr(changed, field, str(uuid4()))
        with pytest.raises(GovernedError):
            context.build(None, changed, context.CompanyContextRequest(question="API", object_limit=1, cursor=cursor))
    with pytest.raises(GovernedError):
        context.build(None, company.ctx, context.CompanyContextRequest(question="another question", object_limit=1, cursor=cursor))
    for key in (["opaque-world-object-cursor"], [0], [True]):  # 改 offset 之前签出的游标（字符串）、不是正整数的都无效
        with pytest.raises(GovernedError) as refused:
            context.build(None, company.ctx, context.CompanyContextRequest(
                question="API", object_limit=1, cursor=_rekeyed(cursor, key)))
        assert refused.value.status == 422
    long_question = "跨人" * 1000
    long_page = context.build(None, company.ctx, context.CompanyContextRequest(question=long_question, object_limit=1))
    long_cursor = long_page["retrieval"]["next_cursor"]
    assert len(long_cursor) <= 4096
    assert context.build(None, company.ctx, context.CompanyContextRequest(
        question=long_question, object_limit=1, cursor=long_cursor))["retrieval"]["next_cursor"] is None
def test_missing_state_and_truncated_history_are_unknown_not_no_work(company, monkeypatch):
    monkeypatch.setattr(context, "_events", lambda *args: ([], True))
    result = context.build(None, company.ctx, context.CompanyContextRequest(question="progress"))
    assert any(gap == {"ref": f"{company.a['object_id']}@1", "reason": "no_recorded_state"} for gap in result["gaps"])
    assert any(gap["reason"] == "event_limit" and gap["retrieve"] == "world_get_events" for gap in result["gaps"])
    assert result["retrieval"]["page_materials_complete"] is False
    assert "缺口不等于没有工作" in result["context_pack"]["markdown"]


@pytest.mark.parametrize("patch", [{"question": "  "}, {"object_limit": 101}, {"max_events_per_object": 0}, {"scope_id": str(uuid4())}])
def test_public_input_rejects_invalid_or_caller_selected_company(patch):
    with pytest.raises(ValidationError):
        context.CompanyContextRequest.model_validate({"question": "API progress", **patch})

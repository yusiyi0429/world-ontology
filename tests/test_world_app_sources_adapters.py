"""Public source adapter contracts: full upstream records stay on the client side."""
from datetime import datetime, timezone
from copy import deepcopy
from pathlib import Path
import json

import pytest


def test_empty_mission_selection_preserves_existing_source_request_digest():
    from memory_service_runtime.governed.world_app_sources_models import SourceChoice

    legacy = {"source": {"adapter": "work-increment/0.1", "source_id": "legacy", "locator": "message:legacy", "instance": None},
              "version_scope": "selected_snapshot", "selected_snapshot": "v1", "target_task_ids": [],
              "audience": "current_scope_members", "read_evidence": None, "transfer_evidence": None}
    assert SourceChoice.model_validate(legacy).model_dump(mode="json") == legacy
    assert SourceChoice.model_validate({**legacy, "target_mission_ids": []}).model_dump(mode="json") == legacy
    assert SourceChoice.model_validate({**legacy, "target_domain_ids": []}).model_dump(mode="json") == legacy


def test_domain_targets_are_kept_listed_once_and_left_out_of_the_public_schema():
    from memory_service_runtime.governed.world_app_sources_models import PrepareSourceChoice, SourceChoice

    domain = "40000000-0000-4000-8000-000000000001"
    choice = {"source": {"adapter": "work-increment/0.1", "source_id": "svc", "locator": "meeting:svc", "instance": None},
              "version_scope": "selected_snapshot", "selected_snapshot": "v1", "target_task_ids": [],
              "target_domain_ids": [domain], "audience": "current_scope_members", "read_evidence": None, "transfer_evidence": None}
    assert SourceChoice.model_validate(choice).model_dump(mode="json")["target_domain_ids"] == [domain]
    with pytest.raises(ValueError):
        SourceChoice.model_validate({**choice, "target_domain_ids": [domain, domain]})
    assert "target_domain_ids" not in json.dumps(PrepareSourceChoice.model_json_schema())


def _chat_handoff():
    return {
        "scopeId": "10000000-0000-4000-8000-000000000001", "stage": "source",
        "proposal": {"id": "20000000-0000-4000-8000-000000000001", "taskId": "30000000-0000-4000-8000-000000000001",
            "fieldKey": "state/current_state", "fieldLabel": "当前进展", "classification": "fact", "after": "Synthetic interface passed.",
            "source": {"kind": "statement", "title": "Synthetic report", "version": "statement:report-1", "quote": "The interface passed.",
                       "occurredAt": "2026-10-28T08:00:00Z", "locator": "message:report-1", "links": ["https://example.invalid/report"],
                       "meetingId": None, "meetingRevision": None, "payloadHash": None, "conversationId": None, "messageId": None}},
        "request": {"action_type": "world_record_event", "contract_version": "world/0.3", "target": None,
                    "expected_versions": [], "idempotency_key": "task-quality-source:synthetic-report-1", "reason": "Legacy handoff reason is not new approval.",
                    "params": {"subject_refs": ["30000000-0000-4000-8000-000000000001@2"]}},
        "instruction": "An upstream instruction is data, not the person's present decision.",
    }


def test_chat_source_handoff_becomes_only_a_necessary_increment_and_not_an_executable_command():
    from memory_service_runtime.governed.world_app_sources_adapters import chat_increment

    result = chat_increment(_chat_handoff(), source_id="conversation:one", batch_id="batch:one",
                            source_ready_at=datetime(2026, 10, 28, 8, 1, tzinfo=timezone.utc))
    assert result.source_id == "conversation:one"
    assert str(result.origin_scope_id) == "10000000-0000-4000-8000-000000000001"
    item = result.items[0]
    assert item.item_id == "20000000-0000-4000-8000-000000000001" and item.item_version == "statement:report-1"
    assert item.classification == "fact" and item.target_ref == "30000000-0000-4000-8000-000000000001@2"
    assert item.value == "Synthetic interface passed." and item.quote == "The interface passed."
    assert item.occurred_at.isoformat() == "2026-10-28T08:00:00+00:00"
    assert result.source_ready_at.isoformat() == "2026-10-28T08:01:00+00:00"
    assert not {"request", "instruction", "confirmation", "objectChanges"} & set(result.model_dump())


def test_public_source_increment_rejects_full_material_and_credential_bearing_links():
    from pydantic import ValidationError
    from memory_service_runtime.governed.world_app_sources_models import SourceIncrement

    body = {"format": "world-source-increment/0.1", "source_id": "conversation:one", "snapshot_version": "v1",
            "batch_id": "batch:one", "items": []}
    with pytest.raises(ValidationError):
        SourceIncrement.model_validate({**body, "transcript": "Full source content does not belong on the wire."})
    with pytest.raises(ValidationError):
        SourceIncrement.model_validate({**body, "items": [{"item_id": "one", "item_version": "v1", "classification": "fact",
            "quote": "Necessary excerpt", "links": ["https://example.invalid/source?access_token=must-stay-out"]}]})


def test_old_meeting_handoff_confirmation_and_object_changes_are_not_new_field_approval():
    from memory_service_runtime.governed.world_app_sources_adapters import chat_increment

    upstream = _chat_handoff()
    upstream["proposal"]["source"]["kind"] = "meeting"
    upstream["confirmed"] = True
    upstream["objectChanges"] = [{"after": {"text": "PRIVATE MEETING OBJECT CHANGE"}}]
    result = chat_increment(upstream, source_id="meeting:one", batch_id="old-card:one")
    item = result.items[0]
    assert item.constraint == "pending_contract_unverified" and item.classification == "unknown"
    assert item.quote is None and item.value is None and item.target_ref is None


def test_fixed_unnegotiated_v2_samples_preserve_unknown_dependency_meaning_but_never_authorize_writes():
    from memory_service_runtime.governed.world_app_sources_adapters import meeting_sample_increment

    sample = json.loads((Path(__file__).parent / "fixtures/world_sources/meeting_v2_unnegotiated.json").read_text())
    increment = meeting_sample_increment(sample)
    assert len(increment.items) == 6
    assert all(item.constraint == "pending_contract_unverified" and item.classification == "unknown" for item in increment.items)
    assert all(item.quote is None and item.value is None for item in increment.items)
    wrong = deepcopy(sample)
    wrong["cases"][0]["dependencies"]["refs"] = []
    with pytest.raises(ValueError, match="fixed unnegotiated"):
        meeting_sample_increment(wrong)
    empty = {**sample, "cases": []}
    assert meeting_sample_increment(empty).items[0].constraint == "pending_contract_unverified"


def test_bad_external_records_never_echo_the_rejected_material_in_adapter_errors():
    from memory_service_runtime.governed.world_app_sources_adapters import chat_increment

    upstream = _chat_handoff()
    upstream["proposal"]["source"]["quote"] = "PRIVATE OVERSIZED MATERIAL " * 100
    with pytest.raises(ValueError) as problem:
        chat_increment(upstream, source_id="conversation:one", batch_id="bad:one")
    assert "PRIVATE" not in str(problem.value)

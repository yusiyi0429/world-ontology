"""Bounded source increments reuse existing fact/state/Task paths; no background identity or executor."""
from datetime import datetime, timezone
import json
from uuid import UUID

import psycopg

from . import canon, checkpoints, db, readers, service, task_writeback_engine as task_writeback, world_v03_readers
from . import world_app_source_capture as capture, world_app_source_duplicates as duplicates
from .errors import GovernedError
from .models import ActionRequest
from .task_quality import repair_fields
from .task_writeback_models import PrepareChange, VerifyTaskChange
from .world_app_tasks import TaskRequest, prepare_task
from .world_app_sources_guards import assert_selection_current, assert_source_history, assert_managed_record_source, refuse_credential_like, require_source_person, target_in_choice
from .world_app_sources_mapping import map_item
from .world_app_sources_models import SourceChoice, SourceItem
from .world_app_requests_record import readback_record
from .world_app_source_corrections import evidence_status
from .world_v03_models import citation, parse_ref
from . import world_app_sources_store as sources


_TERMINAL = {"completed", "task_prepared", "pending", "blocked", "committed_unverified", "empty"}


def _fingerprint(item):
    return canon.digest(item.model_dump(mode="json", exclude={"source_event_ref"}))


def _work_item(conn, ctx, current, *, request=None, pending=None, handler=None):
    # #281 is an explicit delivery dependency, not a second business store.
    from . import world_app_requests as work_items

    payload = {
        "pending": pending, "request": request.model_dump(mode="json") if request else None,
        "handler": handler, "source_import_id": str(current["import_id"])}
    kind = "task_request" if request else "pending"
    held = current["payload"].get("work_item")
    if held:
        previous = work_items.get(conn, ctx, held["item_id"])
        if previous["status"] != "pending":
            raise GovernedError("INVALID_STATE", "The original work item is no longer waiting for clarification.")
        saved = work_items.append(conn, ctx, previous, previous["version"], "prepared" if request else "pending", payload, kind=kind)
    else:
        saved = work_items.create(conn, ctx, f"source-work:{current['import_id']}", "来源增量待处理", payload, kind)
    return {"item_id": str(saved["item_id"]), "version": saved["version"], "status": saved["status"]}


def _finished_payload(conn, ctx, current, status, result):
    from . import world_app_requests as work_items

    payload = {**current["payload"], "result": result}
    linked = current["payload"].get("work_item")
    if linked:
        held = work_items.get(conn, ctx, linked["item_id"])
        if (held["version"] != linked["version"] or held["status"] != "pending" or held["payload"].get("request")
            or held["payload"].get("source_import_id") != str(current["import_id"])):
            payload["work_item_changed"] = True
            return payload
        saved = work_items.append(conn, ctx, held, held["version"], status,
            {**held["payload"], "pending": None, "handler": None, "result": result})
        payload["work_item"] = {"item_id": str(saved["item_id"]), "version": saved["version"], "status": status}
    return payload


def _placement(conn, ctx, current):
    item = current["payload"]["item"]
    choice = sources.selection(conn, ctx, current["selection_id"])["payload"]["choice"]
    target = parse_ref(item["target_ref"])["object_id"] if item.get("target_ref") else None
    candidates = []
    missing = [key for key in ("target_ref", "field_key", "quote", "occurred_at") if item.get(key) is None]
    selected_ids = [object_id for object_id in dict.fromkeys([*choice["target_task_ids"], *choice.get("target_mission_ids", []), target])
                    if target_in_choice(conn, ctx, choice, object_id)]
    for task_id in selected_ids:
        if target in selected_ids and task_id != target:
            continue
        try:
            task = world_v03_readers.read_object(conn, ctx, task_id)
        except GovernedError as exc:
            if exc.code in {"NOT_FOUND", "FORBIDDEN"}:
                continue
            raise
        mission = task["business"]["object_type"] == "Mission"
        fields = [{"key": "record/progress", "label": "普通进展事实"}] if mission else repair_fields(task)
        base = {"target_ref": citation(task_id, task["business"]["version"]),
                "mission_title" if mission else "task_title": task["business"]["title"]}
        if target != task_id:
            candidates.append({**base, "label": task["business"]["title"], "reason": "此对象在已批准的来源范围内；请按材料确认归属。"})
        elif not any(field["key"] == item.get("field_key") for field in fields):
            if "field_key" not in missing:
                missing.append("field_key")
            candidates.extend({**base, "field_key": field["key"], "label": field["label"],
                "reason": "这是当前可用的内容位置；按原话选择，选择本身不批准重要变更。"} for field in fields)
    if target not in selected_ids and "target_ref" not in missing:
        missing.insert(0, "target_ref")
    return {"missing_fields": missing, "candidates": candidates[:50], "candidates_truncated": len(candidates) > 50}


def _pending(import_id, token, code, message, reason="source_incomplete", *, retryable=False):
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["status"] in _TERMINAL and not (
            current["status"] == "task_prepared" and current["payload"]["mapping"]["ordinary_fact"]
        ):
            return current
        authority = current["payload"].get("required_authority")
        if retryable or code in {"source_instance_read_only", "pending_contract_unverified"}:
            handler = {"role": "maintainer", "principal_id": None,
                "next_step": "先按原来源事项核对结果并恢复；仍失败时由维护方处理接入，不要求成员重交材料。"}
        elif code == "FORBIDDEN":
            handler = {"role": "responsible_authority", "principal_id": (authority or {}).get("principal_id"),
                "next_step": "交实际有权负责人核对所需角色；不换身份或扩大当前授权。"}
        else:
            handler = {"role": "current_person", "principal_id": ctx.principal_id,
                "next_step": "仅补充缺失的来源许可、事实依据或业务判断；技术标识由 Agent 从实际对象取得。"}
        if ctx.principal_type == "agent":
            if handler["role"] == "responsible_authority":
                handler = {"role": "maintainer", "principal_id": None,
                    "next_step": "维护方核对该服务在已批准目标上的实际权限，并交有权管理员办理；不借业务成员身份代写。"}
            if handler["role"] == "maintainer":
                handler["principal_id"] = str(ctx.source_service["maintainer_id"])
            elif handler["role"] == "current_person":
                handler.update(role="source_reviewer", principal_id=str(ctx.source_service["reviewer_id"]))
            handler["handoff_status"] = "not_notified"
        pending = {"code": code, "reason": reason, "message": message,
            "summary": f"来源增量待处理：{message}", "source_ref": f"source-import:{import_id}",
            "target_ref": current["payload"]["item"].get("target_ref")}
        if reason in {"target_unknown", "source_incomplete", "semantic_conflict"} and handler["role"] in {"current_person", "source_reviewer"}:
            pending.update(_placement(conn, ctx, current))
        # A recoverable transport failure retains the original processing stage, not a new human decision.
        work = current["payload"].get("work_item") if retryable else _work_item(conn, ctx, current, pending=pending, handler=handler)
        return sources.advance_import(conn, ctx, current, "blocked" if retryable else "pending", {**current["payload"],
            "candidate_ready_at": current["payload"].get("candidate_ready_at") or datetime.now(timezone.utc).isoformat(),
            "pending": pending, "work_item": work, "handler": handler,
            "retryable": retryable, "resume_status": current["status"] if retryable else None,
            "source_status": "version_unresolved" if code == "source_version_relation_unknown" else current["payload"].get("source_status", "active")})


def retry_import(import_id, expected_version, token):
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["version"] != expected_version:
            raise GovernedError("VERSION_CONFLICT", "Read the current source result before recovery.")
        resumable = current["status"] in {"received", "event_prepared", "event_recorded", "state_submitting"} or (
            current["status"] == "task_prepared" and current["payload"]["mapping"]["ordinary_fact"])
        if not resumable and not (current["status"] == "blocked" and current["payload"].get("retryable")):
            raise GovernedError("INVALID_STATE", "Only an interrupted original request can be retried.")
        assert_selection_current(conn, ctx, current["selection_id"], current["selection_version"])
        payload = {key: value for key, value in current["payload"].items()
                   if key not in {"pending", "handler", "retryable", "resume_status"}}
        sources.advance_import(conn, ctx, current, current["status"] if resumable else current["payload"]["resume_status"], payload)
    return sources.import_view(process_import(import_id, token))


def clarify_import(import_id, body, token):
    from . import world_app_requests as work_items

    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["version"] != body.expected_version:
            raise GovernedError("VERSION_CONFLICT", "Read the current pending item before clarifying it.")
        code = (current["payload"].get("pending") or {}).get("code")
        if current["status"] != "pending" or code not in {"target_unknown", "field_unknown", "source_incomplete"}:
            raise GovernedError("INVALID_STATE", "Only missing placement or source evidence can be clarified here.")
        assert_selection_current(conn, ctx, current["selection_id"], current["selection_version"])
        work = work_items.get(conn, ctx, current["payload"]["work_item"]["item_id"])
        if work["status"] != "pending":
            raise GovernedError("INVALID_STATE", "The original work item is no longer pending.")
        original = current["payload"]["item"]
        patch = body.model_dump(mode="json", exclude={"expected_version"}, exclude_none=True)
        for key, value in patch.items():
            if original.get(key) is not None and original[key] != value and not (
                key == "target_ref" and code == "target_unknown" or key == "field_key" and code == "field_unknown"
            ):
                raise GovernedError("INVALID_REQUEST", "Clarification cannot replace known source facts or approved placement.")
        item = SourceItem.model_validate({**original, **patch})
        refuse_credential_like([item])  # 补上的 quote 等也进条目（#62）
        payload = {**current["payload"], "original_item": current["payload"].get("original_item", original),
            "item": item.model_dump(mode="json"), "clarification": patch}
        for key in ("pending", "handler", "retryable", "resume_status"):
            payload.pop(key, None)
        sources.advance_import(conn, ctx, current, "received", payload)
    return sources.import_view(process_import(import_id, token))


def _import_key(selection_id, selection_version, item):
    return "source-import:" + canon.digest({"selection": selection_id, "version": selection_version,
                                            "item": item.item_id, "item_version": item.item_version})


def receive_increment(selection_id, body, token, *, correction=None):
    increment = body.increment
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        selected = assert_selection_current(conn, ctx, selection_id, body.selection_version)
        choice = SourceChoice.model_validate(selected["payload"]["choice"])
        if choice.source.source_id != increment.source_id or increment.origin_scope_id not in {None, UUID(ctx.scope_id)}:
            raise GovernedError("SOURCE_SCOPE_MISMATCH", "The source identity or originating company does not match the selected destination.", status=403)
        if choice.version_scope == "selected_snapshot" and choice.selected_snapshot != increment.snapshot_version:
            raise GovernedError("SOURCE_VERSION_NOT_SELECTED", "This source snapshot was not selected for transfer.", status=403)
        # 已收下的同一版本原样重放不再过关：它当时过了，之后目标的验收条目变了也不该让它卡住。
        fresh = [item for item in increment.items
                 if sources.received(conn, ctx, _import_key(selection_id, body.selection_version, item)) is None]
        local = capture.is_local_capture(choice.source.source_id)
        facts = capture.recorded_facts(conn, ctx, fresh) if local else []
        if local:
            capture.refuse_unfit(conn, ctx, choice, fresh, datetime.now(timezone.utc), facts)
        else:
            refuse_credential_like(fresh)  # 凭据关不分来源（#62）；本机采集的在上面整套关里
        metadata = {"source": choice.source.model_dump(mode="json"), "snapshot_version": increment.snapshot_version,
                    "received_at": datetime.now(timezone.utc).isoformat(),
                    "source_ready_at": increment.source_ready_at and increment.source_ready_at.isoformat(),
                    "source_status": "active"}
        if ctx.principal_type == "agent":
            metadata["source"]["service"] = {"principal_id": ctx.principal_id,
                "selection_id": str(selected["selection_id"]), "selection_version": selected["version"]}
        made = []
        if not increment.items:
            key = "source-empty:" + canon.digest({"selection": selection_id, "version": body.selection_version, "batch": increment.batch_id})
            fingerprint = canon.digest(increment.model_dump(mode="json"))
            current = sources.create_import(conn, ctx, selected, key, increment.batch_id, increment.snapshot_version,
                                            fingerprint, {**metadata, "item": None})
            if current["status"] == "received":
                assert_source_history(selected["payload"]["choice"], current["payload"].get("source_ready_at"))
                current = sources.advance_import(conn, ctx, current, "empty", {**current["payload"], "meaning": "no_business_increment"})
            return [sources.import_view(current)]
        for item in increment.items:
            if item.operation is not None and ctx.principal_type != "agent":
                raise GovernedError("SOURCE_SERVICE_RESTRICTED", "Personal operation proposals require the bounded service intake.", status=403)
            if item.operation is not None and item.target_ref is not None and not target_in_choice(
                    conn, ctx, selected["payload"]["choice"], parse_ref(item.target_ref)["object_id"]):
                raise GovernedError("SOURCE_SERVICE_RESTRICTED", "The personal operation proposal targets an unapproved object.", status=403)
            if ctx.principal_type == "agent" and item.source_event_ref:
                recorded = _event(conn, ctx, item.source_event_ref.removeprefix("event:"))
                if recorded["principal"]["principal_id"] != ctx.principal_id:
                    raise GovernedError("SOURCE_EVIDENCE_MISMATCH", "A bounded service may reuse only its own recorded source event.", status=403)
            key = _import_key(selection_id, body.selection_version, item)
            received = {**metadata, "item": item.model_dump(mode="json")}
            compared = local and item in fresh
            if compared and (suspected := duplicates.suspected(capture.fact_of(item), facts)):
                received["suspected_duplicates"] = suspected  # 不拒收，也不影响后面的处理，只给本人复核（#63）
            current = sources.create_import(conn, ctx, selected, key, item.item_id, item.item_version,
                                            _fingerprint(item), received)
            if compared:
                facts.append(capture.fact_of(item, str(current["import_id"])))
            if correction:
                if ctx.principal_type != "agent":
                    raise GovernedError("FORBIDDEN", "This bounded correction belongs to its service source.", status=403)
                held = current["payload"].get("correction")
                if held is not None and held != correction:
                    raise GovernedError("IDEMPOTENCY_CONFLICT", "The item version already identifies another exact correction.", status=409)
                original = sources.imported(conn, ctx, correction["import_id"])
                old_item = original["payload"]["item"]
                old_source = {key: value for key, value in original["payload"]["source"].items() if key != "service"}
                if (not original["source_event_id"] or old_source != choice.source.model_dump(mode="json")
                        or old_item["item_id"] != item.item_id or old_item["item_version"] == item.item_version
                        or old_item["field_key"] != item.field_key or item.target_ref is None
                        or parse_ref(old_item["target_ref"])["object_id"] != parse_ref(item.target_ref)["object_id"]):
                    raise GovernedError("SOURCE_CORRECTION_MISMATCH", "Correct only this source's original conclusion and content position.", status=403)
                if held is None:
                    if original["version"] != correction["expected_version"]:
                        raise GovernedError("VERSION_CONFLICT", "Read the original source result before correcting it.", status=409)
                    event = _event(conn, ctx, str(original["source_event_id"]))
                    if event["corrected_by"] or event["withdrawn_by"]:
                        raise GovernedError("SOURCE_REQUEST_CHANGED", "Correct the current source version, not an already replaced event.", status=409)
                    if current["source_event_id"] or current["managed_action_key"]:
                        raise GovernedError("SOURCE_CORRECTION_MISMATCH", "An existing recorded version cannot be repurposed as a correction.", status=409)
                    payload = {**current["payload"], "correction": correction,
                        "corrects_event_id": str(original["source_event_id"]), "source_status": "active",
                        "replaces_fragment": original["payload"].get("service_fragment")}
                    for field in ("pending", "handler", "retryable", "resume_status", "event_command", "event_command_hash"):
                        payload.pop(field, None)
                    current = sources.advance_import(conn, ctx, current, "received", payload)
            if current["status"] == "received":
                assert_source_history(selected["payload"]["choice"], current["payload"].get("source_ready_at"))
            made.append(str(current["import_id"]))
    return [sources.import_view(process_import(import_id, token)) for import_id in made]


def _source_content(source, item):
    content = {"format": "world-source-evidence/0.1", "source": {"adapter": source["adapter"], "source_id": source["source_id"],
                "item_id": item.item_id, "item_version": item.item_version, "locator": item.locator or source["locator"]},
            "classification": item.classification, "quote": item.quote, "field_key": item.field_key, "value": item.value,
            "formal_business_approval": False}
    if source.get("service"):
        content["service"] = source["service"]
    if item.operation is not None:
        content["operation"] = item.operation.model_dump(mode="json")
    return content


def _record_command(current, item):
    source = current["payload"]["source"]
    key = "source-event:" + canon.digest({"selection": str(current["selection_id"]), "version": current["selection_version"],
                                          "item": item.item_id, "item_version": item.item_version})
    links = list(dict.fromkeys([*item.links, *([source["locator"]] if source["locator"].startswith(("https://", "http://")) else [])]))
    command = {"contract_version": "world/0.3", "action_type": "world_record_event", "target": None,
        "expected_versions": [], "idempotency_key": key, "reason": "获准来源必要增量，尚无字段业务批准",
        "params": {"category": "meeting" if source.get("service") else "other", "subject_refs": [item.target_ref], "occurred_at": item.occurred_at.isoformat(),
                   "content": {"text": canon.canonicalize(_source_content(source, item)).decode("utf-8"), "refs": [], "artifacts": links},
                   "declaration": {"scene": item.target_ref, "trigger": f"来源增量 {current['import_id']}",
                                   "human_acceptance": {"required": False}}}}
    if current["payload"].get("correction"):
        command["params"].update(category="correction", supersedes_event_id=current["payload"]["corrects_event_id"])
        content = json.loads(command["params"]["content"]["text"])
        content["correction_reference"] = current["payload"]["correction"]["reference"]
        command["params"]["content"]["text"] = canon.canonicalize(content).decode("utf-8")
    return ActionRequest.model_validate(command)


def _event(conn, ctx, event_id):
    rows = world_v03_readers.event_rows(conn, ctx, "e.event_id=%s::uuid", [event_id], about=None)
    events = world_v03_readers.event_views(conn, ctx, rows)
    if not events:
        raise GovernedError("NOT_FOUND", "The source event was not found in this company.")
    return events[0]


def _existing_fact(conn, ctx, current, item):
    previous = conn.execute("""WITH latest AS (
        SELECT DISTINCT ON (import_id) * FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s ORDER BY import_id,version DESC
    ) SELECT * FROM latest WHERE import_id<>%s AND source_item_id=%s AND source_version=%s
        AND source_event_id IS NOT NULL AND payload->'source'->>'adapter'=%s AND payload->'source'->>'source_id'=%s
        ORDER BY recorded_at LIMIT 1""", (ctx.scope_id, ctx.principal_id, current["import_id"], item.item_id, item.item_version,
        current["payload"]["source"]["adapter"], current["payload"]["source"]["source_id"])).fetchone()
    if previous:
        if previous["source_hash"] != current["source_hash"] or (
            _fingerprint(SourceItem.model_validate(previous["payload"]["item"])) != _fingerprint(item)
        ):
            raise GovernedError("SOURCE_VERSION_CONFLICT", "An already recorded item version has different facts or placement.", status=409)
        return _event(conn, ctx, str(previous["source_event_id"]))
    if item.source_event_ref:
        event = _event(conn, ctx, item.source_event_ref.removeprefix("event:"))
        try:
            content = json.loads((event["content"] or {}).get("text", ""))
        except (ValueError, TypeError):
            content = None
        matches = content == _source_content(current["payload"]["source"], item)
        if isinstance(content, dict) and content.get("taskRepair") == item.item_id:
            evidence = content.get("source") or {}
            proposed = content.get("proposedChange") or {}
            task_id = parse_ref(item.target_ref)["object_id"]
            task = world_v03_readers.read_object(conn, ctx, task_id)
            field_keys = [field["key"] for field in repair_fields(task) if field["label"] == proposed.get("field")]
            if len(field_keys) > 1:
                raise GovernedError("SOURCE_EVIDENCE_AMBIGUOUS", "The existing Chat event's display label identifies multiple Task fields; clarify the exact source field before reuse.", status=409)
            matches = (content.get("taskId") == task_id
                       and content.get("classification") == item.classification and evidence.get("version") == item.item_version
                       and evidence.get("quote") == item.quote and proposed.get("value") == item.value
                       and field_keys == [item.field_key])
        refs = [ref["ref"] for ref in event["subject_refs"]]
        moment = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        if not matches or refs != [item.target_ref] or moment != item.occurred_at or event["action"] != "world_record_event":
            raise GovernedError("SOURCE_EVIDENCE_MISMATCH", "The existing event does not prove this exact bounded source increment.", status=409)
        return event
    return None


def _record_source(import_id, token):
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["status"] != "event_prepared":
            return current
        item = SourceItem.model_validate(current["payload"]["item"])
        existing = _existing_fact(conn, ctx, current, item)
        if existing:
            proof = readers.action_receipt(conn, ctx, existing["action_id"])["receipt"]
            placement = None
            if ctx.principal_type == "agent":
                placement = conn.execute("""WITH latest AS (
                    SELECT DISTINCT ON (import_id) * FROM gov_world_app_source_imports
                    WHERE scope_id=%s AND principal_id=%s ORDER BY import_id,version DESC
                ) SELECT i.* FROM latest i JOIN gov_action_receipts r
                    ON r.scope_id=i.scope_id AND r.principal_id=i.principal_id
                      AND r.idempotency_key=i.payload->'service_action'->>'idempotency_key'
                    WHERE i.import_id<>%s AND i.source_event_id=%s AND i.source_hash=%s
                      AND i.payload->'mapping'->>'ordinary_fact'='true'
                    ORDER BY i.recorded_at DESC,i.import_id LIMIT 1""",
                    (ctx.scope_id, ctx.principal_id, current["import_id"], existing["event_id"], current["source_hash"])).fetchone()
            return sources.advance_import(conn, ctx, current, "event_recorded", {
                **current["payload"], "source_receipt": proof, "source_record_reused": True,
                **({"placement_origin_import": str(placement["import_id"])} if placement else {})}, source_event_id=existing["event_id"])
        action = ActionRequest.model_validate(current["payload"]["event_command"])
        receipt = service.execute_action(conn, ctx, action, before_write=lambda: assert_managed_record_source(conn, ctx, action))
        if current["payload"].get("correction"):
            original = sources.imported(conn, ctx, current["payload"]["correction"]["import_id"])
            sources.advance_import(conn, ctx, original, original["status"], {**original["payload"],
                "source_status": "superseded", "corrected_by_import": str(current["import_id"])})
        return sources.advance_import(conn, ctx, current, "event_recorded", {
            **current["payload"], "source_receipt": receipt, "source_record_reused": False}, source_event_id=receipt["result"]["event_id"])


def _prepare_change(import_id, token):
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["status"] != "event_recorded":
            return current
        item = SourceItem.model_validate(current["payload"]["item"])
        mapping = current["payload"]["mapping"]
        if mapping.get("record_only"):
            proof = readback_record(conn, ctx, ActionRequest.model_validate(current["payload"]["event_command"]),
                                    current["payload"]["source_receipt"])
            status = "completed" if proof["readback"] == "verified" else "committed_unverified"
            result = {**proof, "status": "recorded_unconfirmed_fact" if status == "completed" else "committed_unverified"}
            return sources.advance_import(conn, ctx, current, status, _finished_payload(conn, ctx, current, status, result))
        assert_selection_current(conn, ctx, current["selection_id"], current["selection_version"])
        source_ref = f"event:{current['source_event_id']}"
        service_source = ctx.principal_type == "agent"
        if service_source and current["payload"].get("placement_origin_import"):
            previous = sources.imported(conn, ctx, current["payload"]["placement_origin_import"])
            # A changed source choice does not turn an already placed fact into a new state delta.
            saved = {key: previous["payload"][key] for key in ("task_request", "service_action", "service_fragment")
                     if key in previous["payload"]}
            return sources.advance_import(conn, ctx, current, "state_submitting", {**current["payload"], **saved,
                "placement_reused": True})
        if service_source and not mapping["ordinary_fact"]:
            # A service publishes evidence and a candidate, never a person's private approval/request.
            candidate = {"event_ref": source_ref, "target_ref": item.target_ref,
                "field_key": item.field_key, "classification": item.classification,
                "source_version": item.item_version,
                "operation" if item.operation is not None else "change": mapping["operation"] if item.operation is not None else mapping["change"],
                "required_handler": {"role": "Parent responsible person" if item.operation is not None and item.operation.action_type == "world_assign" else "Object DRI" if item.operation is not None else "Task DRI or Mission DRI",
                    "principal_id": None if item.operation is not None and item.operation.action_type == "world_assign" else world_v03_readers.read_object(conn, ctx, parse_ref(item.target_ref)["object_id"])["business"]["attributes"].get("responsible")},
                "business_approval": "not_granted"}
            return sources.advance_import(conn, ctx, current, "task_prepared", {
                **current["payload"], "candidate": candidate, "handler": candidate["required_handler"]})
    incoming = PrepareChange.model_validate({"task_id": parse_ref(item.target_ref)["object_id"],
        "source": {"event_ref": source_ref, "conclusion_id": item.item_id, "source_version": item.item_version,
                   "classification": item.classification, "quote": item.quote, "locator": item.locator}, "change": mapping["change"]})
    if service_source:
        card = task_writeback._prepare_task_change(incoming, token, append_fact=True,
            replace_fragment=current["payload"].get("replaces_fragment"))
        request = {"interface_version": "world-app/0.1", "binding": {
            "principal_id": ctx.principal_id, "scope_id": ctx.scope_id}, "command": card["command"]} if card["command"] else None
        if request:
            request["digest"] = canon.digest(request)
        card["request"] = request
    else:
        card = prepare_task(incoming, token)
    if not card["request"]:
        if card["status"] == "already_present":
            with db.transaction(token) as (conn, ctx):
                require_source_person(conn, ctx, write=True)
                current = sources.imported(conn, ctx, import_id)
                payload = _finished_payload(conn, ctx, current, "completed", {"status": "already_present", "recorded": False})
                return sources.advance_import(conn, ctx, current, "completed", {**payload, "meaning": "already_present", "card": card})
        return _pending(import_id, token, card.get("reason", card["status"]), "当前来源或字段差异仍需明确处理。", "semantic_conflict")
    request = card["request"]
    command = request["command"]
    command["action"]["idempotency_key"] = f"source-task:{import_id}:{current['selection_version']}"
    command["action"]["reason"] += f" [source-selection:{current['selection_id']}@{current['selection_version']};import:{import_id}]"
    command["approval_digest"] = canon.digest({key: value for key, value in command.items() if key != "approval_digest"})
    request["digest"] = canon.digest({key: value for key, value in request.items() if key != "digest"})
    prepared = TaskRequest.model_validate(request)
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["status"] != "event_recorded":
            return current
        assert_selection_current(conn, ctx, current["selection_id"], current["selection_version"])
        service.prepare_action(conn, ctx, prepared.command.action)
        effective = task_writeback._bound_action(prepared.command)
        if effective.action_type == "world_refresh_state":
            effective = task_writeback._state_action(conn, ctx, prepared.command.baseline, effective)
        if service_source and card.get("removed_materials"):
            exact = effective.model_dump(mode="json")
            materials = exact["params"]["payload"]["blocks"]["materials"]
            materials["artifacts"] = [link for link in materials["artifacts"] if link not in card["removed_materials"]]
            effective = ActionRequest.model_validate(exact)
            service.prepare_action(conn, ctx, effective)
        if service_source and current["payload"].get("replaces_fragment"):
            original = current["payload"]["replaces_fragment"]
            exact = effective.model_dump(mode="json")
            block = exact["params"]["payload"]["blocks"][original["block_id"]]
            block["refs"] = [ref for ref in block.get("refs", []) if ref != original["event_ref"]]
            effective = ActionRequest.model_validate(exact)
        payload = {**current["payload"], "task_request": prepared.model_dump(mode="json"),
            "candidate_ready_at": datetime.now(timezone.utc).isoformat(),
            "managed_action_type": effective.action_type, "managed_target": effective.target and effective.target.model_dump(mode="json"),
            "managed_expected_versions": [entry.model_dump(mode="json") for entry in effective.expected_versions],
            "managed_params_hash": canon.digest(effective.params.model_dump(mode="json", exclude_none=True)),
            "handler": {"role": "current_person", "principal_id": ctx.principal_id}, "required_authority": card["required_handler"]}
        if service_source:
            payload["service_fragment"] = card.get("source_fragment")
            payload["service_action"] = effective.model_dump(mode="json")
        if not mapping["ordinary_fact"]:
            payload["work_item"] = _work_item(conn, ctx, current, request=prepared)
        return sources.advance_import(conn, ctx, current, "task_prepared", payload,
                                      managed_action_key=prepared.command.action.idempotency_key)


def _verify_state(current, token):
    request = TaskRequest.model_validate(current["payload"]["task_request"])
    composed = current["payload"].get("service_action")
    result = task_writeback.verify_change(VerifyTaskChange(command=request.command), token,
        expected_actor_id=str(request.binding.principal_id), composed_action=ActionRequest.model_validate(composed) if composed else None)
    return {**result, "verification_command": request.command.model_dump(mode="json")}


def _write_state(import_id, token):
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["status"] not in {"task_prepared", "state_submitting"}:
            return current
        if not current["payload"]["mapping"]["ordinary_fact"]:
            return current
        if current["status"] == "task_prepared":
            current = sources.advance_import(conn, ctx, current, "state_submitting", current["payload"])
    proof = _verify_state(current, token)
    if proof["recorded"]:
        result = proof
    elif proof["stale_baseline"]:
        return _pending(import_id, token, "target_or_state_changed", "任务或状态已改变，保留原请求等待重新审阅。", "semantic_conflict")
    elif current["payload"].get("placement_reused"):
        return _pending(import_id, token, "SOURCE_RECEIPT_UNVERIFIED", "原普通事实已有字段回执，当前无法准确核验；保留原结果交维护方处理，不重复写入。", "authority_missing", retryable=True)
    else:
        request = TaskRequest.model_validate(current["payload"]["task_request"])
        composed = current["payload"].get("service_action")
        result = (task_writeback._execute_state(request.command, ActionRequest.model_validate(composed), token, composed=True)
                  if composed else task_writeback.execute_task_change(request.command, token))
    result = {**result, "verification_command": proof["verification_command"]}
    checkpoints.checkpoint("world_source_state_committed", {"import_id": import_id, "receipt_id": result["receipt"]["receipt_id"]})
    try:
        with db.transaction(token) as (conn, ctx):
            require_source_person(conn, ctx, write=True)
            current = sources.imported(conn, ctx, import_id)
            status = "completed" if result["readback"] in {"verified", "verified_but_superseded"} else "committed_unverified"
            payload = _finished_payload(conn, ctx, current, status, result)
            return sources.advance_import(conn, ctx, current, status, payload)
    except (GovernedError, psycopg.Error):
        return {**current, "status": "committed_unverified", "payload": {**current["payload"], "result": result, "receipt_synced": False}}


def process_import(import_id, token):
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx, write=True)
        current = sources.imported(conn, ctx, import_id)
        if current["status"] in _TERMINAL:
            if current["status"] != "task_prepared" or not current["payload"]["mapping"]["ordinary_fact"]:
                return current
        item = SourceItem.model_validate(current["payload"]["item"])
        selected = sources.selection(conn, ctx, current["selection_id"])
        choice = SourceChoice.model_validate(selected["payload"]["choice"])
        if current["status"] == "received":
            problem = None
            if choice.source.adapter == "tianshu-meeting-v2.sample" or item.constraint == "pending_contract_unverified":
                problem = (("source_instance_read_only", "TK实例写死只读，不能借本人操作入口恢复服务写入。", "authority_missing")
                           if choice.source.instance == "tk" else
                           ("pending_contract_unverified", "会议来源格式及逐项确认尚未完成接入，保留固定契约核对。", "source_incomplete"))
            elif item.constraint == "upstream_blocked" or item.classification in {"suggestion", "question", "unknown"}:
                problem = ("needs_decision", "建议、问题或未明分类需先明确，尚未作字段决定。", "needs_decision")
            elif not item.target_ref or not target_in_choice(conn, ctx, selected["payload"]["choice"], parse_ref(item.target_ref)["object_id"]):
                problem = ("target_unknown", "没有选择准确目标映射，不猜测创建或挂载。", "target_unknown")
            elif item.quote is None or item.occurred_at is None:
                problem = ("source_incomplete", "缺少必要依据或真实事实时点，不能用处理时刻补作事实时间。", "source_incomplete")
            elif not current["payload"].get("correction") and sources.other_material_version(conn, ctx, current):
                problem = ("source_version_relation_unknown", "同一来源项已有另一版本记录，须明确更正/版本关系，不自动覆盖。", "semantic_conflict")
            if not problem:
                try:
                    task = world_v03_readers.read_object(conn, ctx, parse_ref(item.target_ref)["object_id"])
                    mapping = map_item(task, item, incremental=ctx.principal_type == "agent")
                except GovernedError as exc:
                    if exc.code != "NOT_FOUND":
                        raise
                    mapping = {"status": "pending", "reason": "target_unknown", "message": "当前范围无法读到所映射Task。"}
                if mapping["status"] == "pending":
                    problem = (mapping["reason"], mapping["message"], "target_unknown" if mapping["reason"] == "target_unknown" else "semantic_conflict")
            if not problem:
                command = _record_command(current, item)
                current = sources.advance_import(conn, ctx, current, "event_prepared", {
                    **current["payload"], "mapping": mapping, "event_command": command.model_dump(mode="json"),
                    "event_command_hash": canon.digest(command.model_dump(mode="json", exclude_none=True)),
                    "required_authority": {"role": "ordinary fact recording" if mapping.get("record_only") else "Task DRI or Mission DRI",
                                           "principal_id": ctx.principal_id if mapping.get("record_only") else task["business"]["attributes"].get("responsible")}},
                    event_action_key=command.idempotency_key)
    if current["status"] == "received":
        return _pending(import_id, token, *problem)
    try:
        if current["status"] == "event_prepared":
            checkpoints.checkpoint("world_source_event_intent_saved", {"import_id": import_id,
                "selection_id": str(current["selection_id"]), "selection_version": current["selection_version"]})
            current = _record_source(import_id, token)
        if current["status"] == "event_recorded":
            checkpoints.checkpoint("world_source_fact_recorded", {"import_id": import_id, "source_event_id": str(current["source_event_id"])})
            current = _prepare_change(import_id, token)
        if current["status"] in {"task_prepared", "state_submitting"} and current["payload"]["mapping"]["ordinary_fact"]:
            checkpoints.checkpoint("world_source_task_prepared", {"import_id": import_id,
                "selection_id": str(current["selection_id"]), "selection_version": current["selection_version"]})
            current = _write_state(import_id, token)
        return current
    except GovernedError as exc:
        reason = "authority_missing" if exc.code in {"FORBIDDEN", "READ_ONLY_CREDENTIAL", "SOURCE_AUTHORIZATION_CHANGED", "SOURCE_READ_ONLY", "SOURCE_HISTORY_REQUIRED", "SOURCE_HISTORY_UNVERIFIED", "SOURCE_HISTORY_OUTSIDE"} else "semantic_conflict"
        return _pending(import_id, token, exc.code, exc.message, reason, retryable=exc.status >= 500)


def source_result(import_id, token):
    submission = None
    with db.transaction(token) as (conn, ctx):
        require_source_person(conn, ctx)
        current = sources.imported(conn, ctx, import_id)
        selected = sources.selection(conn, ctx, current["selection_id"])
        response = {"import": sources.import_view(current), "source_authorization_current": (
            selected["status"] == "active" and selected["version"] == current["selection_version"]),
            "source_record": None, "task_verification": None}
        if ctx.principal_type == "agent":
            grant = ctx.source_service
            response["service_authorization_current"] = bool(grant["currently_valid"] and
                str(grant["selection_id"]) == str(current["selection_id"]) and grant["selection_version"] == current["selection_version"])
            response["source_authorization_current"] &= response["service_authorization_current"]
        if current["source_event_id"]:
            event = _event(conn, ctx, str(current["source_event_id"]))
            response["source_record"] = {"receipt": readers.action_receipt(conn, ctx, event["action_id"])["receipt"], "event": event}
            if ctx.principal_type == "agent" and not current["payload"].get("mapping", {}).get("ordinary_fact", True):
                from .world_app_receipt_mapping import service_decision_result

                response["decision_verification"] = service_decision_result(conn, ctx, event)
            if current["payload"].get("mapping", {}).get("record_only"):
                response["fact_verification"] = readback_record(conn, ctx, ActionRequest.model_validate(current["payload"]["event_command"]),
                                                               current["payload"]["source_receipt"])
                response["current_mission"] = world_v03_readers.read_object(conn, ctx, parse_ref(current["payload"]["item"]["target_ref"])["object_id"])
        elif current["payload"].get("event_command"):
            row = conn.execute("""SELECT * FROM gov_action_receipts WHERE scope_id=%s AND principal_id=%s AND idempotency_key=%s""",
                (ctx.scope_id, ctx.principal_id, current["event_action_key"])).fetchone()
            if row:
                if row["request_hash"] != current["payload"]["event_command_hash"]:
                    raise GovernedError("SOURCE_RECEIPT_MISMATCH", "The source record key was used for another exact request.", status=409)
                event = _event(conn, ctx, str(row["result"]["event_id"]))
                response["source_record"] = {"receipt": readers.action_receipt(conn, ctx, str(row["receipt_id"]))["receipt"], "event": event}
        request = current["payload"].get("task_request")
        if request and not current["payload"]["mapping"]["ordinary_fact"]:
            from . import world_app_requests as work_items

            saved = work_items.get(conn, ctx, current["payload"]["work_item"]["item_id"])
            held = saved["payload"].get("request")
            if held is None or held["digest"] != request["digest"]:
                response["observation_status"] = "work_item_replaced"
            else:
                submission = saved["payload"].get("submission")
        if request:
            action_key = request["command"]["action"]["idempotency_key"]
            known = conn.execute("SELECT receipt_id,request_hash FROM gov_action_receipts WHERE scope_id=%s AND principal_id=%s AND idempotency_key=%s",
                                (ctx.scope_id, ctx.principal_id, action_key)).fetchone()
            if known:
                response["known_task_receipt"] = readers.action_receipt(conn, ctx, str(known["receipt_id"]))["receipt"]
                if not current["payload"]["mapping"]["ordinary_fact"]:
                    recorded = conn.execute("""SELECT payload->'execution_timing' AS timing FROM gov_world_app_source_imports
                        WHERE scope_id=%s AND principal_id=%s AND import_id=%s
                          AND payload->'execution_timing'->>'execution_hash'=%s ORDER BY version DESC LIMIT 1""",
                        (ctx.scope_id, ctx.principal_id, current["import_id"], known["request_hash"])).fetchone()
                    if recorded:
                        submission = {"request": request, "confirmation": recorded["timing"]["confirmation"]}
    response["source_evidence_status"] = evidence_status(response["source_record"]["event"]) if response["source_record"] else "unrecorded"
    if request:
        try:
            if current["payload"]["mapping"]["ordinary_fact"]:
                response["task_verification"] = _verify_state(current, token)
            elif submission:
                from .world_app_tasks import TaskSubmission, TaskVerification, verify_task

                response["task_verification"] = verify_task(TaskVerification(submission=TaskSubmission.model_validate(submission)), token)
            if response.get("known_task_receipt") and not (response["task_verification"] or {}).get("recorded"):
                response["observation_status"] = "committed_unverified_exact_submission"
            target = UUID(parse_ref(request["command"]["baseline"]["subject_ref"])["object_id"])
            read = task_writeback.task_read(target, token, max_age_hours=None)
            response["current_task"] = read
            proof = response["task_verification"] or {}
            if proof.get("recorded"):
                response.setdefault("observation_status", proof["status"])
                after = request["command"]["baseline"]["event_count"] + 1
                if read["baseline"]["event_count"] > after:
                    response["observation_status"] = "later_knowledge_requires_review"
            elif not response["source_authorization_current"]:
                response.setdefault("observation_status", "source_authorization_changed")
        except GovernedError as exc:
            response["verification_error"] = {"code": exc.code, "message": "Current Task verification is unavailable or refused."}
            response["observation_status"] = "committed_unverified" if response.get("known_task_receipt") else "unverified_or_refused"
    return response

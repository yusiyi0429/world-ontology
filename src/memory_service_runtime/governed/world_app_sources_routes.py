"""Metadata-first source choices and bounded increment processing in the personal application."""
from typing import Annotated
from datetime import datetime, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AwareDatetime

from . import canon, db, list_query, world_object_aliases as aliases, world_v03_readers
from .errors import GovernedError
from .routes import bearer
from .world_app_common import authorize_binding
from .world_app_sources_models import (AUTHORIZATION_BASIS, INTERFACE_VERSION, PrepareSourceChoice, SourceChoice,
                                       SourceChoiceSubmission, SourceVersion, ImportSource, ClarifySource,
                                       PreparedSourceChoice, ServiceImportResult, SourceImportEnvelope, SourceImportPage,
                                       SourceResult, SourceSelectionEnvelope, SourceSelectionPage, SourceTargets)
from . import world_app_sources_store as sources
from .world_app_sources_guards import require_source_person as _personal


router = APIRouter(prefix="/v1/world-app/sources", tags=["world-app-sources-0.1"])
_CHOICE_ENDPOINT = "world_app_source_choices"


def _selected_targets(conn, ctx, choice):
    if choice.target_domain_ids:
        raise GovernedError("INVALID_REQUEST", "Select Tasks or Missions by id; domain-wide targets are for approved source services only.", status=422)
    for kind, ids in (("Task", choice.target_task_ids), ("Mission", choice.target_mission_ids)):
        for object_id in ids:
            view = world_v03_readers.read_object(conn, ctx, str(object_id))
            if view.get("business", {}).get("object_type") != kind or view["protocol"]["contract_version"] != "world/0.3":
                raise GovernedError("INVALID_REQUEST", f"A selected {kind} target must be a readable world0.3 {kind} in this company.", status=422)


def _missing_permissions(choice):
    return [name for name in ("read_evidence", "transfer_evidence") if getattr(choice, name) is None]


@router.post("/prepare", response_model=PreparedSourceChoice, response_model_exclude_unset=True)
def prepare_source_choice(body: PrepareSourceChoice, token: Annotated[str, Depends(bearer)]):
    with db.transaction(token) as (conn, ctx):
        binding = _personal(conn, ctx, write=True)
        missing = _missing_permissions(body.choice)
        destination = {"scope_id": ctx.scope_id, "audience": body.choice.audience,
                       "target_task_ids": [str(value) for value in body.choice.target_task_ids]}
        if body.choice.target_mission_ids:
            destination["target_mission_ids"] = [str(value) for value in body.choice.target_mission_ids]
        if missing:
            return {"status": "source_permission_missing", "missing": missing, "request": None, "destination": destination}
        _selected_targets(conn, ctx, body.choice)
        if body.choice.version_scope == "authorized_increments" and body.choice.history is None:
            from .world_app_source_history import suggest_history

            today = datetime.now(ZoneInfo(body.calendar.time_zone) if body.calendar else timezone.utc).date()
            return {"status": "source_history_requires_confirmation", "request": None, "destination": destination,
                    "history_suggestion": suggest_history(body.calendar, today), "business_approval": "not_granted"}
        request = {"interface_version": INTERFACE_VERSION, "binding": binding.model_dump(mode="json"),
                   "choice": body.choice.model_dump(mode="json"), "request_key": f"source-choice:{uuid4()}"}
        request["digest"] = canon.digest(request)
        return {"status": "source_choice_requires_confirmation", "request": request, "destination": destination,
                "authorization_basis": "reported_current_dialogue", "business_approval": "not_granted"}


@router.post("", response_model=SourceSelectionEnvelope, response_model_exclude_unset=True)
def select_source(body: SourceChoiceSubmission, token: Annotated[str, Depends(bearer)]):
    if _missing_permissions(body.request.choice):
        raise GovernedError("SOURCE_PERMISSION_MISSING", "Source reading and transfer each need their explicit evidence reference.", status=403)
    with db.transaction(token) as (conn, ctx):
        _personal(conn, ctx, write=True)
        authorize_binding(ctx, body.request.binding)
        payload = {"choice": body.request.choice.model_dump(mode="json"),
                   "confirmation": body.confirmation.model_dump(mode="json"),
                   "authorization_basis": AUTHORIZATION_BASIS[body.confirmation.mode]}
        existing = sources.selection_for_request(conn, ctx, body.request.request_key, payload)
        if existing:
            return {"selection": sources.selection_view(existing)}
        if body.request.choice.version_scope == "authorized_increments" and body.request.choice.history is None:
            raise GovernedError("SOURCE_HISTORY_REQUIRED", "Confirm the actual history interval before selecting continuous source increments.", status=422)
        _selected_targets(conn, ctx, body.request.choice)
        selected = sources.create_selection(conn, ctx, body.request.request_key, payload)
        return {"selection": sources.selection_view(selected)}


@router.get("", response_model=SourceSelectionPage, response_model_exclude_unset=True)
def list_sources(request: Request, token: Annotated[str, Depends(bearer)],
                 limit: Annotated[int, Query(ge=1, le=100)] = 50, cursor: str | None = None):
    list_query.strict_query(request.query_params, {"limit", "cursor"})
    with db.transaction(token) as (conn, ctx):
        _personal(conn, ctx)
        key = list_query.decode_cursor(cursor, _CHOICE_ENDPOINT, ctx, {})
        if key is not None:
            if len(key) != 1:
                raise GovernedError("INVALID_REQUEST", "The source choice cursor is invalid.", status=422)
            key = list_query.key_uuid(key[0])
        rows = conn.execute("""WITH latest AS (
            SELECT DISTINCT ON (selection_id) * FROM gov_world_app_source_selections
            WHERE scope_id=%s AND principal_id=%s ORDER BY selection_id,version DESC
        ) SELECT * FROM latest WHERE (%s::uuid IS NULL OR selection_id>%s::uuid)
          ORDER BY selection_id LIMIT %s""", (ctx.scope_id, ctx.principal_id, key, key, limit + 1)).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        return {"items": [sources.selection_view(row) for row in rows], "next_cursor": list_query.encode_cursor(
            _CHOICE_ENDPOINT, ctx, {}, [str(rows[-1]["selection_id"])]) if more and rows else None}


@router.get("/imports", response_model=SourceImportPage, response_model_exclude_unset=True)
def list_imports(request: Request, token: Annotated[str, Depends(bearer)],
                 limit: Annotated[int, Query(ge=1, le=100)] = 50, cursor: str | None = None,
                 selection_id: UUID | None = None):
    list_query.strict_query(request.query_params, {"limit", "cursor", "selection_id"})
    filters = {"selection_id": str(selection_id) if selection_id else None}
    with db.transaction(token) as (conn, ctx):
        _personal(conn, ctx)
        endpoint = "world_app_source_imports"
        key = list_query.decode_cursor(cursor, endpoint, ctx, filters)
        if key is not None:
            if len(key) != 1:
                raise GovernedError("INVALID_REQUEST", "The source import cursor is invalid.", status=422)
            key = list_query.key_uuid(key[0])
        rows = conn.execute("""WITH latest AS (
            SELECT DISTINCT ON (import_id) * FROM gov_world_app_source_imports
            WHERE scope_id=%s AND principal_id=%s ORDER BY import_id,version DESC
        ) SELECT * FROM latest WHERE (%s::uuid IS NULL OR import_id>%s::uuid)
          AND (%s::uuid IS NULL OR selection_id=%s::uuid) ORDER BY import_id LIMIT %s""",
          (ctx.scope_id, ctx.principal_id, key, key, selection_id, selection_id, limit + 1)).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        return {"items": [sources.import_view(row) for row in rows], "next_cursor": list_query.encode_cursor(
            endpoint, ctx, filters, [str(rows[-1]["import_id"])]) if more and rows else None}


@router.get("/imports/{import_id}/result", response_model=SourceResult, response_model_exclude_unset=True)
def read_import_result(import_id: UUID, request: Request, token: Annotated[str, Depends(bearer)]):
    from .world_app_sources_engine import source_result

    list_query.strict_query(request.query_params, set())
    return source_result(str(import_id), token)


@router.post("/imports/{import_id}/retry", response_model=SourceImportEnvelope, response_model_exclude_unset=True)
def retry_source_import(import_id: UUID, body: SourceVersion, token: Annotated[str, Depends(bearer)]):
    from .world_app_sources_engine import retry_import

    return {"import": retry_import(str(import_id), body.expected_version, token)}


@router.post("/imports/{import_id}/clarify", response_model=SourceImportEnvelope, response_model_exclude_unset=True)
def clarify_source_import(import_id: UUID, body: ClarifySource, token: Annotated[str, Depends(bearer)]):
    from .world_app_sources_engine import clarify_import

    return {"import": clarify_import(str(import_id), body, token)}


@router.get("/{selection_id}", response_model=SourceSelectionEnvelope, response_model_exclude_unset=True)
def read_source(selection_id: UUID, request: Request, token: Annotated[str, Depends(bearer)],
                version: Annotated[int | None, Query(ge=1)] = None):
    list_query.strict_query(request.query_params, {"version"})
    with db.transaction(token) as (conn, ctx):
        _personal(conn, ctx)
        return {"selection": sources.selection_view(sources.selection(conn, ctx, str(selection_id), version))}


@router.get("/{selection_id}/targets", response_model=SourceTargets, response_model_exclude_unset=True)
def read_source_targets(selection_id: UUID, request: Request, token: Annotated[str, Depends(bearer)],
                        since: Annotated[AwareDatetime | None, Query()] = None):
    """所选 Task、Mission 的验收条目与 since 以来已记的事实，供原来源 Agent 判断（ADR-0024 决定四）。"""
    from . import world_app_source_capture as capture

    list_query.strict_query(request.query_params, {"since"})
    with db.transaction(token) as (conn, ctx):
        _personal(conn, ctx)
        selected = sources.selection(conn, ctx, str(selection_id))
        if selected["status"] != "active":
            raise GovernedError("SOURCE_AUTHORIZATION_CHANGED", "The source choice was revoked; it has no targets to read.", status=403)
        choice = SourceChoice.model_validate(selected["payload"]["choice"])
        since = since or datetime.now(timezone.utc) - capture.REPORT_LAG
        if choice.history:
            since = max(since, choice.history.start_at)
        return {"selection_id": str(selection_id), "selection_version": selected["version"],
                "since": since.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "targets": capture.targets_view(conn, ctx, choice, since)}


@router.get("/{selection_id}/candidates", response_model=aliases.Candidates, response_model_exclude_unset=True)
def read_source_candidates(selection_id: UUID, request: Request, token: Annotated[str, Depends(bearer)],
                           name: Annotated[str, Query(min_length=1, max_length=200)],
                           limit: Annotated[int, Query(ge=1, le=50)] = 10):
    """所选 Task、Mission 里按标题与别名找候选，全部返回、不替调用者挑（#23，ADR-0034）。"""
    list_query.strict_query(request.query_params, {"name", "limit"})
    with db.transaction(token) as (conn, ctx):
        _personal(conn, ctx)
        selected = sources.selection(conn, ctx, str(selection_id))
        if selected["status"] != "active":
            raise GovernedError("SOURCE_AUTHORIZATION_CHANGED", "The source choice was revoked; it has no targets to search.", status=403)
        return aliases.candidates(conn, ctx, selected, name, limit)


@router.post("/{selection_id}/revoke", response_model=SourceSelectionEnvelope, response_model_exclude_unset=True)
def revoke_source(selection_id: UUID, body: SourceVersion, token: Annotated[str, Depends(bearer)]):
    with db.transaction(token) as (conn, ctx):
        _personal(conn, ctx, write=True)
        current = sources.selection(conn, ctx, str(selection_id))
        revoked = sources.revoke_selection(conn, ctx, current, body.expected_version)
        return {"selection": sources.selection_view(revoked)}


@router.post("/{selection_id}/imports", response_model=ServiceImportResult, response_model_exclude_unset=True)
def import_increment(selection_id: UUID, body: ImportSource, token: Annotated[str, Depends(bearer)]):
    from .world_app_sources_engine import receive_increment

    rows = receive_increment(str(selection_id), body, token)
    return {"imports": rows, "business_successes": sum(
        row["status"] == "completed" and row.get("result", {}).get("readback") == "verified" for row in rows)}

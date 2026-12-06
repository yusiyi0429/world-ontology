"""Service-source intake reuses the bounded source workflow, under a server-owned capability."""
from typing import Annotated
from uuid import UUID
from contextlib import contextmanager

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import Field, field_validator, model_validator

from . import db, list_query, world_app_sources_engine as engine, world_app_sources_store as sources
from . import world_object_aliases as aliases
from .world_app_sources_guards import assert_selection_current
from .routes import bearer
from .errors import GovernedError
from .world_app_sources_models import (ClarifySource, ImportSource, ServiceConnection, ServiceImportResult,
                                       SourceImportEnvelope, SourceImportList, SourceResult, SourceVersion,
                                       safe_reference)
from .world_source_services import require_service, service_operation


router = APIRouter(prefix="/v1/world-service/sources", tags=["world-service-sources-0.1"])
SelectionBaseline = Annotated[str, Header(alias="If-World-Source-Selection", pattern=r"^[0-9a-f-]{36}@[1-9][0-9]*$", max_length=64)]


@contextmanager
def _write(token, selection_baseline):
    with service_operation(token, write=True) as grant:
        if selection_baseline != f"{grant['selection_id']}@{grant['selection_version']}":
            raise GovernedError("SOURCE_AUTHORIZATION_CHANGED", "The source selection changed after this exact service request was saved.", status=409)
        yield grant


class CorrectSource(ImportSource):
    expected_version: int = Field(ge=1, strict=True)
    correction_reference: str = Field(min_length=1, max_length=500)

    _reference = field_validator("correction_reference")(safe_reference)

    @model_validator(mode="after")
    def single_correction(self):
        if len(self.increment.items) != 1:
            raise ValueError("A correction identifies one exact original conclusion.")
        return self


@router.get("/connection", response_model=ServiceConnection, response_model_exclude_unset=True)
def connection(token: Annotated[str, Depends(bearer)]):
    with service_operation(token):
        with db.transaction(token) as (conn, ctx):
            binding = require_service(conn, ctx)
            grant = db.jsonable(ctx.source_service)
            selected = sources.selection(conn, ctx, grant["selection_id"])
            return {"binding": binding.model_dump(mode="json"), "grant": grant,
                "selection": sources.selection_view(selected),
                "write_available": bool(ctx.access_level == "full" and grant["currently_valid"] and
                    selected["status"] == "active" and selected["version"] == grant["selection_version"]),
                "read_scope": "current_company", "business_approval": "not_granted"}


@router.get("/candidates", response_model=aliases.Candidates, response_model_exclude_unset=True)
def candidates(request: Request, token: Annotated[str, Depends(bearer)],
               name: Annotated[str, Query(min_length=1, max_length=200)], limit: Annotated[int, Query(ge=1, le=50)] = 10):
    """本服务的来源选择里按标题与别名找候选（#23，ADR-0034）：按域选的，只认服务此刻在那个域有生效指派的。"""
    list_query.strict_query(request.query_params, {"name", "limit"})
    with service_operation(token) as grant, db.transaction(token) as (conn, ctx):
        require_service(conn, ctx)
        selected = assert_selection_current(conn, ctx, str(grant["selection_id"]), grant["selection_version"])
        return aliases.candidates(conn, ctx, selected, name, limit)


@router.post("/imports", response_model=ServiceImportResult, response_model_exclude_unset=True)
def import_increment(body: ImportSource, token: Annotated[str, Depends(bearer)], selection_baseline: SelectionBaseline):
    with _write(token, selection_baseline) as grant:
        rows = engine.receive_increment(str(grant["selection_id"]), body, token)
        return {"imports": rows, "business_successes": sum(
            row["status"] == "completed" and row.get("result", {}).get("readback") == "verified" for row in rows)}


@router.get("/imports/{import_id}/result", response_model=SourceResult, response_model_exclude_unset=True)
def read_result(import_id: UUID, token: Annotated[str, Depends(bearer)]):
    with service_operation(token):
        return engine.source_result(str(import_id), token)


@router.post("/imports/{import_id}/retry", response_model=SourceImportEnvelope, response_model_exclude_unset=True)
def retry(import_id: UUID, body: SourceVersion, token: Annotated[str, Depends(bearer)], selection_baseline: SelectionBaseline):
    with _write(token, selection_baseline):
        return {"import": engine.retry_import(str(import_id), body.expected_version, token)}


@router.post("/imports/{import_id}/clarify", response_model=SourceImportEnvelope, response_model_exclude_unset=True)
def clarify(import_id: UUID, body: ClarifySource, token: Annotated[str, Depends(bearer)], selection_baseline: SelectionBaseline):
    with _write(token, selection_baseline):
        return {"import": engine.clarify_import(str(import_id), body, token)}


@router.post("/imports/{import_id}/correct", response_model=SourceImportList, response_model_exclude_unset=True)
def correct(import_id: UUID, body: CorrectSource, token: Annotated[str, Depends(bearer)], selection_baseline: SelectionBaseline):
    with _write(token, selection_baseline) as grant:
        rows = engine.receive_increment(str(grant["selection_id"]), body, token, correction={
            "import_id": str(import_id), "expected_version": body.expected_version,
            "reference": body.correction_reference})
        return {"imports": rows}

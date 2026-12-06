"""HTTP routes of the personal dialogue adapter for Task changes; the adapter itself is world_app_tasks.
对象别名的读、改也挂在这里（#23，ADR-0034），逻辑在 world_object_aliases。"""
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from . import db, list_query, world_app_tasks as tasks, world_object_aliases as aliases
from .routes import bearer
from .task_writeback_models import PrepareChange
from .world_app_tasks import TaskSubmission, TaskVerification
from .world_app_tasks_models import AppliedAppTaskChange, AppPreparedTaskChange, AppTaskChangeVerification


router = APIRouter(prefix="/v1/world-app", tags=["world-app-0.1"])


@router.post("/task-changes/prepare", response_model=AppPreparedTaskChange, response_model_exclude_unset=True)
def prepare_task(body: PrepareChange, token: Annotated[str, Depends(bearer)]):
    return tasks.prepare_task(body, token)


@router.post("/task-changes/actions", response_model=AppliedAppTaskChange, response_model_exclude_unset=True)
def submit_task(body: TaskSubmission, token: Annotated[str, Depends(bearer)]):
    return tasks._submit_task(body, token)


@router.post("/task-changes/verify", response_model=AppTaskChangeVerification, response_model_exclude_unset=True)
def verify_task(body: TaskVerification, token: Annotated[str, Depends(bearer)]):
    return tasks.verify_task(body, token)


@router.get("/objects/{object_id}/aliases", response_model=aliases.ObjectAliases, response_model_exclude_unset=True)
def read_object_aliases(object_id: UUID, request: Request, token: Annotated[str, Depends(bearer)]):
    list_query.strict_query(request.query_params, set())
    with db.transaction(token) as (conn, ctx):
        return aliases.read(conn, ctx, str(object_id))


@router.put("/objects/{object_id}/aliases", response_model=aliases.ObjectAliases, response_model_exclude_unset=True)
def write_object_aliases(object_id: UUID, body: aliases.AliasesWrite, token: Annotated[str, Depends(bearer)]):
    with db.transaction(token) as (conn, ctx):
        return aliases.write(conn, ctx, str(object_id), body)

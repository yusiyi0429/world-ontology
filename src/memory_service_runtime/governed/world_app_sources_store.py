"""Append-only source application metadata; business actions stay in existing governed paths."""
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import db
from .errors import GovernedError


def selection(conn, ctx, selection_id, version=None):
    row = conn.execute("""SELECT * FROM gov_world_app_source_selections
        WHERE scope_id=%s AND principal_id=%s AND selection_id=%s AND (%s::int IS NULL OR version=%s::int)
        ORDER BY version DESC LIMIT 1""", (ctx.scope_id, ctx.principal_id, selection_id, version, version)).fetchone()
    if row is None:
        raise GovernedError("NOT_FOUND", "The source selection was not found.", status=404)
    return row


def selection_for_request(conn, ctx, key, payload):
    first = conn.execute("""SELECT * FROM gov_world_app_source_selections
        WHERE scope_id=%s AND principal_id=%s AND idempotency_key=%s AND version=1""",
        (ctx.scope_id, ctx.principal_id, key)).fetchone()
    if first:
        if first["payload"] != payload:
            raise GovernedError("IDEMPOTENCY_CONFLICT")
        return selection(conn, ctx, first["selection_id"])
    return None


def create_selection(conn, ctx, key, payload):
    existing = selection_for_request(conn, ctx, key, payload)
    if existing:
        return existing
    return conn.execute("""INSERT INTO gov_world_app_source_selections
        (scope_id,principal_id,selection_id,version,idempotency_key,status,payload)
        VALUES (%s,%s,%s,1,%s,'active',%s) RETURNING *""",
        (ctx.scope_id, ctx.principal_id, str(uuid4()), key, Jsonb(payload))).fetchone()


def revoke_selection(conn, ctx, current, expected_version):
    if current["version"] != expected_version:
        raise GovernedError("VERSION_CONFLICT", "The source selection changed; read it before deciding.")
    if current["status"] == "revoked":
        return current
    return conn.execute("""INSERT INTO gov_world_app_source_selections
        (scope_id,principal_id,selection_id,version,idempotency_key,status,payload,created_at)
        VALUES (%s,%s,%s,%s,%s,'revoked',%s,%s) RETURNING *""",
        (ctx.scope_id, ctx.principal_id, current["selection_id"], current["version"] + 1,
         current["idempotency_key"], Jsonb(current["payload"]), current["created_at"])).fetchone()


def imported(conn, ctx, import_id, version=None):
    row = conn.execute("""SELECT * FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s AND import_id=%s AND (%s::int IS NULL OR version=%s::int)
        ORDER BY version DESC LIMIT 1""", (ctx.scope_id, ctx.principal_id, import_id, version, version)).fetchone()
    if row is None:
        raise GovernedError("NOT_FOUND", "The source processing receipt was not found.", status=404)
    return row


def received(conn, ctx, key):
    return conn.execute("""SELECT * FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s AND idempotency_key=%s AND version=1""",
        (ctx.scope_id, ctx.principal_id, key)).fetchone()


def create_import(conn, ctx, selected, key, item_id, item_version, fingerprint, payload):
    first = received(conn, ctx, key)
    if first:
        if first["source_hash"] != fingerprint:
            raise GovernedError("IDEMPOTENCY_CONFLICT", "The same source item version has different increment content.")
        return imported(conn, ctx, first["import_id"])
    return conn.execute("""INSERT INTO gov_world_app_source_imports
        (scope_id,principal_id,import_id,version,idempotency_key,selection_id,selection_version,
         source_item_id,source_version,source_hash,status,payload)
        VALUES (%s,%s,%s,1,%s,%s,%s,%s,%s,%s,'received',%s) RETURNING *""",
        (ctx.scope_id, ctx.principal_id, str(uuid4()), key, selected["selection_id"], selected["version"],
         item_id, item_version, fingerprint, Jsonb(payload))).fetchone()


def advance_import(conn, ctx, current, status, payload, *, event_action_key=None,
                   managed_action_key=None, source_event_id=None):
    return conn.execute("""INSERT INTO gov_world_app_source_imports
        (scope_id,principal_id,import_id,version,idempotency_key,selection_id,selection_version,
         source_item_id,source_version,source_hash,status,event_action_key,managed_action_key,source_event_id,payload,created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (ctx.scope_id, ctx.principal_id, current["import_id"], current["version"] + 1, current["idempotency_key"],
         current["selection_id"], current["selection_version"], current["source_item_id"], current["source_version"],
         current["source_hash"], status, event_action_key or current["event_action_key"],
         managed_action_key or current["managed_action_key"], source_event_id or current["source_event_id"],
         Jsonb(payload), current["created_at"])).fetchone()


def recorded_values(conn, ctx, source_prefix, object_ids):
    """本人经这一类来源记进这些目标、至今有效的事实：最新一版有来源事件，且这条事件没被更正或撤回
    （同 world_app_source_corrections.evidence_status），按收到的先后。"""
    return conn.execute("""WITH latest AS (
        SELECT DISTINCT ON (import_id) * FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s ORDER BY import_id,version DESC
    ), placed AS (
        SELECT *, split_part(payload->'item'->>'target_ref','@',1) AS object_id FROM latest
        WHERE source_event_id IS NOT NULL AND starts_with(payload->'source'->>'source_id',%s)
          AND COALESCE(payload->>'source_status','active') NOT IN ('superseded','revoked')
    ) SELECT import_id,source_item_id,source_version,object_id,payload->'item'->'value' AS value FROM placed p
        WHERE object_id=ANY(%s::text[]) AND NOT EXISTS (SELECT 1 FROM gov_world_events w
            WHERE w.scope_id=p.scope_id AND w.supersedes_event_id=p.source_event_id)
        ORDER BY created_at,import_id""", (ctx.scope_id, ctx.principal_id, source_prefix, object_ids)).fetchall()


def other_material_version(conn, ctx, current, *, include_unresolved=False):
    return conn.execute("""WITH latest AS (
        SELECT DISTINCT ON (import_id) * FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s ORDER BY import_id,version DESC
    ) SELECT * FROM latest WHERE source_item_id=%s AND source_version<>%s
        AND (NOT %s OR COALESCE(payload->>'source_status','active') NOT IN ('superseded','revoked'))
        AND payload->'source'->>'source_id'=%s AND payload->'source'->>'adapter'=%s
        AND (source_event_id IS NOT NULL OR event_action_key IS NOT NULL OR managed_action_key IS NOT NULL
             OR (%s AND payload->>'source_status'='version_unresolved'))
        ORDER BY recorded_at DESC LIMIT 1""", (ctx.scope_id, ctx.principal_id,
        current["source_item_id"], current["source_version"], ctx.principal_type == "agent" and ctx.source_service is not None,
        current["payload"]["source"]["source_id"],
        current["payload"]["source"]["adapter"], include_unresolved)).fetchone()


def selection_view(row):
    return db.jsonable({"selection_id": row["selection_id"], "version": row["version"], "status": row["status"],
        "binding": {"scope_id": row["scope_id"], "principal_id": row["principal_id"]},
        "created_at": row["created_at"], "recorded_at": row["recorded_at"], **row["payload"]})


def import_view(row):
    payload = {key: value for key, value in row["payload"].items() if key not in {
        "event_command", "event_command_hash", "managed_params_hash", "managed_target", "managed_action_type", "managed_expected_versions"}}
    return db.jsonable({"import_id": row["import_id"], "version": row["version"], "status": row["status"],
        "binding": {"scope_id": row["scope_id"], "principal_id": row["principal_id"]},
        "selection_id": row["selection_id"], "selection_version": row["selection_version"],
        "source_item_id": row["source_item_id"], "source_version": row["source_version"],
        "source_hash": row["source_hash"], "created_at": row["created_at"], "recorded_at": row["recorded_at"], **payload})

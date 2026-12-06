"""A source service may write only exact persisted imports through its bounded entry point."""
from contextlib import contextmanager
from contextvars import ContextVar

from . import db
from .errors import GovernedError
from .world_app_common import Binding
from . import world_app_sources_store as sources
from .world_v03_models import parse_ref


_OPERATION: ContextVar[tuple | None] = ContextVar("world_source_service_operation", default=None)


def current_grant(conn, ctx):
    return conn.execute("""SELECT *, enabled AND valid_until>clock_timestamp() AS currently_valid
        FROM gov_world_source_services WHERE scope_id=%s AND principal_id=%s
        ORDER BY version DESC LIMIT 1""", (ctx.scope_id, ctx.principal_id)).fetchone()


def _binding(ctx):
    grant = ctx.source_service
    return (ctx.scope_id, ctx.principal_id, grant["version"], str(grant["selection_id"]), grant["selection_version"])


def require_write_context(ctx):
    if (_OPERATION.get() != _binding(ctx) or ctx.principal_type != "agent"
            or not ctx.source_service["currently_valid"]):
        raise GovernedError("SOURCE_SERVICE_RESTRICTED", "This service may write only through its current bounded source entry point.", status=403)


def require_service(conn, ctx, *, write=False):
    if ctx.source_service is None or ctx.principal_type != "agent" or _OPERATION.get() != _binding(ctx):
        raise GovernedError("SOURCE_SERVICE_RESTRICTED", "Use this service's own bounded source connection.", status=403)
    if write:
        db.require_write(ctx)
        from .world_app_sources_guards import assert_selection_current

        assert_selection_current(conn, ctx, str(ctx.source_service["selection_id"]), ctx.source_service["selection_version"])
    return Binding(scope_id=ctx.scope_id, principal_id=ctx.principal_id)


@contextmanager
def service_operation(token, *, write=False):
    # Only this trusted server path establishes a context; no HTTP field can enable it.
    with db.transaction(token) as (conn, ctx):
        if write and ctx.access_level != "full":
            db.require_write(ctx)
        if ctx.source_service is None or ctx.principal_type != "agent":
            raise GovernedError("SOURCE_SERVICE_RESTRICTED", "No bounded source service is configured for this identity.", status=403)
        grant = db.jsonable(ctx.source_service)
        binding = _binding(ctx)
    marker = _OPERATION.set(binding)
    try:
        yield grant
    finally:
        _OPERATION.reset(marker)


def assert_service_action(conn, ctx, action):
    """Run before replay too: an old key is never a generic write capability."""
    if ctx.source_service is None:
        return
    require_service(conn, ctx, write=True)
    column = "event_action_key" if action.action_type == "world_record_event" else "managed_action_key"
    if action.action_type not in {"world_record_event", "world_refresh_state"}:
        raise GovernedError("SOURCE_SERVICE_RESTRICTED", "This service cannot perform business decisions or arbitrary actions.", status=403)
    row = conn.execute(f"""SELECT import_id FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s AND {column}=%s
        ORDER BY recorded_at DESC,version DESC LIMIT 1""", (ctx.scope_id, ctx.principal_id, action.idempotency_key)).fetchone()
    if row is None:
        raise GovernedError("SOURCE_SERVICE_RESTRICTED", "The command has no persisted source import.", status=403)
    current = sources.imported(conn, ctx, row["import_id"])
    grant = ctx.source_service
    if str(current["selection_id"]) != str(grant["selection_id"]) or current["selection_version"] != grant["selection_version"]:
        raise GovernedError("SOURCE_AUTHORIZATION_CHANGED", "The command belongs to another source authorization.", status=403)
    selected = sources.selection(conn, ctx, current["selection_id"], current["selection_version"])
    item = current["payload"]["item"]
    target_id = parse_ref(item["target_ref"])["object_id"]
    from .world_app_sources_guards import assert_managed_record_source, assert_managed_task_source, target_in_choice

    if not target_in_choice(conn, ctx, selected["payload"]["choice"], target_id):
        raise GovernedError("SOURCE_SERVICE_RESTRICTED", "The source target is outside the configured scope.", status=403)
    # 服务能做哪个动作按目标所在域此刻的激活策略判（#56）：记事实本身按 scope 判权，这里补上域策略的 action_roles。
    domain = conn.execute("SELECT domain_id::text AS domain_id FROM gov_objects WHERE scope_id=%s AND object_id=%s::uuid",
                          (ctx.scope_id, target_id)).fetchone()
    db.authorize_domain(conn, ctx, domain["domain_id"], action.action_type)

    if action.action_type == "world_record_event":
        params = action.params.model_dump(mode="json", exclude_none=True)
        if params["category"] not in {"meeting", "correction"}:
            raise GovernedError("SOURCE_SERVICE_RESTRICTED", "This service records meeting facts and their own-source corrections only.", status=403)
        if params["category"] == "correction":
            recorded = conn.execute("SELECT principal_id FROM gov_world_events WHERE scope_id=%s AND event_id=%s::uuid",
                                   (ctx.scope_id, params.get("supersedes_event_id"))).fetchone()
            original = conn.execute("""SELECT * FROM gov_world_app_source_imports
                WHERE scope_id=%s AND principal_id=%s AND source_event_id=%s::uuid
                ORDER BY recorded_at DESC,version DESC LIMIT 1""", (ctx.scope_id, ctx.principal_id, params.get("supersedes_event_id"))).fetchone()
            if (recorded is None or str(recorded["principal_id"]) != ctx.principal_id
                    or original is None or original["source_item_id"] != current["source_item_id"]
                    or {key: value for key, value in original["payload"]["source"].items() if key != "service"}
                       != {key: value for key, value in current["payload"]["source"].items() if key != "service"}
                    or original["payload"]["item"]["field_key"] != item["field_key"]
                    or parse_ref(original["payload"]["item"]["target_ref"])["object_id"] != target_id):
                raise GovernedError("SOURCE_SERVICE_RESTRICTED", "A correction must retain this service's original source item and target.", status=403)
        assert_managed_record_source(conn, ctx, action)
    else:
        payload = current["payload"]
        if not payload["mapping"]["ordinary_fact"] or payload.get("managed_action_type") != "world_refresh_state":
            raise GovernedError("SOURCE_SERVICE_RESTRICTED", "Only a mapped ordinary fact can maintain Task state.", status=403)
        request = payload["task_request"]["command"]
        assert_managed_task_source(conn, ctx, action, f"event:{current['source_event_id']}",
                                   current["source_version"], request["baseline"])

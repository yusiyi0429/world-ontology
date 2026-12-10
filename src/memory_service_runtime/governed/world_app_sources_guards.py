"""Low-level source guards for actual write transactions; no route imports."""
from datetime import datetime
from uuid import UUID

from world_mcp.secret_patterns import credential_shape

from .errors import GovernedError
from . import canon
from . import world_app_sources_store as sources
from . import db
from .world_app_common import Binding, authorize_binding


def require_source_person(conn, ctx, *, write=False):
    if write:
        db.require_write(ctx)
    if ctx.principal_type == "agent":
        from .world_source_services import require_service

        return require_service(conn, ctx, write=write)
    binding = Binding(scope_id=ctx.scope_id, principal_id=ctx.principal_id)
    authorize_binding(ctx, binding)
    db._assignments(conn, ctx)
    return binding


def assert_selection_current(conn, ctx, selection_id, selection_version):
    selected = sources.selection(conn, ctx, selection_id)
    if selected["status"] != "active" or selected["version"] != selection_version:
        raise GovernedError("SOURCE_AUTHORIZATION_CHANGED", "The source choice was revoked or changed; it does not authorize a pending write.", status=403)
    return selected


def target_in_choice(conn, ctx, choice, object_id):
    """choice 是存下的选择（JSON）。点名的看 id；按域选的，在本事务里查目标此刻所在的域，新建的对象自动算进、
    挪出的不算（#22）。只认 Task、Mission，与点名清单能选的类型一样。服务两种都还要此刻在目标所在域有生效指派
    （P7，点名的见 #55）：记会议事实按 scope 判权，不加这一条，在域里被撤了角色的服务照样能记，也能拿已知 id 探出域里有什么。
    本人只能点名，按契约记事实按 scope 判权，不加这一条。"""
    named = object_id in [*choice["target_task_ids"], *choice.get("target_mission_ids", [])]
    if named and ctx.principal_type != "agent":
        return True
    domains = choice.get("target_domain_ids", [])
    if object_id is None or not (named or domains):
        return False
    row = conn.execute("""SELECT o.domain_id::text AS domain_id FROM gov_objects o
        WHERE o.scope_id=%s AND o.object_id=%s::uuid AND o.object_type IN ('Task','Mission')
          AND EXISTS (SELECT 1 FROM gov_role_assignments a
                       WHERE a.scope_id=o.scope_id AND a.principal_id=%s AND a.domain_id=o.domain_id AND a.active
                         AND a.valid_from<=clock_timestamp() AND (a.valid_to IS NULL OR a.valid_to>clock_timestamp()))""",
        (ctx.scope_id, object_id, ctx.principal_id)).fetchone()
    return row is not None and (named or row["domain_id"] in domains)


def credential_like(item) -> bool:
    """条目的 quote、field_key、value（字符串或列表）、links 里有没有像凭据的文字：只按形状认（world_mcp.secret_patterns
    的 SHAPES），订单号、提交号、对象引用这类长串不算（#62）。"""
    values = item.value if isinstance(item.value, list) else [item.value]
    return any(isinstance(text, str) and credential_shape(text) is not None
               for text in (item.quote, item.field_key, *values, *item.links))


def refuse_credential_like(items) -> None:
    """不分来源的凭据关（#62）：事件只追加、改不掉，所以挡在写入之前，碰到就整条拒收、不抹掉后收下。一批在一个事务里，
    有一条带像凭据的文字就整批不进；错误里只点名条目和 code，不回显命中的文字。本机采集走 world_app_source_capture
    的整套接收关，这一条在里面。"""
    rejected = [{"item_id": item.item_id, "item_version": item.item_version, "code": "credential_like"}
                for item in items if credential_like(item)]
    if rejected:
        raise GovernedError("SOURCE_ITEMS_REJECTED", "Some items carry credential-like text (tokens, keys, links with "
                            "passwords, private keys); remove the credentials, keep the facts, then resend the batch.",
                            status=422, details={"rejected": rejected})


def assert_source_history(choice, source_ready_at):
    if choice["version_scope"] != "authorized_increments":
        return
    history = choice.get("history")
    if not history:
        raise GovernedError("SOURCE_HISTORY_REQUIRED", "Confirm this source's actual historical interval before new transfer or writes.", status=403)
    if source_ready_at is None:
        raise GovernedError("SOURCE_HISTORY_UNVERIFIED", "The source version's actual ready time is unknown; establish its date or select an exact snapshot.", status=403)
    ready_at = datetime.fromisoformat(source_ready_at)
    if ready_at < datetime.fromisoformat(history["start_at"]) or (
            history["end_at"] is not None and ready_at >= datetime.fromisoformat(history["end_at"])):
        raise GovernedError("SOURCE_HISTORY_OUTSIDE", "The source version is outside the person's confirmed historical interval.", status=403)


def assert_selection_writable(conn, ctx, selection_id, selection_version, *, source_ready_at):
    selected = assert_selection_current(conn, ctx, selection_id, selection_version)
    descriptor = selected["payload"]["choice"]["source"]
    assert_source_history(selected["payload"]["choice"], source_ready_at)
    if descriptor["adapter"] == "tianshu-meeting-v2.sample":
        code = "SOURCE_READ_ONLY" if descriptor.get("instance") == "tk" else "SOURCE_CONTRACT_UNVERIFIED"
        raise GovernedError(code, "This Tianshu source has no enabled write contract; the original service identity restrictions remain in force.", status=403)
    return selected


def _unresolved_version(conn, ctx, current):
    other = sources.other_material_version(conn, ctx, current, include_unresolved=True)
    correction = current["payload"].get("correction")
    return other is not None and not (correction and str(other["import_id"]) == correction["import_id"])


def assert_managed_task_source(conn, ctx, action, source_event_ref, source_version, baseline=None):
    """Call only before a *new* Task write; core replay/history lookup keeps its existing current-read rules."""
    row = conn.execute("""SELECT * FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s AND managed_action_key=%s
        ORDER BY recorded_at DESC,version DESC LIMIT 1""",
        (ctx.scope_id, ctx.principal_id, action.idempotency_key)).fetchone()
    if row is None:
        return
    current = sources.imported(conn, ctx, row["import_id"])
    if current["managed_action_key"] != action.idempotency_key or current["payload"].get("source_status") in {"superseded", "revoked"}:
        raise GovernedError("SOURCE_REQUEST_CHANGED", "The managed source request has been replaced; review its current increment.", status=409)
    if current["payload"].get("source_status") == "version_unresolved" or _unresolved_version(conn, ctx, current):
        raise GovernedError("SOURCE_VERSION_UNRESOLVED", "Another source version requires reconciliation before this pending write.", status=409)
    event_id = str(UUID(source_event_ref.removeprefix("event:")))
    if str(current["source_event_id"]) != event_id or current["source_version"] != source_version:
        raise GovernedError("SOURCE_REQUEST_MISMATCH", "The action does not retain its managed source event and version.", status=409)
    assert_selection_writable(conn, ctx, current["selection_id"], current["selection_version"],
                              source_ready_at=current["payload"].get("source_ready_at"))
    target = action.target and action.target.model_dump(mode="json")
    if (current["payload"].get("managed_action_type") != action.action_type
            or current["payload"].get("managed_target") != target
            or current["payload"]["task_request"]["command"]["baseline"] != baseline
            or current["payload"].get("managed_expected_versions") != [entry.model_dump(mode="json") for entry in action.expected_versions]
            or current["payload"].get("managed_params_hash") != canon.digest(action.params.model_dump(mode="json", exclude_none=True))):
        raise GovernedError("SOURCE_REQUEST_MISMATCH", "The managed action no longer has its exact prepared parameters.", status=409)


def assert_managed_record_source(conn, ctx, action):
    """For the strict record helper's before_write; an unrelated manual fact remains unmanaged."""
    row = conn.execute("""SELECT * FROM gov_world_app_source_imports
        WHERE scope_id=%s AND principal_id=%s AND event_action_key=%s
        ORDER BY recorded_at DESC,version DESC LIMIT 1""",
        (ctx.scope_id, ctx.principal_id, action.idempotency_key)).fetchone()
    if row is None:
        return
    current = sources.imported(conn, ctx, row["import_id"])
    if current["event_action_key"] != action.idempotency_key:
        raise GovernedError("SOURCE_REQUEST_CHANGED", "The managed source record request has been replaced.", status=409)
    if current["payload"].get("source_status") in {"superseded", "revoked"}:
        raise GovernedError("SOURCE_REQUEST_CHANGED", "The managed source fact was corrected or withdrawn before this new write.", status=409)
    if current["payload"].get("source_status") == "version_unresolved" or _unresolved_version(conn, ctx, current):
        raise GovernedError("SOURCE_VERSION_UNRESOLVED", "Reconcile the source versions before recording this pending fact.", status=409)
    if current["payload"].get("source_record_reused"):
        raise GovernedError("SOURCE_ALREADY_RECORDED", "Read the original source receipt; a reconciled fact is not another write.", status=409)
    if canon.digest(action.model_dump(mode="json", exclude_none=True)) != current["payload"]["event_command_hash"]:
        raise GovernedError("SOURCE_REQUEST_MISMATCH", "The command does not retain its exact authorized source increment.", status=409)
    assert_selection_writable(conn, ctx, current["selection_id"], current["selection_version"],
                              source_ready_at=current["payload"].get("source_ready_at"))

"""Real PostgreSQL replay test for the packaged append-only migrations."""
from __future__ import annotations

import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from memory_service_app import migrate as migrate_module
from memory_service_app.migrate import MIGRATIONS_DIR, migrate
from tests.conftest import DATABASE_URL

pytestmark = [pytest.mark.db, pytest.mark.owner]


def test_packaged_migrations_replay_from_empty_database() -> None:
    database = f"world_test_{uuid.uuid4().hex[:12]}"
    admin_url = make_conninfo(
        os.environ.get("TEST_ADMIN_DATABASE_URL", DATABASE_URL), dbname="postgres"
    )
    test_url = make_conninfo(DATABASE_URL, dbname=database)
    with psycopg.connect(DATABASE_URL) as source:
        migration_owner = source.execute("SELECT current_user").fetchone()[0]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
            sql.Identifier(database), sql.Identifier(migration_owner)
        ))
    try:
        # pgvector installation needs an administrator; ordinary migrations and
        # runtime traffic continue to use separate, non-superuser identities.
        with psycopg.connect(make_conninfo(admin_url, dbname=database)) as admin:
            admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
        expected = [path.name for path in sorted(MIGRATIONS_DIR.glob("*.sql"))]
        assert expected == [
            "0001_init.sql",
            "0002_identity_uniq.sql",
            "0003_entity_normalized_name.sql",
            "0004_evals_sync_state.sql",
            "0005_context_graph.sql",
            "0006_working_memory.sql",
            "0007_memory_service_boundary.sql",
            # 0008-0014 were never used; migrate() refuses a new file below the latest applied one.
            "0015_runtime_tasks.sql",
            "0016_governed_runtime.sql",
            "0017_dri_delivery.sql",
            "0018_method_protocol.sql",
            "0019_company_composition.sql",
            "0020_execution_handover.sql",
            "0021_method_foundation.sql",
            "0022_workspace_scenes.sql",
            "0023_method_lifecycle_v02.sql",
            "0024_method_v02_binding_gate.sql",
            "0025_method_anchors_v03.sql",
            "0026_workspace_sources_v02.sql",
            "0027_method_v04.sql",
            "0028_method_v04_contract_repin.sql",
            "0028_workspace_v02_grant_repair.sql",
            "0029_method_v05.sql",
            "0030_world_v01.sql",
            "0031_world_v01_contract_repin.sql",
            "0032_world_v01_revise_repin.sql",
            "0033_world_v01_state_events_repin.sql",
            "0034_world_v01_assign_owner.sql",
            "0035_world_v01_gates_repin.sql",
            "0036_world_v01_context_packs.sql",
            "0037_append_only_grant_repair.sql",
            "0038_credential_lifecycle.sql",
            "0039_world_v02.sql",
            "0040_credential_access_level.sql",
            "0041_world_v03.sql",
            "0042_credential_usage.sql",
            "0043_credential_invites.sql",
            "0044_login_accounts.sql",
            "0045_world_app_work_items.sql",
            "0046_world_app_personal_work_items.sql",
            "0047_world_app_sources.sql",
            "0048_world_app_source_runs.sql",
            "0049_world_source_notifications.sql",
            "0050_source_notice_purpose_reads.sql",
            "0051_source_notice_snapshot_version.sql",
            "0052_source_notice_state_query_alias.sql",
            "0053_world_app_receipt_mappings.sql",
            "0054_source_notice_pending_metadata.sql",
            "0055_source_notice_execution_proof.sql",
            "0056_oauth_device_clients.sql",
            "0057_oauth_consent.sql",
            "0058_world_source_services.sql",
            "0059_world_service_source_status.sql",
            "0060_world_service_source_status_binding.sql",
            "0061_world_event_subjects.sql",
            "0062_world_event_lookup_indexes.sql",
            "0063_world_structure.sql",
            "0064_world_event_citations.sql",
            "0065_feishu_login.sql",
            "0066_scope_company_name.sql",
            "0067_worker_any_scope_task.sql",
            "0068_credentials_no_expiry.sql",
            "0069_world_read_isolation.sql",
            "0070_world_context_pack_retention.sql",
            "0071_oauth_client_metadata_documents.sql",
            "0072_login_enrollments.sql",
            "0073_external_login.sql",
            "0074_world_search_text.sql",
            "0075_world_object_aliases.sql",
        ]
        assert migrate(test_url) == expected
        assert migrate(test_url) == []
        with psycopg.connect(test_url) as conn:
            applied = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
            tables = {
                row[0]
                for row in conn.execute(
                    """SELECT table_name FROM information_schema.tables
                       WHERE table_schema='public'"""
                )
            }
        assert applied == len(expected)
        assert {
            "users",
            "wm_issue_chains",
            "context_graph_versions",
            "runtime_tasks",
            "runtime_worker_heartbeats",
            "gov_objects",
            "gov_object_revisions",
            "gov_action_receipts",
            "gov_work_item_state",
            "gov_delivery_acceptances",
            "gov_outcome_assessments",
            "gov_method_profile_revisions",
            "gov_protocol_policies",
            "gov_protocol_support_registry",
            "gov_protocol_control_events",
            "gov_object_protocol_bindings",
            # migration 0019 (A2 公司组合)
            "gov_formation_round_state",
            "gov_round_formal_submissions",
            "gov_composition_confirmations",
            "gov_mission_index",
            "gov_activation_records",
            # migration 0020 (A3 执行交接)
            "gov_execution_state",
            "gov_execution_authorities",
            "gov_acceptance_appointments",
            "gov_a3_work_item_state",
            "gov_work_receipts",
            "gov_a3_delivery_acceptances",
            "gov_a3_outcome_assessments",
            "gov_method_state_keys",
            "gov_method_problem_keys",
            "gov_method_commitments",
            "gov_world_app_source_selections",
            "gov_world_app_source_imports",
            "gov_world_app_source_runs",
            "gov_world_event_subjects",
            "gov_structure_policies",
            "gov_structure_changes",
            "gov_roster_history",
            "gov_read_policies",
            "gov_read_grants",
            "gov_read_grant_revocations",
            "gov_world_context_pack_index",
            "gov_world_context_pack_purges",
            "gov_login_enrollments",
            "gov_world_object_aliases",
        } <= tables
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s",
                (database,),
            )
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)))


# 0027/0030/0036 granted SELECT, INSERT on a new append-only table to every role
# that could read the source table; 0037 must take INSERT back from readers.
REPAIRED = {
    "gov_method_commitments": "gov_method_state",
    "gov_world_events": "gov_object_revisions",
    "gov_world_context_packs": "gov_object_revisions",
}


def _privileges(url: str, roles: tuple[str, ...]) -> dict[tuple[str, str], tuple[bool, bool]]:
    with psycopg.connect(url) as conn:
        return {
            (role, table): conn.execute(
                "SELECT has_table_privilege(%s, %s, 'SELECT'), has_table_privilege(%s, %s, 'INSERT')",
                (role, f"public.{table}", role, f"public.{table}"),
            ).fetchone()
            for role in roles
            for table in REPAIRED
        }


def test_append_only_tables_grant_insert_only_to_writers_of_the_source(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = f"world_test_{uuid.uuid4().hex[:12]}"
    reader = f"world_test_reader_{uuid.uuid4().hex[:8]}"
    writer = f"world_test_writer_{uuid.uuid4().hex[:8]}"
    admin_url = make_conninfo(
        os.environ.get("TEST_ADMIN_DATABASE_URL", DATABASE_URL), dbname="postgres"
    )
    test_url = make_conninfo(DATABASE_URL, dbname=database)
    with psycopg.connect(DATABASE_URL) as source:
        migration_owner = source.execute("SELECT current_user").fetchone()[0]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
            sql.Identifier(database), sql.Identifier(migration_owner)
        ))
        for role in (reader, writer):
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
    try:
        with psycopg.connect(make_conninfo(admin_url, dbname=database)) as admin:
            admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
        # Both roles exist before the migrations run and receive table grants the
        # way a reporting role and the runtime role would: one reads, one writes.
        with psycopg.connect(test_url) as conn:
            conn.execute(sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {}")
                         .format(sql.Identifier(reader)))
            conn.execute(sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT ON TABLES TO {}")
                         .format(sql.Identifier(writer)))

        before_repair = tmp_path / "migrations"
        before_repair.mkdir()
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name < "0037":
                (before_repair / path.name).write_bytes(path.read_bytes())
        monkeypatch.setattr(migrate_module, "MIGRATIONS_DIR", before_repair)
        migrate(test_url)
        widened = _privileges(test_url, (reader, writer))
        assert all(widened[(reader, table)] == (True, True) for table in REPAIRED)

        monkeypatch.undo()
        assert migrate(test_url)[0] == "0037_append_only_grant_repair.sql"
        repaired = _privileges(test_url, (reader, writer))
        assert {key: value for key, value in repaired.items() if key[0] == reader} == {
            (reader, table): (True, False) for table in REPAIRED
        }
        assert {key: value for key, value in repaired.items() if key[0] == writer} == {
            (writer, table): (True, True) for table in REPAIRED
        }

        # Idempotent: running the repair again changes nothing.
        with psycopg.connect(test_url) as conn:
            conn.execute((MIGRATIONS_DIR / "0037_append_only_grant_repair.sql").read_text(encoding="utf-8"))
        assert _privileges(test_url, (reader, writer)) == repaired

        # A writer really cannot insert into another scope: with its scope set to
        # one company, an event row for a different company is refused by RLS.
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(writer), sql.Identifier(migration_owner)))
        with psycopg.connect(test_url) as conn:
            conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(writer)))
            conn.execute("SELECT set_config('app.governed_scope_id', %s, true)", (str(uuid.uuid4()),))
            from memory_service_runtime.governed import db as governed_db
            governed_db.set_write_capability(conn)
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
                conn.execute(
                    """INSERT INTO gov_world_events (scope_id, kind, category, subject_refs, principal_id,
                                                      occurred_at, content, action_id)
                       VALUES (%s, 'event.recorded', 'other', '["x"]', gen_random_uuid(), now(), '{}',
                               gen_random_uuid())""",
                    (str(uuid.uuid4()),))

        # Writers stay fenced to their scope: row security is forced and every
        # repaired table checks the scope on insert.
        with psycopg.connect(test_url) as conn:
            fenced = conn.execute(
                """SELECT c.relname, c.relrowsecurity AND c.relforcerowsecurity,
                          bool_or(p.with_check LIKE '%%gov_scope_matches(scope_id)%%')
                     FROM pg_class c JOIN pg_policies p ON p.tablename = c.relname
                    WHERE c.relname = ANY(%s) GROUP BY c.relname, c.relrowsecurity, c.relforcerowsecurity""",
                (list(REPAIRED),),
            ).fetchall()
        assert sorted(fenced) == [(table, True, True) for table in sorted(REPAIRED)]
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s",
                (database,),
            )
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)))
            for role in (reader, writer):
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


# 迁移器的校验和、互斥锁与编号约束（#32 批次 E）。用临时目录里的迁移副本，不动真实文件。

def _fresh_database(admin_url: str, owner: str) -> str:
    database = f"world_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(database), sql.Identifier(owner)))
    with psycopg.connect(make_conninfo(admin_url, dbname=database)) as admin:
        admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
    return database


def _drop(admin_url: str, database: str) -> None:
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (database,))
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)))


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """一份迁移副本和一个空库；测试可以改副本，看迁移器怎么反应。"""
    admin_url = make_conninfo(os.environ.get("TEST_ADMIN_DATABASE_URL", DATABASE_URL), dbname="postgres")
    with psycopg.connect(DATABASE_URL) as source:
        owner = source.execute("SELECT current_user").fetchone()[0]
    copy = tmp_path / "migrations"
    copy.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        (copy / path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr(migrate_module, "MIGRATIONS_DIR", copy)
    database = _fresh_database(admin_url, owner)
    try:
        yield copy, make_conninfo(DATABASE_URL, dbname=database)
    finally:
        _drop(admin_url, database)


def test_0040_gives_existing_credentials_full_access_and_accepts_only_full_or_read(scratch):
    """#161：升级前签的凭证升级后都是完整权限，行为不变；访问级别只收 full 与 read。"""
    copy, url = scratch
    newest = copy / "0040_credential_access_level.sql"
    held = newest.read_bytes()
    newest.unlink()
    later = {path: path.read_bytes() for path in copy.glob("*.sql") if path.name > newest.name}
    for path in later:  # 0040 之后的迁移先拿开，按顺序补上
        path.unlink()
    migrate(url)
    scope, principal = str(uuid.uuid4()), str(uuid.uuid4())

    def control_plane(conn):
        conn.execute("SELECT set_config('app.runtime_write_capability', 'world-runtime-a1', true)")
        conn.execute("SELECT set_config('app.gov_control_plane', 'on', true)")
        conn.execute("SELECT set_config('app.governed_scope_id', %s, true)", (scope,))

    with psycopg.connect(url) as conn:
        control_plane(conn)
        conn.execute("INSERT INTO gov_scopes(scope_id, tenant_id, company_id) VALUES (%s, 'tenant', 'company')", (scope,))
        conn.execute("""INSERT INTO gov_principals(principal_id, scope_id, principal_type, display_name)
                        VALUES (%s, %s, 'agent', 'Synthetic agent')""", (principal, scope))
        conn.execute("""INSERT INTO gov_credentials(scope_id, principal_id, credential_digest, label)
                        VALUES (%s, %s, %s, 'issued before 0040')""", (scope, principal, "a" * 64))
    newest.write_bytes(held)
    assert migrate(url) == ["0040_credential_access_level.sql"]
    for path, data in later.items():
        path.write_bytes(data)
    assert migrate(url) == sorted(path.name for path in later)
    with psycopg.connect(url) as conn:
        control_plane(conn)
        assert conn.execute("SELECT access_level FROM gov_credentials WHERE scope_id=%s", (scope,)).fetchone() == ("full",)
        conn.execute("""INSERT INTO gov_credentials(scope_id, principal_id, credential_digest, access_level)
                        VALUES (%s, %s, %s, 'read')""", (scope, principal, "b" * 64))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("""INSERT INTO gov_credentials(scope_id, principal_id, credential_digest, access_level)
                            VALUES (%s, %s, %s, 'admin')""", (scope, principal, "c" * 64))


def test_0042_preserves_existing_credentials_and_does_not_invent_usage_or_recipients(scratch):
    copy, url = scratch
    newest = copy / "0042_credential_usage.sql"
    held = newest.read_bytes()
    newest.unlink()
    later = {path: path.read_bytes() for path in copy.glob("*.sql") if path.name > newest.name}
    for path in later:
        path.unlink()
    migrate(url)
    from memory_service_runtime.governed import control
    scope, principal, credential = (str(uuid.uuid4()) for _ in range(3))
    with psycopg.connect(url, row_factory=dict_row) as conn:
        control._begin(conn, scope)
        conn.execute("INSERT INTO gov_scopes(scope_id,tenant_id,company_id) VALUES (%s,%s,%s)",
                     (scope, f"migration-test-{scope}", f"migration-company-{scope}"))
        conn.execute("INSERT INTO gov_principals(principal_id,scope_id,principal_type,display_name)"
                     " VALUES (%s,%s,'agent','Synthetic historical agent')", (principal, scope))
        conn.execute("INSERT INTO gov_credentials(credential_id,scope_id,principal_id,credential_digest,access_level)"
                     " VALUES (%s,%s,%s,%s,'read')", (credential, scope, principal, "a" * 64))
    newest.write_bytes(held)
    assert migrate(url) == [newest.name] and migrate(url) == []
    for path, data in later.items():
        path.write_bytes(data)
    assert migrate(url) == sorted(path.name for path in later)
    with psycopg.connect(url, row_factory=dict_row) as conn:
        control._begin(conn, scope)
        row = conn.execute("SELECT credential_id,credential_digest,access_level,last_used_at,last_used_client,issued_to,purpose"
                           " FROM gov_credentials WHERE credential_id=%s", (credential,)).fetchone()
    assert row == {"credential_id": uuid.UUID(credential), "credential_digest": "a" * 64, "access_level": "read",
                   "last_used_at": None, "last_used_client": None, "issued_to": None, "purpose": None}


# 0041（#167）：world 0.3 的绑定门与事件约束。临时库里以控制面身份直接写行，profile 取 0.2、0.3 的正式内容。

def _as_control_plane(conn, scope: str, *, plane: bool = True) -> None:
    conn.execute("SELECT set_config('app.runtime_write_capability', 'world-runtime-a1', true)")
    conn.execute("SELECT set_config('app.gov_control_plane', %s, true)", ("on" if plane else "off",))
    conn.execute("SELECT set_config('app.governed_scope_id', %s, true)", (scope,))


def _install_profile(conn, scope: str, content: dict) -> dict:
    from psycopg.types.json import Jsonb
    conn.execute("""INSERT INTO gov_method_profile_revisions
                    (scope_id, profile_id, revision, schema_version, canonical_hash, action_contract_ref,
                     record_origin, experimental, content, installed_by, install_reason)
                    VALUES (%s,%s,%s,%s,%s,%s,'synthetic',true,%s,'test','0041 gate test')""",
                 (scope, content["profile_id"], content["revision"], content["profile_core_schema_version"],
                  content["canonical_hash"], Jsonb(content["action_contract_ref"]), Jsonb(content)))
    return content


def _bind(conn, scope: str, object_id: str, version: int, profile: dict) -> None:
    conn.execute("""INSERT INTO gov_object_protocol_bindings
                    (scope_id, object_id, binding_version, protocol_id, contract_version, profile_id,
                     profile_revision, profile_canonical_hash, record_origin, registered_by)
                    VALUES (%s,%s,%s,'world',%s,%s,%s,%s,'synthetic','test')""",
                 (scope, object_id, version, "world/" + profile["action_contract_ref"]["revision"],
                  profile["profile_id"], profile["revision"], profile["canonical_hash"]))


def _world_scope(conn) -> tuple[str, str]:
    scope, domain = str(uuid.uuid4()), str(uuid.uuid4())
    _as_control_plane(conn, scope)
    conn.execute("INSERT INTO gov_scopes(scope_id, tenant_id, company_id) VALUES (%s, %s, 'company')",
                 (scope, f"tenant-{scope}"))
    conn.execute("INSERT INTO gov_domains(domain_id, scope_id, name) VALUES (%s, %s, 'world')", (domain, scope))
    return scope, domain


def _world_object(conn, scope: str, domain: str, profile: dict) -> str:
    object_id = str(uuid.uuid4())
    conn.execute("""INSERT INTO gov_objects(object_id, scope_id, domain_id, object_type, lifecycle_status)
                    VALUES (%s, %s, %s, 'Task', 'draft')""", (object_id, scope, domain))
    _bind(conn, scope, object_id, 1, profile)
    return object_id


def test_0041_binds_world_0_3_and_rebinds_world_objects_only_from_0_2_to_0_3(scratch):
    """ADR-0011 决定 2：控制面把 0.2 的对象追加绑定到 0.3，版本号连续；别的重绑、跳号、哈希不符、控制面关着都拒。"""
    from memory_service_runtime.governed import world_v02_profile, world_v03_profile
    _, url = scratch
    migrate(url)
    with psycopg.connect(url) as conn:
        scope, domain = _world_scope(conn)
        v02 = _install_profile(conn, scope, world_v02_profile.content())
        v03 = _install_profile(conn, scope, world_v03_profile.content())
        forged_ref = {**v03["action_contract_ref"], "content_sha256": "0" * 64}
        forged = _install_profile(conn, scope, {**v03, "revision": "0.3.0-forged", "canonical_hash": "f" * 64,
                                                "action_contract_ref": forged_ref})
        upgraded = _world_object(conn, scope, domain, v02)  # 第 1 版 0.2 绑定照旧接受
        native = _world_object(conn, scope, domain, v03)  # 升级后新建的对象直接绑 0.3
        _bind(conn, scope, upgraded, 2, v03)
        refused = {"back to 0.2": (upgraded, 3, v02), "same contract": (_world_object(conn, scope, domain, v02), 2, v02),
                   "skipped version": (_world_object(conn, scope, domain, v02), 3, v03),
                   "forged hash": (_world_object(conn, scope, domain, v02), 2, forged),
                   "rebinding a 0.3 object": (native, 2, v03)}
        for name, (object_id, version, profile) in refused.items():
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                _bind(conn, scope, object_id, version, profile)
        with pytest.raises(psycopg.errors.CheckViolation, match="world 0.3 requires"), conn.transaction():
            _world_object(conn, scope, domain, forged)
        plain = _world_object(conn, scope, domain, v02)
    with psycopg.connect(url) as conn:
        _as_control_plane(conn, scope, plane=False)
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="control plane"):
            _bind(conn, scope, plain, 2, v03)
    with psycopg.connect(url) as conn:
        _as_control_plane(conn, scope)
        rows = conn.execute("""SELECT object_id::text, binding_version, contract_version
                                 FROM gov_object_protocol_bindings WHERE scope_id=%s AND object_id = ANY(%s)
                                ORDER BY object_id, binding_version""",
                            (scope, [upgraded, native, plain])).fetchall()
    assert sorted(rows) == sorted([(upgraded, 1, "world/0.2"), (upgraded, 2, "world/0.3"),
                                   (native, 1, "world/0.3"), (plain, 1, "world/0.2")])


def test_0041_accepts_0_3_events_and_holds_0_2_rows_to_their_kinds(scratch):
    """事件约束接受 0.3 的行与 0.3 的事件种类；0.2 的行不因共用的种类清单变宽而放宽（契约 0.3 第 8 节）。"""
    _, url = scratch
    migrate(url)
    with psycopg.connect(url) as conn:
        scope, _ = _world_scope(conn)
        person, delegate = str(uuid.uuid4()), str(uuid.uuid4())
        for principal, name in ((person, "Synthetic DRI"), (delegate, "Synthetic delegate")):
            conn.execute("""INSERT INTO gov_principals(principal_id, scope_id, principal_type, display_name)
                            VALUES (%s, %s, 'human', %s)""", (principal, scope, name))

        def event(version, kind, *, outcome=None, supersedes=None, on_behalf=False):
            return conn.execute(
                """INSERT INTO gov_world_events(scope_id, kind, outcome, subject_refs, principal_id, occurred_at,
                                                recorded_at, action_id, supersedes_event_id, contract_version,
                                                on_behalf_of, external_record_id, external_confirmed_at)
                   VALUES (%s,%s,%s,'["subject"]',%s,now(),now(),gen_random_uuid(),%s,%s,%s,%s,%s)
                   RETURNING event_id""",
                (scope, kind, outcome, person, supersedes, version, delegate if on_behalf else None,
                 "external-1" if on_behalf else None, "2020-01-01T00:00:00Z" if on_behalf else None)).fetchone()[0]

        done = event("world/0.3", "complete")
        event("world/0.3", "complete", outcome="withdrawn", supersedes=done)
        for kind in ("plan.confirmed", "checkpoint_change.confirmed", "task_change.confirmed", "reconfirm"):
            event("world/0.3", kind)
        event("world/0.3", "object.created", on_behalf=True)  # 0.3 加了「建对象」族
        event("world/0.2", "accept")
        refused = [("world/0.3", "accept", {}), ("world/0.3", "reject", {}),
                   ("world/0.3", "plan.confirmed", {"outcome": "withdrawn", "supersedes": done}),
                   ("world/0.2", "complete", {}), ("world/0.2", "object.created", {"on_behalf": True}),
                   ("world/0.4", "complete", {})]
        for version, kind, extra in refused:
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                event(version, kind, **extra)
        conn.rollback()  # 回执外键在提交时才查，这里不提交


def test_every_applied_migration_records_the_sha256_of_its_file(scratch):
    copy, url = scratch
    migrate(url)
    with psycopg.connect(url) as conn:
        recorded = dict(conn.execute("SELECT name, sha256 FROM schema_migrations").fetchall())
    import hashlib
    assert recorded == {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in copy.glob("*.sql")}


def test_an_applied_migration_whose_file_changed_stops_the_run(scratch):
    copy, url = scratch
    migrate(url)
    changed = copy / "0030_world_v01.sql"
    changed.write_text(changed.read_text(encoding="utf-8") + "\n-- edited after it was applied\n", encoding="utf-8")
    (copy / "9999_after_the_edit.sql").write_text("CREATE TABLE after_the_edit(x int);\n", encoding="utf-8")
    with pytest.raises(migrate_module.MigrationError, match="0030_world_v01.sql"):
        migrate(url)
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT to_regclass('after_the_edit')").fetchone()[0] is None


def test_a_new_duplicate_number_is_refused_before_anything_is_applied(scratch):
    copy, url = scratch
    (copy / "0035_duplicate_number.sql").write_text("CREATE TABLE duplicate_number(x int);\n", encoding="utf-8")
    with pytest.raises(migrate_module.MigrationError, match="0035"):
        migrate(url)
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is None


def test_a_new_file_that_sorts_before_the_latest_applied_is_refused(scratch):
    copy, url = scratch
    migrate(url)
    (copy / "0010_merged_late.sql").write_text("CREATE TABLE merged_late(x int);\n", encoding="utf-8")
    (copy / "9999_after_it.sql").write_text("CREATE TABLE after_it(x int);\n", encoding="utf-8")
    with pytest.raises(migrate_module.MigrationError, match="0010_merged_late.sql.*下一个未用的编号"):
        migrate(url)
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT to_regclass('merged_late'), to_regclass('after_it')").fetchone() == (None, None)


def test_concurrent_runs_apply_each_migration_once(scratch):
    copy, url = scratch
    import threading
    results, errors = [], []

    def run():
        try:
            results.append(migrate(url))
        except Exception as exc:  # noqa: BLE001 — the assertion below reports it
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert errors == []
    assert sorted(len(applied) for applied in results) == [0, 0, len(list(copy.glob("*.sql")))]


def test_rows_recorded_by_the_old_runner_get_their_sha256_backfilled(scratch):
    copy, url = scratch
    migrate(url)
    with psycopg.connect(url) as conn:
        conn.execute("ALTER TABLE schema_migrations DROP COLUMN sha256")
    assert migrate(url) == []
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE sha256 IS NULL").fetchone()[0] == 0


# 0061（需求 A5）：按对象查事件走 gov_world_event_subjects 的 btree。回填历史事件、触发器管新事件。

def _seed_event(conn, scope: str, principal: str, subject_refs: list, *, kind: str = "object.created",
                content: dict | None = None) -> str:
    from psycopg.types.json import Jsonb
    receipt = str(uuid.uuid4())
    conn.execute("""INSERT INTO gov_action_receipts (receipt_id, scope_id, principal_id, idempotency_key, request_hash,
                                                      action_type, auth_epoch, result, object_versions)
                    VALUES (%s,%s,%s,%s,%s,'world_create_object',1,'{}','[]')""",
                 (receipt, scope, principal, f"event-subjects-{uuid.uuid4().hex}", "d" * 64))
    return str(conn.execute(
        """INSERT INTO gov_world_events (scope_id, kind, subject_refs, principal_id, occurred_at, recorded_at,
                                         action_id, contract_version, content)
           VALUES (%s,%s,%s,%s,now(),now(),%s,'world/0.3',%s) RETURNING event_id""",
        (scope, kind, Jsonb(subject_refs), principal, receipt, content and Jsonb(content))).fetchone()[0])


def _subject_rows(url: str, scope: str) -> set[tuple[str, int, str]]:
    with psycopg.connect(url) as conn:
        _as_control_plane(conn, scope)
        return {(str(row[0]), row[1], row[2]) for row in conn.execute(
            "SELECT event_id, ordinal, object_id FROM gov_world_event_subjects WHERE scope_id=%s", (scope,))}


def test_0061_backfills_event_subjects_and_the_trigger_keeps_them(scratch):
    """历史事件每个带字符串 object_id 的主体项回填一行，ordinal 是项在 subject_refs 里的下标；事件引用、纯字符串、
    object_id 不是字符串的项不入表。之后的新事件由触发器在同一事务里写，回滚时一起回滚；表只追加，并受 scope 栅栏。"""
    copy, url = scratch
    held = {path: path.read_bytes() for path in copy.glob("*.sql") if path.name >= "0061"}
    for path in held:
        path.unlink()
    migrate(url)
    first, second, third = (str(uuid.uuid4()) for _ in range(3))
    pin = lambda object_id, **more: {"object_id": object_id, "object_version": 1, **more}  # noqa: E731
    with psycopg.connect(url) as conn:
        scope, _ = _world_scope(conn)
        principal = str(uuid.uuid4())
        conn.execute("""INSERT INTO gov_principals(principal_id, scope_id, principal_type, display_name)
                        VALUES (%s,%s,'human','Synthetic recorder')""", (principal, scope))
        one = _seed_event(conn, scope, principal, [pin(first)])
        two = _seed_event(conn, scope, principal, [pin(second, component="issue-1"), pin(first)])
        odd = _seed_event(conn, scope, principal,
                          [{"event_id": str(uuid.uuid4())}, pin(third), "plain", {"object_id": 7}, pin(first)])
        _seed_event(conn, scope, principal, ["only a string"])
    for path, data in held.items():
        path.write_bytes(data)
    assert migrate(url) == sorted(path.name for path in held)
    assert _subject_rows(url, scope) == {
        (one, 0, first), (two, 0, second), (two, 1, first), (odd, 1, third), (odd, 4, first)}

    with psycopg.connect(url) as conn:
        _as_control_plane(conn, scope)
        later = _seed_event(conn, scope, principal, [pin(third), pin(second)])
        assert conn.execute("SELECT count(*) FROM gov_world_event_subjects WHERE event_id=%s", (later,)).fetchone()[0] == 2
        conn.commit()
        _as_control_plane(conn, scope)
        rolled_back = _seed_event(conn, scope, principal, [pin(first)])
        conn.rollback()
    with psycopg.connect(url) as conn:
        _as_control_plane(conn, scope)
        assert conn.execute("SELECT count(*) FROM gov_world_event_subjects WHERE event_id=%s",
                            (rolled_back,)).fetchone()[0] == 0
    assert {row for row in _subject_rows(url, scope) if row[0] == later} == {(later, 0, third), (later, 1, second)}

    for statement in ("UPDATE gov_world_event_subjects SET object_id='x' WHERE scope_id=%s",
                      "DELETE FROM gov_world_event_subjects WHERE scope_id=%s"):
        with psycopg.connect(url) as conn:
            _as_control_plane(conn, scope)
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState,
                               match="append-only table gov_world_event_subjects rejects"):
                conn.execute(statement, (scope,))
    with psycopg.connect(url) as conn:
        _as_control_plane(conn, str(uuid.uuid4()), plane=False)  # 另一个 scope 的栅栏
        assert conn.execute("SELECT count(*) FROM gov_world_event_subjects WHERE scope_id=%s", (scope,)).fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
            conn.execute("INSERT INTO gov_world_event_subjects (scope_id, event_id, ordinal, object_id) VALUES (%s,%s,0,'x')",
                         (scope, one))


# 0064（需求 A15）：事件被哪些事件引用，走 gov_world_event_citations 的 btree。回填历史事件、触发器管新事件。

def _citation_rows(url: str, scope: str) -> set[tuple[str, str]]:
    with psycopg.connect(url) as conn:
        _as_control_plane(conn, scope)
        return {(str(row[0]), row[1]) for row in conn.execute(
            "SELECT event_id, cited_event_id FROM gov_world_event_citations WHERE scope_id=%s", (scope,))}


def test_0064_backfills_event_citations_and_the_trigger_keeps_them(scratch):
    """历史事件 content.refs 里每个字符串 event_id 回填一行，重复引用只记一行；对象引用、event_id 不是字符串的项、
    没有 content 或 refs 不是数组的事件不入表。之后的新事件由触发器写；表只追加，并受 scope 栅栏。"""
    copy, url = scratch
    held = {path: path.read_bytes() for path in copy.glob("*.sql") if path.name >= "0064"}
    for path in held:
        path.unlink()
    migrate(url)
    pin = {"object_id": str(uuid.uuid4()), "object_version": 1}
    with psycopg.connect(url) as conn:
        scope, _ = _world_scope(conn)
        principal = str(uuid.uuid4())
        conn.execute("""INSERT INTO gov_principals(principal_id, scope_id, principal_type, display_name)
                        VALUES (%s,%s,'human','Synthetic recorder')""", (principal, scope))
        original = _seed_event(conn, scope, principal, [pin])
        other = _seed_event(conn, scope, principal, [pin], content={"text": "x", "refs": []})
        note = _seed_event(conn, scope, principal, [pin], content={
            "text": "代录说明", "refs": [{"event_id": original}, pin, {"event_id": original}, {"event_id": 7},
                                          {"event_id": other}]})
        _seed_event(conn, scope, principal, [pin], content={"text": "y", "refs": {"event_id": other}})
    for path, data in held.items():
        path.write_bytes(data)
    assert migrate(url) == sorted(path.name for path in held)
    assert _citation_rows(url, scope) == {(note, original), (note, other)}

    with psycopg.connect(url) as conn:
        _as_control_plane(conn, scope)
        later = _seed_event(conn, scope, principal, [pin], content={"text": "补充", "refs": [{"event_id": note}]})
    assert _citation_rows(url, scope) == {(note, original), (note, other), (later, note)}

    for statement in ("UPDATE gov_world_event_citations SET cited_event_id='x' WHERE scope_id=%s",
                      "DELETE FROM gov_world_event_citations WHERE scope_id=%s"):
        with psycopg.connect(url) as conn:
            _as_control_plane(conn, scope)
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState,
                               match="append-only table gov_world_event_citations rejects"):
                conn.execute(statement, (scope,))
    with psycopg.connect(url) as conn:
        _as_control_plane(conn, str(uuid.uuid4()), plane=False)
        assert conn.execute("SELECT count(*) FROM gov_world_event_citations WHERE scope_id=%s", (scope,)).fetchone()[0] == 0


# 0063（ADR-0022）：名册历史与写入栅栏。触发器以写入方自己的身份读策略、变更表、写历史表，所以迁移要给已能写身份表的
# 角色补上这几张表的权限；只读身份表的角色什么都不加。

def test_0063_grants_history_to_writers_of_the_identity_tables_and_records_their_writes(scratch):
    copy, url = scratch
    held = {path: path.read_bytes() for path in copy.glob("*.sql") if path.name >= "0063"}
    for path in held:
        path.unlink()
    migrate(url)
    reader, writer = (f"world_test_{kind}_{uuid.uuid4().hex[:8]}" for kind in ("reader", "writer"))
    admin_url = make_conninfo(os.environ.get("TEST_ADMIN_DATABASE_URL", DATABASE_URL), dbname="postgres")
    with psycopg.connect(DATABASE_URL) as source:
        owner = source.execute("SELECT current_user").fetchone()[0]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        for role in (reader, writer):
            admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(writer), sql.Identifier(owner)))
    try:
        with psycopg.connect(url) as conn:
            conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(sql.Identifier(reader)))
            conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON gov_principals, gov_role_assignments, gov_domains TO {}")
                         .format(sql.Identifier(writer)))
            scope, domain = _world_scope(conn)
            principal = str(uuid.uuid4())
            conn.execute("""INSERT INTO gov_principals(principal_id, scope_id, principal_type, display_name)
                            VALUES (%s,%s,'human','Synthetic newcomer')""", (principal, scope))
        for path, data in held.items():
            path.write_bytes(data)
        assert migrate(url) == sorted(path.name for path in held)

        with psycopg.connect(url) as conn:
            granted = {(role, table, verb): conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                                         (role, f"public.{table}", verb)).fetchone()[0]
                       for role in (reader, writer)
                       for table in ("gov_structure_policies", "gov_structure_changes", "gov_roster_history")
                       for verb in ("SELECT", "INSERT")}
        assert {key for key, value in granted.items() if value} == {
            (writer, "gov_structure_policies", "SELECT"), (writer, "gov_structure_changes", "SELECT"),
            (writer, "gov_roster_history", "INSERT")}

        assignment = str(uuid.uuid4())
        with psycopg.connect(url) as conn:
            conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(writer)))
            conn.execute("SELECT set_config('app.governed_scope_id', %s, true)", (scope,))
            conn.execute("""INSERT INTO gov_role_assignments(assignment_id, scope_id, principal_id, domain_id, role)
                            VALUES (%s,%s,%s,%s,'IC')""", (assignment, scope, principal, domain))
        with psycopg.connect(url) as conn:
            _as_control_plane(conn, scope)
            rows = conn.execute("SELECT table_name, row_id, op, old_row, new_row->>'role', change_id"
                                " FROM gov_roster_history WHERE scope_id=%s", (scope,)).fetchall()
        assert [(table, str(row_id), op, old, role, change) for table, row_id, op, old, role, change in rows] == [
            ("gov_role_assignments", assignment, "INSERT", None, "IC", None)]
    finally:
        _drop(admin_url, conninfo_to_dict(url)["dbname"])  # 角色在库里有权限，先删库才删得掉角色
        with psycopg.connect(admin_url, autocommit=True) as admin:
            for role in (reader, writer):
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))

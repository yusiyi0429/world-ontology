#!/usr/bin/env python3
"""Create least-privilege database roles and grant Runtime table access.

两种部署共用这一个文件（ADR-0019）：
- 自带库（compose.yaml）：prepare、grants、verify 都用容器里超级用户的 POSTGRES_ADMIN_URL；
- 外接库（compose.external.yaml）：没有超级用户。建库建身份由数据库负责人做，这里只用
  POSTGRES_MIGRATION_URL（迁移身份、库属主）跑 grants、verify，用三个身份跑 preflight，
  用 POSTGRES_BACKUP_URL（BYPASSRLS、默认只读）跑 fingerprint。期望的主机、库名和身份由部署写定的
  POSTGRES_EXPECTED_* 给出，不从连接串里推。任何输出都不带连接串、密码和库里的行。
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict


IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
MUTABLE_GOV_TABLES = {
    "gov_scopes", "gov_principals", "gov_credentials", "gov_role_assignments",
    "gov_objects", "gov_feedback_state", "gov_work_item_state",
    "gov_formation_round_state", "gov_round_formal_submissions",
    "gov_execution_state", "gov_a3_work_item_state", "gov_method_state",
    "gov_method_strategy_heads", "gov_method_runs",
}
CONTROL_PLANE_TABLES = {
    "gov_method_profile_revisions", "gov_protocol_policies",
    "gov_protocol_support_registry", "gov_protocol_control_events",
    "gov_method_agent_bindings",
    "gov_world_source_services",
    "gov_credential_invites", "runtime_credential_claim_limits",
    "gov_login_accounts", "gov_login_account_principals", "gov_login_tickets",
    "gov_oauth_clients", "gov_oauth_codes", "gov_login_secrets",
    "gov_login_feishu_links", "gov_login_feishu_states", "gov_login_enrollments",
    "gov_login_external_links", "gov_login_external_states", "gov_login_external_holds",
    "gov_structure_policies",
    "gov_read_policies", "gov_read_grants", "gov_read_grant_revocations",
    "gov_world_context_pack_purges",
}
# SECURITY DEFINER entry points the API role may execute (0043 invite claim; 0044 login, ADR-0017;
# 0056 OAuth token revocation; 0057 consent for non-loopback redirects, #311; 0065 Feishu login, ADR-0023;
# 0071 Client ID Metadata Documents, #42; 0072 first use and opening a login, ADR-0022 decision six;
# 0073 Google and Microsoft login and first use, ADR-0032).
APP_FUNCTIONS = (
    "gov_claim_credential(text,text,text)",
    "gov_login_salt(text)", "gov_login_setup(text,text,text,text,text)", "gov_login_check(text,text,text,text)",
    "gov_oauth_authorize(text,uuid,text,text,boolean,text,text,text)", "gov_oauth_code(text)",
    "gov_oauth_exchange(text,text,text,text)", "gov_oauth_client(text)", "gov_oauth_register(text,jsonb,text)",
    "gov_oauth_revoke(text,text)",
    "gov_oauth_consent_prepare(text,uuid,text,text,boolean,text,text,text,text)",
    "gov_oauth_consent_allow(text,uuid,text,text,boolean,text,text,text,text)", "gov_oauth_consent_deny(text)",
    "gov_oauth_cimd_upsert(text,jsonb,integer)", "gov_oauth_cimd_client(text)",
    "gov_login_change_password(text,text,text,text,text,text)",
    "gov_login_feishu_start(text,jsonb,text)", "gov_login_feishu_open(text,text)",
    "gov_login_feishu(text,text,text,text,text,text)",
    "gov_login_enroll(text,text,text,text,text,text)", "gov_login_enrollment_link(uuid,uuid,text,text,text)",
    "gov_login_external_start(text,text,text,jsonb,text)", "gov_login_external_open(text,text,text)",
    "gov_login_external(text,text,text,text,text,text,text)", "gov_login_external_link(text,text,text)",
    "gov_login_enroll_external(text,text,text,text,text)",
    "gov_source_notice_oauth_claim(text)", "gov_source_notice_oauth_result(text,uuid,jsonb)",
    "gov_source_notice_binding_confirm(uuid,uuid,uuid,jsonb)", "gov_source_notice_task_context(uuid,uuid)",
    "gov_source_notice_task_append(uuid,uuid,integer,jsonb,uuid)",
    "gov_source_notice_read_context(uuid,uuid)", "gov_source_notice_read(text,uuid,text,integer)",
    "gov_source_notice_execution_proof(text,text,uuid)",
    "gov_world_service_source_status(uuid)",
)
RUNTIME_TABLES = {"runtime_tasks", "runtime_worker_heartbeats"}


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"MISSING_ENV:{name}")
    return value


def identifier(name: str) -> str:
    value = required(name)
    if not IDENTIFIER.fullmatch(value):
        raise RuntimeError(f"INVALID_IDENTIFIER:{name}")
    return value


def expected_privileges(table: str) -> set[str]:
    if table == "schema_migrations" or table in CONTROL_PLANE_TABLES:
        return {"SELECT"}
    if table in RUNTIME_TABLES or table in MUTABLE_GOV_TABLES:
        return {"SELECT", "INSERT", "UPDATE"}
    if table.startswith("gov_"):
        return {"SELECT", "INSERT"}
    return {"SELECT", "INSERT", "UPDATE", "DELETE"}


def _present_functions(conn) -> list[str]:
    """APP_FUNCTIONS that the applied migrations have created (older schemas lack the later ones)."""
    return [signature for signature in APP_FUNCTIONS
            if conn.execute("SELECT to_regprocedure(%s) IS NOT NULL", (f"public.{signature}",)).fetchone()[0]]


def grant_credential_claim(conn, app: str) -> None:
    for signature in _present_functions(conn):
        conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION public." + signature + " TO {}").format(sql.Identifier(app)))


def verify_credential_claim(conn, app: str) -> None:
    for signature in _present_functions(conn):
        row = conn.execute("""SELECT has_function_privilege(%s,p.oid,'EXECUTE'),
            NOT EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
                        WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
            FROM pg_proc p WHERE p.oid=%s::regprocedure""", (app, f"public.{signature}")).fetchone()
        if not all(row):
            raise RuntimeError("CREDENTIAL_CLAIM_FUNCTION_PRIVILEGE_DIVERGED"
                               + ("" if signature.startswith("gov_claim_credential(") else f":{signature}"))


def prepare() -> dict:
    database = identifier("POSTGRES_DB")
    owner = identifier("POSTGRES_OWNER_USER")
    app = identifier("POSTGRES_APP_USER")
    passwords = {
        owner: required("POSTGRES_OWNER_PASSWORD"),
        app: required("POSTGRES_APP_PASSWORD"),
    }
    with psycopg.connect(required("POSTGRES_ADMIN_URL"), autocommit=True) as conn:
        for role, password in passwords.items():
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
            verb = "ALTER" if exists else "CREATE"
            conn.execute(sql.SQL(
                verb + " ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB "
                "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            ).format(sql.Identifier(role), sql.Literal(password)))
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
            sql.Identifier(database), sql.Identifier(owner)))
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(
            sql.Identifier(database)))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(
            sql.Identifier(database), sql.Identifier(owner), sql.Identifier(app)))
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(
            sql.Identifier(owner)))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
            sql.Identifier(app)))
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    return {"ok": True, "operation": "prepare", "roles": 2, "extension": "vector"}


def grants() -> dict:
    app = identifier("POSTGRES_APP_USER")
    counts = {"control_read_only": 0, "governed_mutable": 0,
              "governed_append_only": 0, "runtime_mutable": 0, "legacy_mutable": 0}
    with _grant_connection() as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
        ).fetchall()]
        if "schema_migrations" not in tables or not any(t.startswith("gov_") for t in tables):
            raise RuntimeError("MIGRATIONS_NOT_APPLIED")
        for table in tables:
            relation = sql.Identifier("public", table)
            conn.execute(sql.SQL("REVOKE ALL ON TABLE {} FROM {}").format(
                relation, sql.Identifier(app)))
            privileges = expected_privileges(table)
            conn.execute(sql.SQL("GRANT " + ", ".join(sorted(privileges)) + " ON TABLE {} TO {}").format(
                relation, sql.Identifier(app)))
            if table in CONTROL_PLANE_TABLES or table == "schema_migrations":
                counts["control_read_only"] += 1
            elif table in RUNTIME_TABLES:
                counts["runtime_mutable"] += 1
            elif table in MUTABLE_GOV_TABLES:
                counts["governed_mutable"] += 1
            elif table.startswith("gov_"):
                counts["governed_append_only"] += 1
            else:
                counts["legacy_mutable"] += 1
        conn.execute(sql.SQL(
            "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}"
        ).format(sql.Identifier(app)))
        grant_credential_claim(conn, app)
    return {"ok": True, "operation": "grants", "tables": len(tables), **counts}


def verify() -> dict:
    app = identifier("POSTGRES_APP_USER")
    with _grant_connection() as conn:
        role = conn.execute(
            "SELECT rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication "
            "FROM pg_roles WHERE rolname=%s", (app,),
        ).fetchone()
        if role is None or any(role):
            raise RuntimeError("APP_ROLE_PRIVILEGED")
        owned = conn.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname NOT IN ('pg_catalog','information_schema') "
            "AND pg_get_userbyid(c.relowner)=%s", (app,),
        ).fetchone()[0]
        if owned:
            raise RuntimeError("APP_ROLE_OWNS_OBJECTS")
        tables = [row[0] for row in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
        ).fetchall()]
        verbs = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
        for table in tables:
            actual = {
                verb for verb in verbs
                if conn.execute("SELECT has_table_privilege(%s,%s,%s)",
                                (app, f"public.{table}", verb)).fetchone()[0]
            }
            if actual != expected_privileges(table):
                raise RuntimeError(f"APP_TABLE_PRIVILEGE_DIVERGED:{table}")
        rls = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE relrowsecurity AND relforcerowsecurity) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p') AND c.relname LIKE 'gov_%'"
        ).fetchone()
        if not rls[0] or rls[0] != rls[1]:
            raise RuntimeError("GOVERNED_RLS_NOT_FORCED")
        verify_credential_claim(conn, app)
    return {"ok": True, "operation": "verify", "tables": len(tables),
            "governed_rls_forced": rls[0], "app_role_unprivileged": True}


# ---------------------------------------------------------------------------
# 外接库（ADR-0019）：期望身份、连接串核对、连上后核身份
# ---------------------------------------------------------------------------

# 三个身份各自的连接串变量、期望身份变量（都由 compose.external.yaml 从 .env 显式传进来）。
IDENTITIES = {
    "app": ("POSTGRES_APP_URL", "POSTGRES_EXPECTED_ROLE_APP"),
    "migration": ("POSTGRES_MIGRATION_URL", "POSTGRES_EXPECTED_ROLE_MIGRATION"),
    "backup": ("POSTGRES_BACKUP_URL", "POSTGRES_EXPECTED_ROLE_BACKUP"),
}
# 连接串里只许出现这些参数：别的（options、hostaddr、service、target_session_attrs……）能改主机、
# 会话或 TLS 行为，不该藏在连接串里。
ALLOWED_URL_PARAMS = {"host", "port", "dbname", "user", "password", "sslmode", "sslrootcert", "connect_timeout"}
# 备份与 db_backup.sh 解析连接串要求的写法：postgresql://身份:字母数字密码@主机:端口/库名[?sslmode=…&sslrootcert=…]
URL_SHAPE = re.compile(
    r"^postgresql://[a-z][a-z0-9_]{0,62}:[A-Za-z0-9]+@[A-Za-z0-9.-]+:[0-9]{1,5}/[a-z][a-z0-9_]{0,62}"
    r"(\?(sslmode|sslrootcert)=[A-Za-z0-9_./-]+(&(sslmode|sslrootcert)=[A-Za-z0-9_./-]+)?)?$"
)
PLACEHOLDER = re.compile(r"CHANGE_ME|__[A-Z_]+__")


class PreflightFailed(RuntimeError):
    """预检有不符合的项：只带项名，不带任何值。"""

    def __init__(self, problems: list[str], report: dict) -> None:
        super().__init__("PREFLIGHT_FAILED:" + ",".join(problems))
        self.problems = problems
        self.report = report


def _expected(kind: str) -> dict[str, str]:
    """部署写定的期望：主机、端口、库名、这个身份的用户名。"""
    return {
        "host": required("POSTGRES_EXPECTED_HOST"),
        "port": required("POSTGRES_EXPECTED_PORT"),
        "dbname": identifier("POSTGRES_EXPECTED_DB"),
        "user": identifier(IDENTITIES[kind][1]),
    }


def url_problems(kind: str, url: str, expected: dict[str, str]) -> list[str]:
    """连接串本身的问题（不连库）：占位、写法、多余参数、主机端口库名用户名与期望不一致。"""
    if PLACEHOLDER.search(url):
        return [f"{kind}_url_placeholder"]
    problems = [] if URL_SHAPE.fullmatch(url) else [f"{kind}_url_shape"]
    try:
        params = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        return problems or [f"{kind}_url_shape"]
    problems += [f"{kind}_url_param:{name}" for name in sorted(set(params) - ALLOWED_URL_PARAMS)]
    for key in ("host", "port", "dbname", "user"):
        if str(params.get(key, "")) != expected[key]:
            problems.append(f"{kind}_url_{key}")
    return problems


def _connect_as(kind: str, **kwargs) -> psycopg.Connection:
    """按身份连库并立刻核 current_database()、current_user、session_user；对不上就关掉连接、报项名。"""
    url_name = IDENTITIES[kind][0]
    url = required(url_name)
    expected = _expected(kind)
    problems = url_problems(kind, url, expected)
    if problems:
        raise RuntimeError("DATABASE_URL_DIVERGED:" + ",".join(problems))
    conn = psycopg.connect(url, connect_timeout=int(os.environ.get("DB_CONNECT_TIMEOUT", "5")), **kwargs)
    got = conn.execute("SELECT current_database(), current_user, session_user").fetchone()
    conn.rollback()
    if got != (expected["dbname"], expected["user"], expected["user"]):
        conn.close()
        raise RuntimeError(f"DATABASE_IDENTITY_MISMATCH:{kind}")
    return conn


def _grant_connection() -> psycopg.Connection:
    """grants、verify 的连接：外接库用迁移身份（POSTGRES_MIGRATION_URL），自带库用超级用户（POSTGRES_ADMIN_URL）。

    两个都给了就拒绝：分不清这一次该用哪个身份。迁移身份是库属主、拥有全部表、序列和 SECURITY DEFINER 函数，
    所以能重授应用身份的权限；verify 只读系统目录和 has_*_privilege。
    """
    migration = os.environ.get("POSTGRES_MIGRATION_URL", "").strip()
    admin = os.environ.get("POSTGRES_ADMIN_URL", "").strip()
    if migration and admin:
        raise RuntimeError("AMBIGUOUS_GRANT_IDENTITY")
    if migration:
        conn = _connect_as("migration")
        owner = conn.execute(
            "SELECT pg_get_userbyid(datdba) = current_user FROM pg_database WHERE datname = current_database()"
        ).fetchone()[0]
        conn.rollback()
        if not owner:
            conn.close()
            raise RuntimeError("MIGRATION_ROLE_NOT_DATABASE_OWNER")
        return conn
    return psycopg.connect(required("POSTGRES_ADMIN_URL"))


ROLE_FLAGS = ("rolsuper", "rolbypassrls", "rolcreatedb", "rolcreaterole", "rolreplication")


def _role(conn) -> dict:
    row = conn.execute("SELECT " + ",".join(ROLE_FLAGS) + " FROM pg_roles WHERE rolname=current_user").fetchone()
    return dict(zip(ROLE_FLAGS, row))


def _owned_objects(conn) -> int:
    """当前身份在本库里拥有的关系、函数、schema、类型个数（系统 schema 除外）。"""
    return conn.execute("""
        SELECT (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                 WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND c.relowner=r.oid)
             + (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                 WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND p.proowner=r.oid)
             + (SELECT count(*) FROM pg_namespace n WHERE n.nspowner=r.oid)
             + (SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
                 WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND t.typowner=r.oid)
          FROM pg_roles r WHERE r.rolname=current_user""").fetchone()[0]


def _is_database_owner(conn) -> bool:
    return conn.execute(
        "SELECT pg_get_userbyid(datdba) = current_user FROM pg_database WHERE datname = current_database()"
    ).fetchone()[0]


def _check_app(conn, roles: dict[str, str], problems: list[str], report: dict) -> None:
    flags = _role(conn)
    report["app"] = {"role_flags_clear": not any(flags.values())}
    for flag, on in flags.items():
        if on:
            problems.append(f"app_{flag}")
    if _owned_objects(conn):
        problems.append("app_owns_objects")
    if _is_database_owner(conn):
        problems.append("app_is_database_owner")
    for other in ("migration", "backup"):
        if conn.execute("SELECT pg_has_role(current_user, %s, 'MEMBER')", (roles[other],)).fetchone()[0]:
            problems.append(f"app_member_of_{other}")
    conn.rollback()


def _check_migration(conn, roles: dict[str, str], problems: list[str], report: dict) -> None:
    flags = _role(conn)
    owner = _is_database_owner(conn)
    report["migration"] = {"database_owner": owner, "superuser": flags["rolsuper"]}
    if not owner:
        problems.append("migration_not_database_owner")
    for flag in ("rolsuper", "rolbypassrls", "rolreplication"):
        if flags[flag]:
            problems.append(f"migration_{flag}")
    # 库属主的成员也能开控制面（gov_control_plane_on 认 session_user 是属主或其成员）：除了它自己不该有成员。
    members = conn.execute("""SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid
                              WHERE r.rolname=current_user""").fetchone()[0]
    if members:
        problems.append("migration_has_members")
    row = conn.execute("""SELECT has_schema_privilege(current_user,'public','CREATE'),
                                 has_schema_privilege('public','public','CREATE'),
                                 has_database_privilege('public',current_database(),'CONNECT'),
                                 has_database_privilege(%s,current_database(),'CONNECT'),
                                 has_database_privilege(%s,current_database(),'CONNECT'),
                                 has_schema_privilege(%s,'public','USAGE'),
                                 has_schema_privilege(%s,'public','CREATE')""",
                       (roles["app"], roles["backup"], roles["app"], roles["app"])).fetchone()
    for problem, bad in (("migration_cannot_create_in_public", not row[0]),
                         ("public_can_create_in_public", row[1]),
                         ("public_can_connect", row[2]),
                         ("app_cannot_connect", not row[3]),
                         ("backup_cannot_connect", not row[4]),
                         ("app_no_usage_on_public", not row[5]),
                         ("app_can_create_in_public", row[6])):
        if bad:
            problems.append(problem)
    version = conn.execute("SELECT current_setting('server_version_num')::int, "
                           "(SELECT extversion FROM pg_extension WHERE extname='vector')").fetchone()
    # 实例上有没有 pgvector 的安装文件、有哪些版本（官方 postgres 镜像里没有）：没装时据此分清
    # 「装得上，请数据库负责人用超级用户装」和「这个实例装不了」。
    available = [row[0] for row in conn.execute(
        "SELECT version FROM pg_available_extension_versions WHERE name='vector'").fetchall()]
    report["server_version_num"], report["vector_version"] = version
    report["vector_available_versions"] = sorted(available, key=_version_key)
    if version[0] < 170000:
        problems.append("postgres_older_than_17")
    if not any(_version_key(v) >= (0, 7) for v in available):
        problems.append("vector_not_available_0_7_or_newer")
    if version[1] is None:
        problems.append("vector_extension_not_installed")
    elif _version_key(version[1]) < (0, 7):
        problems.append("vector_older_than_0_7")
    # pg_trgm 由迁移 0074 用迁移身份装（受信任扩展），只要实例上有安装文件。
    if not conn.execute("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name='pg_trgm')").fetchone()[0]:
        problems.append("pg_trgm_not_available")
    conn.rollback()


def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def _check_backup(conn, problems: list[str], report: dict) -> None:
    flags = _role(conn)
    read_only = conn.execute("SHOW default_transaction_read_only").fetchone()[0]
    read_all = conn.execute("SELECT pg_has_role(current_user,'pg_read_all_data','MEMBER')").fetchone()[0]
    report["backup"] = {"bypassrls": flags["rolbypassrls"], "default_read_only": read_only == "on",
                        "pg_read_all_data": read_all}
    if not flags["rolbypassrls"]:
        problems.append("backup_not_bypassrls")
    for flag in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication"):
        if flags[flag]:
            problems.append(f"backup_{flag}")
    if read_only != "on":
        problems.append("backup_not_default_read_only")
    if not read_all:
        problems.append("backup_not_pg_read_all_data")
    if _owned_objects(conn):
        problems.append("backup_owns_objects")
    if _is_database_owner(conn):
        problems.append("backup_is_database_owner")
    # 只是报个数，好和导出前后对：库已恢复时有迁移表，空库（预演前）没有。
    schema = conn.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL").fetchone()[0]
    if schema:
        report["migrations"], report["migrations_head"] = conn.execute(
            "SELECT count(*), max(name) FROM schema_migrations").fetchone()
        report["governed_tables"], report["governed_rls_forced"] = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE relrowsecurity AND relforcerowsecurity) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p') AND c.relname LIKE 'gov_%'").fetchone()
    else:
        report["migrations"] = 0
    conn.rollback()


def _check_object_store(problems: list[str], report: dict) -> None:
    """证据桶：版本化、对象锁、默认保留期（和 API 写证据前的检查同一个函数），用应用凭据只读探测。"""
    from memory_service_runtime import object_store
    from memory_service.context_graph.snapshot_storage import probe_immutability

    store = {"https": os.environ.get("WORLD_OBJECT_STORE_ENDPOINT", "").strip().startswith("https://")}
    report["object_store"] = store
    ca_wanted = bool(os.environ.get("WORLD_OBJECT_STORE_CA_FILE", "").strip())
    ca_supported = "ca_file" in inspect.signature(object_store.create_client).parameters
    store["ca_file"], store["image_supports_ca_file"] = ca_wanted, ca_supported
    if ca_wanted and not ca_supported:
        # 旧镜像不认这个变量：照旧用 botocore 自带的根证书，对内部 CA 签的证书只会连不上。
        problems.append("object_store_ca_file_unsupported_by_image")
        return
    try:
        bucket = required("WORLD_OBJECT_STORE_BUCKET")
        client = object_store.create_client(**object_store.settings())
    except Exception as exc:  # 配置错误的说明里不带值
        problems.append("object_store_config:" + exc.__class__.__name__)
        return
    try:
        probe = probe_immutability(bucket, client)
    except Exception as exc:  # 连不上端点、TLS 校验不过等：probe 只接住逐项的 ClientError
        problems.append("object_store_unreachable:" + exc.__class__.__name__)
        return
    finally:
        client.close()
    store.update({"versioning": probe.versioning_enabled, "object_lock": probe.object_lock_enabled,
                  "retention_mode": probe.retention_mode, "retention_days": probe.retention_days,
                  "retention_years": probe.retention_years, "api_errors": len(probe.api_errors)})
    if not probe.passed:
        problems.append("object_store_not_immutable")


def preflight() -> dict:
    """外接库开工前的只读预检：任何一项不对就整体失败，只报项名，不打印任何值。

    - 三个连接串：不是占位、写法合规、没有多余参数、主机端口库名用户名与 POSTGRES_EXPECTED_* 一致、用户名两两不同；
    - 用每个身份连上后核 current_database()、current_user、session_user；
    - 应用身份：不是超级用户、不能绕过 RLS、没有建库建角色复制权、不拥有任何对象、不是库属主、不是另外两个身份的成员；
    - 迁移身份：是库属主、不是超级用户、不能绕过 RLS、没有成员；public schema 与库的 CONNECT 按清单收紧；PG ≥ 17、vector ≥ 0.7、有 pg_trgm；
    - 备份身份：能绕过 RLS、默认只读、是 pg_read_all_data 成员、不是超级用户、不拥有对象；
    - 证据桶：版本化、对象锁、默认保留期都开着（应用凭据，只读）；配了 CA 文件时镜像要认得它。
    """
    problems: list[str] = []
    report: dict = {"operation": "preflight"}
    roles = {kind: identifier(variables[1]) for kind, variables in IDENTITIES.items()}
    if len(set(roles.values())) != 3:
        problems.append("roles_not_distinct")
    for kind in IDENTITIES:
        problems += url_problems(kind, required(IDENTITIES[kind][0]), _expected(kind))
    if problems:
        raise PreflightFailed(problems, report)
    checks = {"app": lambda c: _check_app(c, roles, problems, report),
              "migration": lambda c: _check_migration(c, roles, problems, report),
              "backup": lambda c: _check_backup(c, problems, report)}
    for kind, check in checks.items():
        try:
            conn = _connect_as(kind)
        except RuntimeError as exc:
            problems.append(str(exc).split(":", 1)[0].lower() + f":{kind}")
            continue
        except psycopg.Error as exc:
            problems.append(f"{kind}_connect:{exc.__class__.__name__}")
            continue
        with conn:
            try:
                check(conn)
            except psycopg.Error as exc:  # 例如期望的另一个身份不存在：只报类名
                problems.append(f"{kind}_check:{exc.__class__.__name__}")
    _check_object_store(problems, report)
    report["image_pool_identity_check"] = _image_has_pool_identity_check()
    if problems:
        raise PreflightFailed(problems, report)
    return {"ok": True, **report}


def _image_has_pool_identity_check() -> bool:
    """这个镜像的连接池会不会核每条新连接（20261109.1 及以前没有）：只报告，不当失败。"""
    try:
        from memory_service_runtime.governed import db
    except Exception:
        return False
    return hasattr(db, "check_identity")


def fingerprint() -> dict:
    """逐表行数与内容摘要的总摘要，公式和 deploy/remote-production/db_admin.py 的 fingerprint 逐字相同，
    所以和自带库时期（h2）取的指纹可以直接比。用备份身份在一个可重复读的只读事务里取：治理表都是 FORCE RLS，
    不能绕过 RLS 的身份会少算行，所以先核它能绕过。不返回任何行或凭据。
    """
    digest = hashlib.sha256()
    checked = 0
    with _connect_as("backup") as conn:
        flags = _role(conn)
        conn.rollback()
        if not flags["rolbypassrls"] or flags["rolsuper"]:
            raise RuntimeError("BACKUP_ROLE_SUBJECT_TO_RLS_OR_SUPERUSER")
        # 连接空闲时才能改：下一句起的事务就是一个可重复读的只读快照，逐表摘要出自同一时刻。
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        tables = [row[0] for row in conn.execute(
            """SELECT tablename FROM pg_tables WHERE schemaname='public'
               AND tablename <> 'runtime_worker_heartbeats' ORDER BY tablename"""
        ).fetchall()]
        for table in tables:
            row = conn.execute(
                sql.SQL(
                    "SELECT count(*),md5(COALESCE(string_agg(row_md5,'' ORDER BY row_md5),'')) "
                    "FROM (SELECT md5(to_jsonb(t)::text) AS row_md5 FROM {} AS t) AS rows"
                ).format(sql.Identifier("public", table))
            ).fetchone()
            digest.update(f"{table}\0{row[0]}\0{row[1]}\n".encode("utf-8"))
            checked += 1
        conn.rollback()
    return {"ok": True, "operation": "fingerprint", "tables": checked,
            "sha256": digest.hexdigest(), "excluded": ["runtime_worker_heartbeats"]}


def object_versions() -> list[dict]:
    """证据桶里全部版本的清单（只读，用桶的只读备份账号；应用账号没有 ListBucketVersions）。

    每个版本一行：key、version_id、是否最新、是否删除标记、大小、etag、时刻；最后一行是汇总（版本数、删除标记数、
    清单的 sha256）。不下载对象。迁移桶时只拷当前版本会换掉 version_id，库里记着的版本就读不回来，所以换版前先看这里是不是空的。
    """
    from memory_service_runtime import object_store

    bucket = required("WORLD_OBJECT_STORE_BUCKET")
    client = object_store.create_client(**object_store.settings())
    lines: list[dict] = []
    try:
        marker: dict[str, str] = {}
        while True:
            page = client.list_object_versions(Bucket=bucket, **marker)
            for kind, entries in (("version", page.get("Versions", [])), ("delete_marker", page.get("DeleteMarkers", []))):
                for entry in entries:
                    lines.append({"kind": kind, "key": entry["Key"], "version_id": entry.get("VersionId"),
                                  "latest": entry.get("IsLatest"), "size": entry.get("Size"),
                                  "etag": entry.get("ETag"), "last_modified": entry["LastModified"].isoformat()})
            if not page.get("IsTruncated"):
                break
            marker = {"KeyMarker": page["NextKeyMarker"], "VersionIdMarker": page["NextVersionIdMarker"]}
    finally:
        client.close()
    lines.sort(key=lambda line: (line["key"], line["last_modified"], line["version_id"] or ""))
    listing = hashlib.sha256("".join(json.dumps(line, sort_keys=True) + "\n" for line in lines).encode()).hexdigest()
    summary = {"ok": True, "operation": "object-versions",
               "versions": sum(1 for line in lines if line["kind"] == "version"),
               "delete_markers": sum(1 for line in lines if line["kind"] == "delete_marker"), "sha256": listing}
    return [*lines, summary]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "grants", "verify", "preflight", "fingerprint",
                                              "object-versions"))
    args = parser.parse_args()
    if args.operation == "object-versions":
        for line in object_versions():
            print(json.dumps(line, separators=(",", ":"), ensure_ascii=False))
        return
    operations = {"prepare": prepare, "grants": grants, "verify": verify,
                  "preflight": preflight, "fingerprint": fingerprint}
    try:
        result = operations[args.operation]()
    except PreflightFailed as exc:
        print(json.dumps({"ok": False, **exc.report, "problems": exc.problems}, separators=(",", ":")))
        raise SystemExit(1) from None
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()

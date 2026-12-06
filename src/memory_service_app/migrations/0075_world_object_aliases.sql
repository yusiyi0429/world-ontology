-- 0075：对象别名（#23，ADR-0034）。
--
-- 会议等来源常用简称、旧名或代号提到 Task，不是它的标题。别名是对象之外的一份单独记录，不进锁版的 world 0.3 契约
-- （登记、profile、迁移 0041 都不动），也不进对象修订：一个对象一串版本，每版是那一刻的完整别名清单（可以是空的，
-- 表示清空），版本最大的一行是当前的；谁、何时记在行上。
--
--   * aliases 由服务按一个规范化函数整理后写入（world_object_aliases.normalize），条数、长度、重复在那里判，这里不再写一遍。
--   * 只追加、ENABLE + FORCE ROW LEVEL SECURITY，scope 栅栏同 0064；来源通知的读取模式下不能直接读（同 0050 对对象表）。
--   * 写别名是业务写入：带 0018 的写入能力声明才收（write_capability）。
--
-- 授权同 0061、0064，按对象修订表：能读修订的角色给 SELECT，能写修订的另给 INSERT。之后的授权按
-- db_admin.expected_privileges（gov_ 的默认类：SELECT、INSERT）。
CREATE TABLE gov_world_object_aliases (
    scope_id     uuid NOT NULL,
    object_id    uuid NOT NULL,
    version      integer NOT NULL CHECK (version >= 1),
    aliases      text[] NOT NULL,
    recorded_by  uuid NOT NULL,
    recorded_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (scope_id, object_id, version),
    FOREIGN KEY (scope_id, object_id) REFERENCES gov_objects (scope_id, object_id),
    FOREIGN KEY (scope_id, recorded_by) REFERENCES gov_principals (scope_id, principal_id)
);
ALTER TABLE gov_world_object_aliases ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov_world_object_aliases FORCE ROW LEVEL SECURITY;
CREATE POLICY scope_fence ON gov_world_object_aliases
    USING (gov_scope_matches(scope_id) OR gov_control_plane_on())
    WITH CHECK (gov_scope_matches(scope_id) OR gov_control_plane_on());
CREATE POLICY gov_world_object_aliases_notice_purpose ON gov_world_object_aliases AS RESTRICTIVE FOR SELECT
    USING (NOT gov_source_notice_read_mode() OR gov_source_notice_internal_on());
CREATE TRIGGER write_capability BEFORE INSERT OR UPDATE ON gov_world_object_aliases
    FOR EACH ROW EXECUTE FUNCTION gov_require_runtime_capability();
CREATE TRIGGER reject_mutation BEFORE UPDATE OR DELETE ON gov_world_object_aliases
    FOR EACH ROW EXECUTE FUNCTION gov_reject_mutation();

DO $grants$
DECLARE grantee_name text;
BEGIN
    FOR grantee_name IN
        SELECT DISTINCT grantee FROM information_schema.role_table_grants
         WHERE table_schema='public' AND table_name='gov_object_revisions'
           AND privilege_type='SELECT' AND grantee <> CURRENT_USER AND grantee <> 'PUBLIC'
    LOOP
        EXECUTE format('GRANT SELECT ON gov_world_object_aliases TO %I', grantee_name);
    END LOOP;
    FOR grantee_name IN
        SELECT DISTINCT grantee FROM information_schema.role_table_grants
         WHERE table_schema='public' AND table_name='gov_object_revisions'
           AND privilege_type='INSERT' AND grantee <> CURRENT_USER AND grantee <> 'PUBLIC'
    LOOP
        EXECUTE format('GRANT INSERT ON gov_world_object_aliases TO %I', grantee_name);
    END LOOP;
END
$grants$;

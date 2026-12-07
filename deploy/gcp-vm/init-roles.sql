-- GCP VM 上的库与三个身份（外接版预检 db_admin.py preflight 要的形状，见 deploy/offline-release/README.md「0.」）。
-- 由 bootstrap-data.sh 以超级用户经 psql 跑：它先在标准输入里 \set 下面这些变量（密码不进命令行参数），再接上本文件。
--   db、app_role、migration_role、backup_role、app_password、migration_password、backup_password
-- 可以重跑：身份和库已在就不再建；口令与属性每次按当前文件重设。
\set ON_ERROR_STOP on
-- 出错时不带出语句：ALTER ROLE … PASSWORD 失败时，PG 默认把整条语句（含明文口令）记进服务端日志，psql 也会回显那一行
\set VERBOSITY terse
\set SHOW_CONTEXT never
SET log_min_error_statement = panic;

-- 迁移身份：库属主，不是超级用户、不能绕过 RLS
SELECT format('CREATE ROLE %I LOGIN', :'migration_role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'migration_role') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
              :'migration_role', :'migration_password') \gexec

-- 应用身份：什么特权都没有，表权限由迁移后 db_admin.py grants 授
SELECT format('CREATE ROLE %I LOGIN', :'app_role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
              :'app_role', :'app_password') \gexec

-- 备份身份：能绕过 RLS、读全部数据、默认只读
SELECT format('CREATE ROLE %I LOGIN', :'backup_role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'backup_role') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS',
              :'backup_role', :'backup_password') \gexec
SELECT format('GRANT pg_read_all_data TO %I', :'backup_role') \gexec
SELECT format('ALTER ROLE %I SET default_transaction_read_only = on', :'backup_role') \gexec

SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'migration_role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db') \gexec

\connect :db
-- vector 要超级用户装（预检只核版本 ≥ 0.7）；pg_trgm 是受信任扩展，迁移 0074 用迁移身份自己装
CREATE EXTENSION IF NOT EXISTS vector;
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I, %I, %I', :'db', :'migration_role', :'app_role', :'backup_role') \gexec
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'app_role') \gexec

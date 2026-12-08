"""deploy/gcp-vm（单机演示）的形状：数据服务只听 docker0、镜像摘要与仓库别处一致、凭据不内联、Caddy 路由与 nginx 一致、
建身份的 SQL 满足外接版预检的要求。不连库、不起容器；装了 docker compose 时再用它渲染一遍。"""
from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
GCP = ROOT / "deploy" / "gcp-vm"
COMPOSE_TEXT = (GCP / "compose.data.yaml").read_text(encoding="utf-8")
SERVICES = yaml.safe_load(COMPOSE_TEXT)["services"]
SQL = (GCP / "init-roles.sql").read_text(encoding="utf-8")
SCRIPT = (GCP / "bootstrap-data.sh").read_text(encoding="utf-8")
CADDY = (GCP / "Caddyfile").read_text(encoding="utf-8")
NGINX = (ROOT / "deploy" / "world-02" / "nginx" / "world-02.conf").read_text(encoding="utf-8")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def test_data_services_listen_only_on_docker0_and_minio_init_is_one_shot():
    assert set(SERVICES) == {"postgres", "minio", "minio-init"}
    assert all(service["network_mode"] == "host" for service in SERVICES.values())
    assert not any("ports" in service for service in SERVICES.values())
    assert "listen_addresses=172.17.0.1" in SERVICES["postgres"]["command"]
    minio = SERVICES["minio"]["command"]
    assert minio[minio.index("--address") + 1] == "172.17.0.1:9000"
    assert minio[minio.index("--console-address") + 1] == "127.0.0.1:9001"
    assert SERVICES["minio-init"]["profiles"] == ["ops"]
    assert "profiles" not in SERVICES["postgres"] and "profiles" not in SERVICES["minio"]
    assert {name for name, service in SERVICES.items() if "mem_limit" not in service} == {"minio-init"}


def test_images_are_pinned_to_the_digests_used_elsewhere_in_the_repo():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    smoke = (ROOT / ".github" / "workflows" / "acceptance-smoke.yml").read_text(encoding="utf-8")
    pg = DIGEST.search(SERVICES["postgres"]["image"]).group()
    assert SERVICES["postgres"]["image"].startswith("pgvector/pgvector:pg17@") and pg in dockerfile
    assert SERVICES["minio"]["image"] == SERVICES["minio-init"]["image"]
    assert DIGEST.search(SERVICES["minio"]["image"]).group() in smoke


def test_no_credentials_inline_only_files_and_required_env():
    assert SERVICES["postgres"]["environment"] == {"POSTGRES_PASSWORD_FILE": "/run/secrets/postgres-superuser-password"}
    for name in ("minio", "minio-init"):
        env = SERVICES[name]["environment"]
        assert env["MINIO_ROOT_USER"].startswith("${MINIO_ROOT_USER:?")
        assert env["MINIO_ROOT_PASSWORD"].startswith("${MINIO_ROOT_PASSWORD:?")
    # 应用账号的钥匙只从文件读，不经环境变量
    assert set(SERVICES["minio-init"]["secrets"]) == {"object-store-access-key", "object-store-secret-key"}
    assert "/run/secrets/object-store-access-key" in SERVICES["minio-init"]["command"][0]
    # 脚本不把口令放进命令行参数：只经 printf（内建）拼进标准输入
    assert "-c " not in SCRIPT.split("init-roles.sql")[-1] and "PGPASSWORD" not in SCRIPT
    assert re.search(r"printf '\\\\set %s_password %s\\n'", SCRIPT)


def test_bucket_matches_what_the_preflight_requires():
    command = SERVICES["minio-init"]["command"][0]
    for step in ("mc mb --ignore-existing --with-lock", "mc version enable", "mc retention set --default GOVERNANCE"):
        assert step in command
    # 应用账号的策略与验收栈的逐字一致（预检的 probe_immutability 要 GetBucketVersioning、GetBucketObjectLockConfiguration）
    acceptance = (ROOT / "acceptance" / "runtime" / "compose.yaml").read_text(encoding="utf-8")
    actions = re.compile(r'"Action":(\[[^]]*\])')
    assert actions.findall(command) == actions.findall(acceptance) and len(actions.findall(command)) == 2
    for action in ("s3:GetBucketVersioning", "s3:GetBucketObjectLockConfiguration", "s3:ListBucketVersions",
                   "s3:GetObjectRetention", "s3:PutObject", "s3:GetObjectVersion"):
        assert action in command
    assert "s3:DeleteObject" not in command and "s3:BypassGovernanceRetention" not in command


def test_minio_init_tolerates_only_an_existing_attachment_without_grep():
    command = SERVICES["minio-init"]["command"][0]
    # pgsty/minio 镜像里没有 grep（2026-12-08 在 vps-tw 上实测 command -v grep 为空），只能用 sh 自己的 case
    assert "grep" not in command
    attach = command[command.index("mc admin policy attach"):command.index("bucket $$BUCKET ready")]
    assert 'case "$$out" in' in attach and "*already*|*Already*) ;;" in attach
    # 别的失败把 mc 的原话打到 stderr 再退出，不吞掉
    assert re.search(r'\*\) echo "\$\$out" >&2; echo "policy attach failed" >&2; exit 1 ;;', attach)
    assert "|| true" not in command


def test_init_roles_gives_the_three_identities_what_the_preflight_checks():
    flat = " ".join(SQL.split())
    plain = "LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
    for role in ("app_role", "migration_role"):
        assert f"ALTER ROLE %I {plain} NOBYPASSRLS', :'{role}', :'{role.split('_')[0]}_password')" in flat
    assert f"ALTER ROLE %I {plain} BYPASSRLS', :'backup_role', :'backup_password')" in flat
    assert "GRANT pg_read_all_data TO %I', :'backup_role'" in flat
    assert "ALTER ROLE %I SET default_transaction_read_only = on', :'backup_role'" in flat
    assert "CREATE DATABASE %I OWNER %I', :'db', :'migration_role'" in flat
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in flat
    assert "REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db'" in flat
    assert "GRANT CONNECT ON DATABASE %I TO %I, %I, %I', :'db', :'migration_role', :'app_role', :'backup_role'" in flat
    assert "REVOKE CREATE ON SCHEMA public FROM PUBLIC;" in flat
    assert "GRANT USAGE ON SCHEMA public TO %I', :'app_role'" in flat
    # 口令只来自 \set 的变量、经 %L 引号；文件里不写死，也不在 psql 命令行上
    assert "\\set ON_ERROR_STOP on" in SQL
    # 出错时口令不进服务端日志、不回显：这几行要在第一条带口令的语句之前
    assert "SET log_min_error_statement = panic;" in SQL and "\\set VERBOSITY terse" in SQL
    assert SQL.index("SET log_min_error_statement") < SQL.index("PASSWORD %L")
    assert not re.search(r"PASSWORD '", flat)


def test_caddy_routes_follow_the_nginx_world_server():
    retired = {"/mcp", "/.well-known/oauth-protected-resource/mcp"}
    for path in retired:
        assert f"location = {path} {{\n        return 410;" in NGINX
        assert f"respond {path} 410" in CADDY
    assert "location ^~ /v1/world/client {\n        return 410;" in NGINX and "respond /v1/world/client* 410" in CADDY
    assert "reverse_proxy /.well-known/oauth-protected-resource* 127.0.0.1:8031" in CADDY
    assert re.search(r"reverse_proxy /app/mcp 127\.0\.0\.1:8031 \{\s*flush_interval -1", CADDY)
    assert re.search(r"^\t\treverse_proxy 127\.0\.0\.1:8030$", CADDY, re.M)
    assert "max_size 4MB" in CADDY and "client_max_body_size 4m" in NGINX
    # 站点里不开访问日志；全局日志（反代出错时的错误日志）抹掉查询串和 Referer：回调的 code、state 不落盘
    site = CADDY[CADDY.index("world.iamyoshi.com {"):]
    assert not re.search(r"^\s*log\b", site, re.M)
    assert re.search(r"^\tlog \{\s*format filter \{\s*request>uri regexp \\\?\.\* \?REDACTED\s*"
                     r"request>headers>Referer delete", CADDY, re.M)
    # 410 必须排在反代前面（route 里按书写顺序）
    assert CADDY.index("respond /mcp 410") < CADDY.index("reverse_proxy")


@pytest.mark.skipif(shutil.which("docker") is None, reason="没装 docker")
def test_compose_renders(tmp_path: Path):
    (tmp_path / "secrets").mkdir()
    env = tmp_path / ".env"
    env.write_text("MINIO_ROOT_USER=u\nMINIO_ROOT_PASSWORD=p\nAPP_SECRETS_DIR=/srv/world-ontology/secrets\n", encoding="utf-8")
    result = subprocess.run(["docker", "compose", "--project-directory", str(tmp_path), "-f", str(GCP / "compose.data.yaml"),
                             "--env-file", str(env), "--profile", "ops", "config", "--quiet"],
                            capture_output=True, text=True, timeout=60)
    if "is not a docker command" in result.stderr:
        pytest.skip("没有 docker compose 插件")
    assert result.returncode == 0, result.stderr

#!/usr/bin/env bash
# GCP VM 单机演示：起数据服务（PostgreSQL + MinIO），建库、三个身份、证据桶与应用账号，并把应用要的凭据文件放进应用目录。
# 用法：bootstrap-data.sh <数据目录> <应用固定目录>      例如 /srv/world-data /srv/world-ontology
#
# 数据目录里放 compose.yaml（即本目录的 compose.data.yaml）和 init-roles.sql；脚本补上 .env 与 secrets/。
# 应用固定目录就是外接版 start-external.sh 用的那个（目录名即项目名）；脚本只往它的 secrets/ 里写五个文件：
#   postgres-{app,migration,backup}.password（400，部署用户）、object-store-{access,secret}-key（10001:0、440）
# 已有的凭据文件一律不覆盖，所以可以重跑。凭据只写文件、只经标准输入交给 psql，不打印、不进命令行参数。
set -euo pipefail

data=$(cd "${1:?用法：bootstrap-data.sh <数据目录> <应用固定目录>}" && pwd)
app=$(cd "${2:?用法：bootstrap-data.sh <数据目录> <应用固定目录>}" && pwd)
die() { echo "停下：$*" >&2; exit 2; }
[[ -f "${data}/compose.yaml" ]] || die "缺 ${data}/compose.yaml（拷 deploy/gcp-vm/compose.data.yaml 过去）"
[[ -f "${data}/init-roles.sql" ]] || die "缺 ${data}/init-roles.sql"
umask 077

DB=${WORLD_DB:-world_ontology}
APP_ROLE=${WORLD_APP_ROLE:-world_ontology_app}
MIGRATION_ROLE=${WORLD_MIGRATION_ROLE:-world_ontology_migration}
BACKUP_ROLE=${WORLD_BACKUP_ROLE:-world_ontology_backup}

# 字母数字的随机串：外接版的连接串只认字母数字密码（db_admin.py 的 URL_SHAPE）
random_alnum() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1" || true; }
new_secret() {  # <文件> <长度>：没有才生成
  [[ -s "$1" ]] && return 0
  random_alnum "$2" >"$1"
  [[ $(wc -c <"$1") -eq $2 ]] || die "生成 $1 失败"
}

mkdir -p -m 700 "${data}/secrets" "${app}/secrets"
new_secret "${data}/secrets/postgres-superuser.password" 32
chmod 444 "${data}/secrets/postgres-superuser.password"   # 容器里的 postgres 用户（uid 999）要读得到
for kind in app migration backup; do
  new_secret "${app}/secrets/postgres-${kind}.password" 32
  chmod 400 "${app}/secrets/postgres-${kind}.password"
done
new_secret "${app}/secrets/object-store-access-key" 20
new_secret "${app}/secrets/object-store-secret-key" 40
# API 与 Worker 以 uid 10001 读这两把钥匙（同 deploy/offline-release/README.md「2.」）
sudo chown 10001:0 "${app}/secrets/object-store-access-key" "${app}/secrets/object-store-secret-key"
sudo chmod 440 "${app}/secrets/object-store-access-key" "${app}/secrets/object-store-secret-key"

if [[ ! -f "${data}/.env" ]]; then
  {
    echo "MINIO_ROOT_USER=world-root-$(random_alnum 8)"
    echo "MINIO_ROOT_PASSWORD=$(random_alnum 40)"
    echo "APP_SECRETS_DIR=${app}/secrets"
    echo "OBJECT_STORE_BUCKET=world-ontology-evidence"
    echo "OBJECT_STORE_RETENTION_DAYS=30"
  } >"${data}/.env"
  chmod 600 "${data}/.env"
fi

compose=(docker compose --project-directory "${data}" -p world-data -f "${data}/compose.yaml" --env-file "${data}/.env")
"${compose[@]}" config --quiet
echo "== 起数据服务"
"${compose[@]}" up -d --wait postgres minio </dev/null

echo "== 建库与三个身份"
{
  printf '\\set db %s\n' "${DB}"
  printf '\\set app_role %s\n\\set migration_role %s\n\\set backup_role %s\n' "${APP_ROLE}" "${MIGRATION_ROLE}" "${BACKUP_ROLE}"
  for kind in app migration backup; do
    printf '\\set %s_password %s\n' "${kind}" "$(<"${app}/secrets/postgres-${kind}.password")"
  done
  cat "${data}/init-roles.sql"
} | "${compose[@]}" exec -T postgres psql -X -q -U postgres -d postgres

echo "== 证据桶与应用账号"
"${compose[@]}" --profile ops run --rm -T minio-init </dev/null

cat <<EOF
== 好了。应用目录 ${app} 的 .env 里这几项照下面写（其余照 external.env.example），再跑 fill_env_passwords.py 填密码：
POSTGRES_EXPECTED_HOST=172.17.0.1
POSTGRES_EXPECTED_PORT=5432
POSTGRES_EXPECTED_DB=${DB}
POSTGRES_EXPECTED_ROLE_APP=${APP_ROLE}
POSTGRES_EXPECTED_ROLE_MIGRATION=${MIGRATION_ROLE}
POSTGRES_EXPECTED_ROLE_BACKUP=${BACKUP_ROLE}
OBJECT_STORE_ENDPOINT=http://172.17.0.1:9000
OBJECT_STORE_BUCKET=world-ontology-evidence
OBJECT_STORE_VERIFY_TLS=false
EOF

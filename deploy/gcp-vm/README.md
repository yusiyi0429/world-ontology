# GCP VM 单机演示部署

一台小 VM 上跑全套 world 服务，给作品演示用：数据只用虚构的。应用照外接版（ADR-0019、`deploy/offline-release/`）原样起，
这里只补外接版不管的三样：同机的数据服务、对外的 Caddy、把两者接起来的初始化脚本。

| 文件 | 放到 VM 上哪 | 作用 |
| --- | --- | --- |
| `compose.data.yaml` | `/srv/world-data/compose.yaml` | PostgreSQL 17 + pgvector、MinIO；一次性的 `minio-init`（profile `ops`） |
| `init-roles.sql` | `/srv/world-data/init-roles.sql` | 建库、应用 / 迁移 / 备份三个身份、装 vector、收回 public 权限；可重跑 |
| `bootstrap-data.sh` | 任意位置 | 生成凭据文件、起数据服务、跑上面两步 |
| `Caddyfile` | `/etc/caddy/Caddyfile` | TLS（自动签证书）与路由，路由照 `deploy/world-02/nginx/world-02.conf` |

下文 `$D` 是应用固定目录（例如 `/srv/world-ontology`，目录名即 compose 项目名），`$DATA` 是 `/srv/world-data`。

## 网络

- 数据服务用宿主机网络，只听 docker0 的 `172.17.0.1`（PG 5432、MinIO 9000）；MinIO 控制台只听 `127.0.0.1:9001`，要看就 `ssh -L`。
- 应用容器在自己项目的 egress 网络里，连 `172.17.0.1` 走主机 INPUT，可达（2026-12-08 在 vps-tw 上实测）。
- 公网只有 Caddy 的 80、443；VPC 防火墙另外只放 IAP 段的 22。
- 应用 compose 只把 8030（runtime-api）、8031（world-mcp）绑在 `127.0.0.1`，Caddy 反代过去。

## 内存（e2-medium 级，约 3.8 GiB + 2 GiB swap）

PG 768m、MinIO 512m（本目录 compose 里写死）；runtime-api 1536m、worker 768m、world-mcp 512m（外接版 compose 的上限）。
合计约 4 GiB，靠 swap 兜底；演示量下实际占用远低于上限。

## 步骤

### 1. 数据服务

```bash
sudo mkdir -p $DATA $D && sudo chown "$USER" $DATA $D
cp deploy/gcp-vm/compose.data.yaml $DATA/compose.yaml
cp deploy/gcp-vm/init-roles.sql $DATA/
deploy/gcp-vm/bootstrap-data.sh $DATA $D
```

脚本做的事（已有的凭据文件一律不覆盖，所以可以重跑）：

- `$DATA/secrets/postgres-superuser.password`（444，容器里的 postgres 用户要读）、`$DATA/.env`（600，MinIO root 账号、
  `APP_SECRETS_DIR`）：随机生成。
- `$D/secrets/postgres-{app,migration,backup}.password`（400）、`$D/secrets/object-store-{access,secret}-key`（10001:0、440）：
  外接版要的五个文件，随机字母数字。
- 起 `postgres`、`minio`，等健康；把三个身份的口令用 `\set` 拼在 `init-roles.sql` 前面，经标准输入交给容器里的 `psql`。
  SQL 开头关掉了出错时的语句回显与 `log_min_error_statement`：哪条 `ALTER ROLE … PASSWORD` 失败，口令也不进日志。
- 跑 `minio-init`：证据桶（对象锁、版本化、默认 GOVERNANCE 30 天）、应用账号与它的策略 `world-runtime-app`。
- 最后打出应用 `.env` 里与数据服务有关的那几行。不打印任何凭据。

### 2. 应用

镜像在 VM 上原生构建（amd64），不经镜像仓库。仓库不必在 VM 上能访问 GitHub：本机 `git bundle create` 带上要构建的提交，
传过去 `git fetch` 即可。构建脚本要 Python ≥ 3.12（`tarfile` 的 `filter`；Debian 12 自带 3.11.2 不行）和 uv：

```bash
sudo apt-get install -y python3-venv && python3 -m venv ~/.venvs/uv && ~/.venvs/uv/bin/pip install uv
PATH=~/.venvs/uv/bin:$PATH uv run --no-project --python 3.12 python deploy/world-02/build_images.py \
  --commit <提交> --release <构建日期.序号> --arch amd64 --output-dir ~/world-images/<构建日期.序号>
```

构建完镜像已在本机（`world-ontology/{runtime,worker,mcp}:v<版本>-amd64`），不用再 `docker load`。

版本号没变时重建（只换了提交）：构建脚本见到同名标签会报 `TAG_ALREADY_EXISTS`。先把正在用的三个镜像另打一个
回退标签，再删掉原标签重建，发布号换一个（vps-tw 上 2026-12-08 就是这样从 `20261208.1` 换到 `20261208.2`）：

```bash
for c in runtime worker mcp; do
  docker tag world-ontology/$c:v<版本>-amd64 world-ontology/$c:rollback-<旧发布号>
  docker rmi world-ontology/$c:v<版本>-amd64
done
```

重建后在 `$D` 里 `docker compose … up -d` 换上；要退回就把回退标签打回 `v<版本>-amd64` 再 `up -d`。

然后照 `deploy/offline-release/README.md`「2. 摆固定目录」「3. 首次启动」；`secrets/` 已由脚本建好，那一步的
`mkdir … $D/secrets` 跳过（`backups`、`backup-keys` 照建）。`.env` 与这里有关的值：

| 键 | 值 |
| --- | --- |
| `COMPOSE_PROJECT_NAME` | `$D` 的目录名 |
| `POSTGRES_EXPECTED_HOST` / `_PORT` | `172.17.0.1` / `5432` |
| `POSTGRES_EXPECTED_DB`、`_ROLE_*` | 脚本最后打出的那几行 |
| `OBJECT_STORE_ENDPOINT` | `http://172.17.0.1:9000` |
| `OBJECT_STORE_VERIFY_TLS` | `false`（只在本机网桥上走明文） |
| `WORLD_PUBLIC_URL` | `https://world.<域名>`（设了才起 world-mcp） |
| `RUNTIME_FORWARDED_ALLOW_IPS` | `docker network inspect <项目名>_egress` 的 Gateway：首次启动后网络才有，填上再
`up -d runtime-api` 重建（vps-tw 上是 `172.18.0.1`） |

Google、Microsoft 登录：`.env` 填 `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET_FILE`、`MICROSOFT_CLIENT_ID`、
`MICROSOFT_CLIENT_SECRET_FILE`（Secret 文件 10001:0、440，见 `external.env.example` 与 ADR-0032「部署」），
回调地址在两家后台登记成 `<对外地址>/oauth/google/callback`、`<对外地址>/oauth/microsoft/callback`。
只配一家就只填那一家，另一家的键留空，它的 `/oauth/<家>/start` 回 404，登录页也不显示它的按钮。
Microsoft 用个人账号建不了应用注册，要先有一个 Azure 租户（vps-tw 上目前只配了 Google）。

### 3. Caddy

```bash
sudo cp deploy/gcp-vm/Caddyfile /etc/caddy/Caddyfile   # 先把域名改成自己的
sudo systemctl reload caddy
```

- 域名的 A 记录要先指到 VM 的外部 IP，Caddy 才签得下证书。
- 不写 `log` 指令：Caddy 默认不记访问日志。反代出错时默认的错误日志会带 URI 和请求头，所以全局 `log` 把 URI 的查询串
  整段换成 `?REDACTED`、删掉 Referer；`Cookie`、`Authorization` Caddy 默认就记成 `REDACTED`（三项都在 Caddy v2.11.9 上实测）。
- Caddy 自己设 `X-Forwarded-For`、`X-Forwarded-Proto`，按真实来源写，客户端带来的值被覆盖（实测）。

### 4. 演示 scope 与登录账号

照 `deploy/world-02/provision-and-install.sh` 的外接库用法，按一份虚构公司的 spec 供给 scope、装 world、签凭证。
输出目录要让容器里的 uid 10001 能写：

```bash
sudo install -d -m 2770 -o 10001 -g "$USER" $D/demo-out
SRC=~/world-ontology APP=$D PROJECT=<项目名> SPEC=$D/demo-spec.json OUT=$D/demo-out CONTRACT_VERSION=world/0.3 \
  bash ~/world-ontology/deploy/world-02/provision-and-install.sh
```

`ids.json` 里有 scope_id 和各主体的 id。之后用控制面命令（在 `$D` 里
`docker compose --project-directory $D -p <项目名> -f compose.yaml --env-file .env run --rm --no-deps -T control <命令>`）：

- `set-company-name --scope-id … --company-name … --reason …`：登录页「选公司」显示的名字。
- `add-login-account --scope-id … --principal-id … --email … --reason …`：给某个主体建一个没有密码的登录账号。
- 本人用 Google 登录一次，页面说「还没连到 world 账号」并显示 `issuer · subject` 两串；拿这两串跑
  `link-external --scope-id … --email … --provider google --issuer … --subject … --reason …`。
  那一页带着一个待连的 hold cookie，先点「不连了」清掉，再点 Google 登录，就直接进去了。
  直接从 `/oauth/login` 登录（不是 Codex、Claude Code 发起的）会停在「已登录」页，没有要跳回的地方。

## 备份

照 `deploy/offline-release/README.md`「4. 备份」：每日 `db-backup dump daily`、`prune --apply`，crontab 由本人定时刻装。
数据服务的两个卷（`world-data_postgres-data`、`world-data_minio-data`）在 VM 的启动盘上，演示用不另做异地副本。

## 没做的

- 换版：库里有数据后不要再用 `start-external.sh` 换版，做法见 `deploy/world-02/external-swap/`。

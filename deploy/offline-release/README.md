# Offline deployment

2026-11-12 起每个架构包只含两个 Linux 镜像：Runtime API（`world-ontology/runtime`，带备份用的 PG 17 客户端）与 Runtime Worker（`world-ontology/worker`），以及外接版部署文件（ADR-0019）。PostgreSQL、MinIO、MinIO Client 镜像不再随包：库和对象存储由使用方提供。Clark、Nginx、模型服务、凭据、数据库备份和业务数据不在包内。

2026-11-17 起 API 镜像在包里还有一个名字 `world-ontology/mcp:<版本>-<架构>`（同一个镜像 id，不是第三个镜像），只有 world-mcp 用，`docker ps` 分得出两个容器。`.env` 样例里是 `WORLD_MCP_IMAGE`；删掉这一行，world-mcp 就用 `RUNTIME_API_IMAGE`。

v0.10.0 及以前的包带五个镜像、用自带库的 `compose.yaml` 和 `start-offline.sh`；那两个文件留在仓库里给旧实例和验收用，不再进包。

## 0. 使用方要先准备好

- PostgreSQL 17，装好 pgvector（≥ 0.7），实例带 pg_trgm（contrib 自带的受信任扩展，迁移身份迁移时自己装）；一个库，三个身份：应用、迁移（库属主）、备份（`BYPASSRLS`、`pg_read_all_data`、默认只读）。三个身份的期望值写进 `.env` 的 `POSTGRES_EXPECTED_*`。
- S3 兼容的对象存储：证据桶开版本化与对象锁，设默认保留（GOVERNANCE）；应用账号与可选的只读备份账号。
- 放部署文件的固定目录，目录名就是 compose 项目名。

## 1. 校验并加载

选择与目标机器一致的 `linux-amd64` 或 `linux-arm64` 包。先校验下载目录中的 `SHA256SUMS`，再执行：

```bash
tar -xzf world-ontology-<版本>-linux-ARCH.tar.gz
cd world-ontology-<版本>-linux-ARCH
python3 deploy/offline-release/verify_bundle.py . --load
```

校验器拒绝缺少组件、额外镜像、架构不符、内部哈希不符或危险归档路径，并核外接版 compose 恰好引用包里的名字（两个镜像的标签，加 API 镜像给 world-mcp 的那个名字）。`--load` 只写入本机镜像库，不启动服务。

## 2. 摆固定目录

```bash
D=/srv/<固定目录>          # 目录名就是项目名
mkdir -p $D && cd deploy/offline-release
cp compose.external.yaml $D/compose.yaml
cp db_admin.py db_backup.sh fill_env_passwords.py start-external.sh $D/
cp external.env.example $D/.env && chmod 600 $D/.env
mkdir -m 700 $D/secrets $D/backups $D/backup-keys
```

- `.env`：替换全部 `CHANGE_ME`，`COMPOSE_PROJECT_NAME` 写目录名。三个数据库密码放 `secrets/postgres-{app,migration,backup}.password`（400，部署用户），再用 `python3 $D/fill_env_passwords.py $D` 填进连接串，不要手打进命令行。密码只用字母和数字。
- 对象存储应用凭据：`secrets/object-store-access-key`、`secrets/object-store-secret-key`，属主 10001、属组 0、权限 440（API 与 Worker 以 uid 10001 运行）。可选的桶只读备份账号放 `object-store-backup-access-key`、`-secret-key`。
- 库或对象存储走内部 CA 时，`.env` 的 `POSTGRES_CA_FILE`、`OBJECT_STORE_CA_FILE` 写 CA 的主机路径（644）。
- `compose.yaml` 只把 Runtime 端口绑定到 `127.0.0.1`；公网 TLS、域名和反向代理由宿主机 Nginx 管理。

## 3. 首次启动

```bash
$D/start-external.sh $D
```

脚本按顺序做 预检（三个身份、证据桶）→ 迁移（迁移身份）→ 授权 → 核对 → 起 API、Worker → 本机探活，任何一步不对就停。它不起任何数据服务。库里已有数据时不要用它换版：换版先整库导出（`db-backup`，用 API 镜像里的 PG 17 客户端）、核前后快照，做法见 `deploy/world-02/external-swap/`。

本包不会创建企业正式 scope、人员身份、角色分配或 Method Profile 激活记录。启动健康只证明进程就绪；业务使用前，仍需通过控制 CLI 导入经确认的身份与授权，并在目标环境完成备份恢复、业务回归及 Nginx 切换验收。

## 4. 备份：加密与 30 天保留期

2026-11-28 定：每日一份，滚动保留 30 天，加密，到期销毁钥匙（遗忘第一期）。30 天也是被擦除的内容在备份里最长的残留时间。
`db-backup` 的 `dump` 与 `prune` 两步都在 `db_backup.sh` 里，用 API 镜像，不另装东西。

| 文件 | 在哪 | 是什么 |
| --- | --- | --- |
| `<库名>-<UTC 时间>.dump.enc` | `backups/[子目录/]` | pg_dump 自定义格式，用这份自己的钥匙加密（0400） |
| `<同名>.dump.enc.sha256` | 同上 | 密文的 SHA-256，解密前先核 |
| `<库名>-<UTC 时间>.dump.toc` | 同上 | `pg_restore --list` 的目录，只有对象名，不加密 |
| `<库名>-<UTC 时间>.key` | `backup-keys/[子目录/]` | 64 位十六进制的随机钥匙（0400），不打印、不进备份目录 |

- 加密用 `openssl enc -aes-256-cbc -md sha256 -pbkdf2 -iter 10000`：API 镜像的底包（python slim bookworm）本来就带 OpenSSL 3
  （`ca-certificates` 依赖它），恢复的机器上也都有，不加新组件。这个子命令没有带认证的模式，完整性靠密文的 `.sha256`。
- pg_dump 先照旧写成普通文件（管道写出的自定义格式没有数据偏移），取完目录再加密，明文随即删掉，再把密文解开核一遍和明文
  同摘要，`dump` 的输出里有两个摘要（`sha256` 是密文的，`plain_sha256` 是明文的）和钥匙的相对路径。明文只在导出到加密这一段
  留在备份卷上；删的是目录项，不覆写磁盘块。
- 钥匙删了，这份导出连同拷到别处的副本都解不开。拷备份去别处时只拷 `backups/`，钥匙另放；钥匙怎么异地留存见下面「没定的」。
  销毁钥匙也是 `rm`：删的是目录项，不覆写磁盘块，拿得到这块盘原始数据的人在块被复用之前仍可能恢复出钥匙。

每日一份（以部署用户跑，写进 `backups/daily/`；h6 找最新的 h2 目录时跳过 `daily/`，每日备份不影响换版）：

```bash
cd $D && mkdir -p -m 700 backups/daily
docker compose run --rm --no-deps -T --user "$(id -u):$(id -g)" db-backup dump daily
```

保留期：默认只出计划，`--apply` 才删。看的是文件名里的 UTC 时间，早于「现在减 30 天」的导出（连同 `.sha256`、`.toc`）删掉、
钥匙销毁；`backups/` 本身和下面一层子目录（h2 每趟一个、`daily/`）都看，名字不合规的文件不碰；加密之前的明文 `.dump`
同样按名字里的时间删，导出被打断（kill -9）留下的 `.partial`（明文、半截密文、钥匙）也是，汇总里记作 `partials`。h2 目录里别的文件（指纹、旁证、API 日志）不在这一步里删。不连库，也不要连接串。

```bash
docker compose run --rm --no-deps -T --user "$(id -u):$(id -g)" db-backup prune           # 计划：每项一行，最后一行汇总
docker compose run --rm --no-deps -T --user "$(id -u):$(id -g)" db-backup prune --apply   # 删，输出同格式
```

天数可用 `-e BACKUP_RETENTION_DAYS=<1–9999>` 改，不合规退出码 2、什么都不删。删过的再跑一遍无事可做。定时任务不在仓库里装：
第一次 `--apply` 之前先看一遍计划（存量的明文导出会一起列出来），再由本人定时刻装 crontab。

恢复前先解密，再照原来的 pg_restore 做法（h2 的 `manifest.json` 的 `restore_notes`）：

```bash
sha256sum -c <名>.dump.enc.sha256
openssl enc -d -aes-256-cbc -md sha256 -pbkdf2 -iter 10000 -pass file:<钥匙目录>/<名>.key -in <名>.dump.enc -out <名>.dump
sha256sum <名>.dump        # 应等于 dump 输出（或 h2 manifest）里的 plain_sha256
```

没定的：钥匙的异地留存（主机整盘丢了，只有 `backups/` 的异地副本也解不开）；h2 目录里导出以外的文件要不要跟着删。

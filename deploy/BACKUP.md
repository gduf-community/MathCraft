# 生产备份与恢复

## 已有实例升级

在 `/home/s241731638/mathCraft/deploy/` 保存旧版部署包和版本文件。解压**同一新版**的部署包，保留原有 `compose.override.yml`、`backend.env`、`data/`、`redis/` 和网关配置。确认覆盖文件仍指向原数据，备份目录可容纳七天压缩包及一次临时数据库副本。以下命令适用于已有数据库的直接 Compose 部署。

```sh
cd /home/s241731638/mathCraft/deploy/ || exit 1
cp version.env .env
sh upgrade.sh
docker compose ps
docker compose logs --tail 10 backup
```

脚本需要 sudo 创建上级目录下的 `backups/`，默认属主为容器 UID/GID 10001。镜像拉取成功后停止应用，生成 deploy 快照，成功后才迁移并启动。备份失败时服务保持停止，排除权限、空间或数据库故障后重试。单独运行 Alembic 或仅替换镜像会跳过升级前备份。

首次安装没有旧库，先执行 `sudo install -d -m 700 -o 10001 -g 10001 ../backups`，按部署说明初始化后运行 `docker compose up -d --wait`。使用受限入口的独立部署由新版 `mathcraft-ops deploy` 管理，目录为 `/opt/mathcraft/backups/`。

## 日常检查

首次启动如缺少本周期的 daily 包会立即补一份，之后每日北京时间 03:00 在线备份。失败后间隔十分钟重试。超过 25 小时没有成功的日常快照，健康检查会失败。成功后清理超过七天的 daily 和 deploy 包，手动包自行清理。

```sh
docker compose exec -T backup python scripts/backup.py manual
sudo ls -lh ../backups/
```

归档包括主库、Chroma、上传文件、数据目录中的加密密钥和 backend.env。包内含敏感配置，未加密，仅存本机；异地留存需另行加密传输。Redis、网关、证书、版本文件和数据目录下的 tmp 不在包内。在线快照按库分别生成，附件或向量索引可能与主库有时间差，升级回滚优先使用停写的 deploy 包。

## 恢复

1. 暂停访问，运行 `docker compose stop`。保留现有数据、配置及 Redis 目录，再把可信包解压到全新的私有目录。不要覆盖旧 WAL 文件。
2. 对解压后的 `data/mathcraft.db` 和存在的 `data/chroma/chroma.sqlite3` 分别执行 SQLite 的 `PRAGMA integrity_check`，均应返回 `ok`。核对附件、密钥和 backend.env。
3. 使用匹配快照的部署版本，整体换入解压后的 data 和 backend.env，恢复原属主与权限。Redis 使用空目录或同一时点的独立备份。运行 `docker compose up -d --wait`。
4. 验证就绪接口、登录、附件读取和检索。在线备份如缺少后续索引变更，按原文档重建索引后再恢复流量。

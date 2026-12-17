# MathCraft 单机生产部署

含 backup 服务的新版部署包请先看[备份与升级](BACKUP.md)。已有实例用 `sh upgrade.sh` 代替下方的手动迁移流程，首次安装提前创建备份目录。下文旧版示例不包含备份服务。

适用于 GitHub Actions 已发布 `linux/amd64` 前后端 GHCR 镜像和配套部署包的版本。若工作流只生成源码 ZIP、Compose 仍要求本地构建，或脚本与 sudoers 未同时支持 `pull`、`deploy`，请停止并核对发布版本。

服务器使用 Linux amd64、Docker Engine、Compose v2.17+ 和 sudo。管理员通过 SSH 登录，以下服务器安装命令在 root 会话中执行。`/opt/mathcraft` 及父目录由 root 控制。日常运维账号不能写入部署文件、配置、脚本或 Docker socket，也不能加入 docker 组或拥有其他提权权限。

## 发布与上传

1. 在已通过检查的提交上创建并推送版本 tag，例如 `git tag 0.2.0-rc.5` 后执行 `git push origin 0.2.0-rc.5`。按 `.github/scripts/validate-release-tag.cjs` 使用裸 SemVer 2.0.0，例如 `0.2.0` 或 `0.2.0-rc.5+build.7`。禁止 `v` 前缀，主、次、修订号和纯数字预发布标识不能有多余前导零。
2. GitHub Actions 校验 tag 和检查结果后构建并推送两个镜像到 GHCR。镜像标签保留完整版本，仅将 `+` 替换为 `_`，最长 128 个字符，超长请改用较短的版本号，不截断。
3. 管理员登录 GitHub，在对应提交的 Actions 运行页下载 artifact `mathcraft-deploy-<原始版本>`。例如部署包名为 `mathcraft-deploy-0.2.0-rc.5+build.7`，对应 `MATHCRAFT_VERSION=0.2.0-rc.5_build.7`。无 `+` 时该变量等于完整 Git tag。
4. 首次安装先在服务器执行 `install -d -o root -g root -m 0755 /opt/mathcraft/deploy`。升级前先按下文停服备份。将部署包解压后通过 SSH 上传以下六个文件到 `/opt/mathcraft/deploy/`，不保留外层目录。可从本地解压目录执行以下命令，将 `admin@server` 换成实际 SSH 账号和主机。

```sh
tar -cf - compose.yml mathcraft-ops mathcraft.sudoers backend.env.example README.md version.env |
  ssh admin@server 'sudo -n tar -xf - --no-same-owner -C /opt/mathcraft/deploy'
```

上例要求管理员可非交互执行 sudo。否则用 SCP 上传至管理员私有目录，再通过 SSH 提权复制这六个文件。管理员在服务器上核对版本并配置 Compose，每次切换版本都要执行。

```sh
cd /opt/mathcraft/deploy
cp version.env .env
unset MATHCRAFT_VERSION
docker compose -f compose.yml config --images
```

确认前后端均指向目标 GHCR 镜像。私有镜像需在服务器 root 会话登录 GHCR，使用有对应包读取权限的 GitHub 用户名，在密码提示中输入具备 `read:packages` 权限的经典个人访问令牌。不要把令牌写入部署包或环境文件。公开镜像可跳过登录。

```sh
docker login ghcr.io -u GITHUB_USERNAME
```

## 首次安装

在 root 会话中执行，已有配置时跳过复制。确认 UID/GID 10001 专用，宿主机 18080 空闲。

```sh
cd /opt/mathcraft/deploy
install -d -m 0700 /etc/mathcraft
install -d -m 0700 -o 10001 -g 10001 /var/lib/mathcraft/data
test -e /etc/mathcraft/backend.env || install -m 0640 -o root -g 10001 backend.env.example /etc/mathcraft/backend.env
```

用受保护的编辑器编辑 backend.env。APP_ENV 设 production，关闭开发账号，清空所有 DEV_TEACHER_* 和 DEV_STUDENT_*。AUTH_JWT_SECRET 和 AUTH_CODE_SECRET 分别填独立随机值，至少各 32 字节。CORS_ORIGINS 填正式 HTTPS 源（不带尾斜杠），TURNSTILE_ENABLED 设 true，填写正式 TURNSTILE_SITE_KEY、TURNSTILE_SECRET_KEY 和 TURNSTILE_ALLOWED_HOSTNAMES（仅域名）。按需配置 SMTP。保留 data 下的默认路径，数据库和 Redis 地址由 Compose 覆盖。镜像只复制 local_secrets 示例，MinerU 使用个人配置。

```sh
cd /opt/mathcraft/deploy
docker compose -f compose.yml config --quiet
docker compose -f compose.yml pull
docker compose -f compose.yml up -d --wait redis
docker compose -f compose.yml run --rm --no-deps backend alembic upgrade head
docker compose -f compose.yml run --rm backend python scripts/create_admin.py
docker compose -f compose.yml up -d --wait
curl -fsS http://127.0.0.1:18080/api/health/ready
```

已有管理员跳过创建。迁移失败停止发布。通过宿主机 HTTPS 网关转发整个站点到 http://127.0.0.1:18080，保留原始 Host，关闭响应缓冲，允许至少 210 MB 请求体和长连接。生产 Cookie 需要 HTTPS。检查首页、登录和上传。

## 运维授权

首次创建系统组并替换下面的 mcoperator 为实际专用账号。检查 docker 位于 /usr/bin/docker。确认 visudo 校验成功再安装。

```sh
cd /opt/mathcraft/deploy
groupadd -f mathcraft-ops
usermod -aG mathcraft-ops mcoperator
install -o root -g root -m 0755 mathcraft-ops /usr/local/sbin/mathcraft-ops
visudo -cf mathcraft.sudoers && install -o root -g root -m 0440 mathcraft.sudoers /etc/sudoers.d/mathcraft-ops
```

重新登录。JumpServer 仅绑定本服务器的专用运维账号，关闭忽略大小写，确认没有更优先的宽泛放行。按优先级创建两个正则命令组和对应过滤器。

1. 优先级 10，接收

```regex
^sudo /usr/local/sbin/mathcraft-ops (status|ping|start|stop|pull|deploy|(logs|restart)-(backend|frontend|redis))$
```

2. 优先级 90，拒绝

```regex
^[\s\S]+$
```

允许组只接受单个空格和单个动作。先用测试会话确认 status 返回三项服务、ping 返回 PONG，额外参数与普通 docker 命令被拒绝。兜底也会拒绝 cd、ls 等其他命令，勿绑定安装账号。限制该账号文件传输、转发和直接 SSH 入口。日志限最近 100 行，权限仅授予可查看项目日志的人员。

```sh
sudo /usr/local/sbin/mathcraft-ops status
sudo /usr/local/sbin/mathcraft-ops ping
sudo /usr/local/sbin/mathcraft-ops logs-backend
sudo /usr/local/sbin/mathcraft-ops restart-frontend
```

start、stop 控制已有整套容器。restart 和 logs 分别支持 backend、frontend、redis。重启不会应用新镜像。

## 升级和回滚

1. 管理员暂停外部写入，在旧部署目录执行 `docker compose -f compose.yml stop`。备份旧部署包、同目录 `.env`、`/etc/mathcraft/backend.env`、`/var/lib/mathcraft/data` 全目录（含 SQLite、secret.key、索引和附件）及 Redis 卷 `mathcraft-prod_redis_data`。确认旧镜像可用。迁入本地数据时停写后复制 `backend/data` 全部内容，确认属主为 10001:10001，默认新 Redis 不继承旧会话。
2. 管理员按「发布与上传」替换六个文件并复制新版 `version.env` 为 `.env`。对照新版示例补齐后端配置，保留已有密钥。按「运维授权」重新安装脚本和校验通过的 sudoers，确认 JumpServer 已更新允许正则。
3. 运维账号依次执行下列命令。任一步失败立即停止，排查后再继续。升级无需重新创建管理员。

```sh
sudo /usr/local/sbin/mathcraft-ops pull
sudo /usr/local/sbin/mathcraft-ops deploy
sudo /usr/local/sbin/mathcraft-ops status
```

`pull` 使用 root 的 GHCR 登录凭据，仅执行 `docker compose pull backend frontend`，不切换容器。`deploy` 会中断服务并迁移数据库，按以下顺序执行，最后同时重建前后端以刷新代理地址。以下为脚本行为说明，运维账号仅可调用上面的授权命令。

```sh
docker compose pull backend frontend
docker compose stop frontend backend
docker compose up -d --wait redis
docker compose run --rm --no-deps backend alembic upgrade head
docker compose up -d --wait --force-recreate --no-deps backend frontend
```

管理员检查就绪接口和 HTTPS 站点，用已有账号登录并验证上传后恢复流量。若需回滚，保持停写并停止全部服务，恢复旧部署包、对应的 `.env` 和后端配置，重新安装旧版脚本和 sudoers。若已执行迁移或产生写入，先恢复同一备份时点的数据目录和 Redis 卷，注意快照后的写入会丢失。核对旧镜像标签，按上面的 `pull`、`deploy`、`status` 顺序部署旧版本并重复验收。

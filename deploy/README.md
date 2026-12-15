# MathCraft 单机生产部署

以下由管理员通过 SSH 在 Linux 上执行。使用 Docker Engine、BuildKit、Compose v2.17+ 和 sudo。将审核过的仓库版本放在 /opt/mathcraft，整个目录和父目录由 root 控制。日常运维账号不能写入源码、部署文件、配置、脚本或 Docker socket，也不能加入 docker 组或拥有其他提权权限。

## 首次安装

在 root 会话中执行，已有配置时跳过复制。确认 UID/GID 10001 专用，宿主机 18080 空闲。

```sh
cd /opt/mathcraft
install -d -m 0700 /etc/mathcraft
install -d -m 0700 -o 10001 -g 10001 /var/lib/mathcraft/data
test -e /etc/mathcraft/backend.env || install -m 0640 -o root -g 10001 backend/.env.example /etc/mathcraft/backend.env
```

用受保护的编辑器编辑 backend.env。APP_ENV 设 production，关闭开发账号，清空所有 DEV_TEACHER_* 和 DEV_STUDENT_*。AUTH_JWT_SECRET 和 AUTH_CODE_SECRET 分别填独立随机值，至少各 32 字节。CORS_ORIGINS 填正式 HTTPS 源（不带尾斜杠），TURNSTILE_ENABLED 设 true，填写正式 TURNSTILE_SITE_KEY、TURNSTILE_SECRET_KEY 和 TURNSTILE_ALLOWED_HOSTNAMES（仅域名）。按需配置 SMTP。保留 data 下的默认路径，数据库和 Redis 地址由 Compose 覆盖。镜像只复制 local_secrets 示例，MinerU 使用个人配置。

```sh
cd /opt/mathcraft/deploy
docker compose -f compose.yml config --quiet
docker compose -f compose.yml build
docker compose -f compose.yml up -d --wait redis
docker compose -f compose.yml run --rm backend alembic upgrade head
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
^sudo /usr/local/sbin/mathcraft-ops (status|ping|start|stop|(logs|restart)-(backend|frontend|redis))$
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

## 升级和恢复

管理员停服后备份 /var/lib/mathcraft/data 全目录（含 SQLite、secret.key、索引和附件）、配置及 Redis 卷 mathcraft-prod_redis_data。迁入本地数据时停写后复制 backend/data 全部内容，确认属主为 10001:10001，默认新 Redis 不继承旧会话。更新受信代码后重复构建、启动 Redis、迁移和 up 步骤，跳过创建账号。更换后端容器时同步重建前端以刷新代理地址。回滚需恢复匹配版本的代码、配置和数据快照。

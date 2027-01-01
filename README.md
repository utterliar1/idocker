# idocker · 爱快 Docker 容器就地更新器

[![ci](https://github.com/utterliar1/idocker/actions/workflows/ci.yml/badge.svg)](https://github.com/utterliar1/idocker/actions/workflows/ci.yml)
[![ghcr](https://img.shields.io/badge/ghcr.io-utterliar1%2Fidocker-blue)](https://github.com/utterliar1/idocker/pkgs/container/idocker)

爱快（iKuai）4.0 Docker 容器的就地更新器：走爱快原生 API 更新容器、不脱离它的编排层，
带一个可视化 Web 管理台。跑在 NAS 的 Docker 里，管路由器上的容器、镜像、网络、Compose
编排、定时任务与操作审计。

不挂 `docker.sock`、不需要 SSH、不提权 root、不依赖任何漏洞。更新时先比对上游镜像的
内容指纹确认有新版，再把现有容器的挂载、环境变量、启动命令、网络、固定 IP、自启状态
原样读回，只换 tag 就地更新——爱快后台看到的配置始终一致。

![概览](webapp/screenshots/01-概览.png)

## 功能

- **版本检测**：按内容指纹（本地镜像 ID vs 上游 amd64 子清单 config digest）判断是否
  最新，不信爱快那句「已存在相同内容」；锁定在版本号 tag 的容器额外比对同线更高版本，
  并识别搬运中断后「停在版本号 tag 且内容等于 latest」的卡死状态。
- **就地更新与搬运**：六步可视化流程 + 实时日志；`docker_container.update` 抛异常时
  回读定性，容器消失按更新前快照重建并验证 running + tag，单容器失败不中断整批。
  切回 latest 时自动搬运，绕开爱快「同名 tag 拒绝重拉」的死结。
- **中断恢复**：更新/搬运意图（阶段 + 重建快照）落盘 `/data/intents.json`，进程被杀或
  NAS 重启后启动对账：消失的自动重建，其余在概览横幅提示处置。
- **IPAM 提示**：容器消失、卡 `Created` + 固定 IP、网络成员数异常写持久标记
  `/data/ipam.json`，概览持续提示（成因见
  [docs/ipam-endpoint-ghost.md](docs/ipam-endpoint-ghost.md)）。
- **管理台**：容器启停/重启/日志/详情/选版本/新建，镜像搜索拉取（被占用拒绝删除），
  网络与 Compose 编排管理，Docker 服务设置与加速源编辑。所有写操作回读确认后才报成功，
  且与更新任务互斥（任务在跑时管理写返回 409）。
- **检测豁免名单**：容器行「自动检测」开关关掉后跳过页面自动检测与定时「只检测」；
  手动检查、定时立即执行、定时自动更新的显式目标不受影响。
- **定时任务**：每 N 分钟或每天定点，只检测或检测到新版就更新，可指定目标容器；
  撞上正在跑的任务记「已跳过」并稍后重试，不堆积。
- **审计与通知**：管理动作、登录成功/失败、登出、设置与定时任务变更、手动任务创建
  都留痕，密码类字段与 `env` 自动打码；任务结束可推通用 webhook / PushPlus。
- **演练模式**：顶栏开关打开后只打印将要发出的请求，不动任何容器。第一次使用先演练。

## 快速开始

镜像由 CI 构建发布在 `ghcr.io/utterliar1/idocker`，不用自己 build。下面以飞牛 NAS 为例，
其它 Docker 宿主机把路径换掉即可。生产建议把 `image` 固定到版本号 tag（当前
`1.6.10`），升级/回滚只改这一行。

```bash
mkdir -p /vol1/1000/docker/idocker/data && cd /vol1/1000/docker/idocker

cat > docker-compose.yml <<'YAML'
services:
  idocker:
    image: ghcr.io/utterliar1/idocker:1.6.10
    container_name: idocker
    restart: unless-stopped
    read_only: true                 # app 只写 /data 与 /tmp
    tmpfs: ["/tmp:size=16m,mode=1777"]
    cap_drop: ["ALL"]
    security_opt: ["no-new-privileges:true"]
    mem_limit: 512m
    cpus: 1.0
    ports:
      - "3001:8088"                 # 左边是对外端口（8088 常被 filebrowser 占）
    environment:
      IKUAI_URL: "192.168.123.1"    # 爱快后台地址，只写 IP 也行
      IKUAI_USER: "admin"
      IKUAI_PASS: "你的爱快密码"
      AUTH_USER: "admin"            # 网页登录账号（与 AUTH_PASS 必须成对设置）
      AUTH_PASS: "你的网页访问密码"  # 改成自己设的强密码；照抄占位符会被拒绝登录
      PULL_TIMEOUT: "1800"          # 等镜像下载秒数（代码兜底 900，模板默认 1800，页面设置优先）
      TZ: "Asia/Shanghai"
    volumes:
      # 写宿主机绝对路径。用 ./data 时 Docker 按「执行 compose 的机器」解析，
      # 在别的机器/容器里跑 compose 会挂进一个新建的空目录，历史和定时任务就没了。
      - /vol1/1000/docker/idocker/data:/data
YAML

docker compose up -d
docker compose logs -f              # 看到启动横幅即成功
```

浏览器打开 `http://<NAS 地址>:3001`，用 `AUTH_USER` / `AUTH_PASS` 登录。
数据目录要让容器里的 `appuser`（uid 1000）能写，属 root 就 `chown 1000:1000`。
拉不动 ghcr.io 就给镜像名加加速前缀，如 `docker.1ms.run/ghcr.io/utterliar1/idocker:1.6.10`。

第一次更新请先挑一个不关键的容器：开演练跑一遍核对请求体（挂载、环境变量、启动命令、
IP、自启），关掉演练真跑一次，再到爱快后台核对配置无变化，然后才放开给其他容器和定时任务。

### 本地构建（可选）

不想拉 GHCR 镜像时，用仓库 `webapp/` 里的模板本地构建：`cp webapp/.env.example
webapp/.env` 改好密码后，在 `webapp/` 目录 `docker compose up -d --build`。注意模板用
命名卷 `ikuai-updater-data` 存数据（卷名刻意不改，改名等于换空卷丢数据）；从命名卷
形态切到上面快速开始的 bind mount 形态时，先把卷里数据拷出来再切换。模板里
`AUTH_PASS` / `IKUAI_PASS` 是必填（无默认值），没在 `.env` 设置时 compose 直接报错，
不会用公开占位符起服务；`.env` 含明文密码，权限收 600、不入库。

构建唯一需要联网的是基础镜像。拉不到 docker.io 时在 `.env` 里把 `BASE_IMAGE` 换成
加速源前缀，如 `docker.1ms.run/library/python:3.13-alpine`（飞牛默认源
`docker.fnnas.com` 曾返回 401 且不回退官方源）。第三方镜像站内容未经官方校验，有
投毒风险，只在官方源确实拉不到时临时用，构建后建议核对 digest。基础镜像不钉 digest
是刻意取舍：上游月度安全更新会让钉死的 digest 让 CI 变脆、且错过补丁；靠 CI 冒烟 +
固定本项目版本 tag 控制风险。想钉可写 `python:3.13-alpine@sha256:<digest>`。

## 配置

优先级（高 → 低）：页面上改过并存进 `/data/settings.json` 的值（`pull_timeout`、
`notify_mode`、检测豁免名单）> 环境变量 > 代码兜底默认；其余配置只读环境变量。
`/data/config.json` 可覆盖 `load_config` 的字段（router/registries/timeout/pull_timeout/
dry_run/data_dir），损坏时隔离备份并强制演练模式启动。

| 变量 | 默认 | 说明 |
|---|---|---|
| `IKUAI_URL` | —（必填） | 爱快后台地址，`192.168.123.1` 或 `https://192.168.123.1` |
| `IKUAI_USER` / `IKUAI_PASS` | —（必填） | 爱快登录账号密码 |
| `AUTH_USER` / `AUTH_PASS` | —（成对必填） | 网页登录账号密码；只设一个或密码是文档占位符时 fail-closed 拒绝一切登录，短于 12 位启动告警。都不设 = 关闭认证（仅限可信内网，启动会大声告警） |
| `SESSION_SECRET` | 随机生成存 `/data/session.json`（600） | 外部注入会话签名密钥；换了它所有登录态失效，一般不用设 |
| `COOKIE_SECURE` | 按 `X-Forwarded-Proto` 自动判断 | `1`/`true`/`yes` 强制 Secure cookie + HSTS（只经 HTTPS 反代暴露时用；局域网 HTTP 直连设了会登不上） |
| `ALLOWED_HOSTS` | 未设不启用 | Host 白名单防 DNS rebinding，逗号分隔：域名（任意端口）/ 域名:端口 / IP:端口 / `*.example.com`。启用时列全反代域名、局域网 IP 与 `localhost` |
| `WEB_HOST` | `0.0.0.0` | 容器内监听地址 |
| `WEB_BIND` | `0.0.0.0` | 仅 compose 模板用：宿主机端口绑定地址；反代与本服务同宿主机时可设 `127.0.0.1` |
| `WEB_PORT` | `8088` | 容器内监听端口（compose 模板里固定 8088，对外端口改 `ports` 左边） |
| `WEB_MAX_CONCURRENT` | `32` | 最大并发连接，超限直接 503 + `Retry-After` |
| `PULL_TIMEOUT` | 代码兜底 `900`，compose/`.env` 模板默认 `1800` | 等镜像下载完成的秒数；页面设置里改过的值优先 |
| `HTTP_TIMEOUT` | `20` | 单次访问爱快接口的超时秒数 |
| `DRY_RUN` | `0` | `1`/`true`/`yes` = 全程只演练（含定时任务），不改任何容器 |
| `REGISTRIES` | 内置三个加速源 | 仅兜底：上游检测优先用爱快 Docker 服务设置里配的加速源，读不到才用这里 |
| `NOTIFY_WEBHOOK_URL` / `NOTIFY_WEBHOOK_TOKEN` | — | 通用 webhook 通知，token 放 `X-Notify-Token` 头；只允许 http/https |
| `NOTIFY_PUSHPLUS_TOKEN` | — | PushPlus 微信推送 |
| `NOTIFY_ON` | `fail` | `off` / `fail` / `always`，页面上也能改 |
| `DATA_DIR` | `/data` | 数据目录（镜像里已设，一般不用改） |
| `CONFIG_FILE` | `$DATA_DIR/config.json` | 配置覆盖文件路径 |
| `DEBUG` | 未设 | 设任意值时把 HTTP 访问日志打到 stderr |
| `TZ` | 镜像默认 `Asia/Shanghai` | 时区 |
| `BASE_IMAGE` | `python:3.13-alpine` | 仅本地构建用（build arg）；拉不到 docker.io 时换加速源，风险见「本地构建」 |

通知渠道只从环境变量读，页面只显示「配了哪些」，完整 URL 和 token 不下发浏览器。

## 安全说明

这个页面持有路由器凭据，未认证等于把路由器操作权限开放给能连到端口的人。

- **务必设强 `AUTH_PASS`**（12 位以上）。登录是标准表单页（密码管理器可自动填充），
  会话 cookie `HttpOnly` + `SameSite=Lax`，保持 3 天；签名密钥随机存
  `/data/session.json`（600）与密码解耦，token 不含明文用户名，登出服务端撤销该会话
  （旧 cookie 立即失效）。改密码不踢已有会话；全量撤销删 `/data/session.json` 后重启。
  同一来源连错 5 次锁定 60 秒，Basic 与表单共用限流；`curl -u 账号:密码` 仍可用。
- **不要直接映射到公网。** 必须经反代暴露时确保反代走 HTTPS（HTTPS 下 cookie 自动带
  `Secure` 并下发 HSTS，也可 `COOKIE_SECURE=1` 强制），密码足够长，并设
  `ALLOWED_HOSTS` 白名单；反代与本服务同宿主机时 `WEB_BIND=127.0.0.1` 收窄绑定，
  反代在路由器上时不要设（会连不上）。
- compose 里有明文密码，文件权限保持 600，不要提交到 Git。审计日志自动打码，
  不会成为第二份凭据副本。
- 容器以非 root（`appuser`）运行，模板带 `read_only` + tmpfs `/tmp`、`cap_drop: ALL`、
  `no-new-privileges` 与资源限额；请求有 socket 超时与并发上限。

## 升级与回滚

发布走 GitHub/GHCR：推 `main` 后 CI 跑三套回归、构建推
`ghcr.io/utterliar1/idocker`（`latest` + `sha-<commit>` + 版本号），冒烟通过后自动打
`v<版本号>` tag。NAS 上不构建、不传源码，只拉镜像。

```bash
cd /vol1/1000/docker/idocker

# 1. 先备份 compose 与 data/（data 里是设置、定时任务、豁免名单、历史与审计）
cp docker-compose.yml docker-compose.yml.bak
tar czf idocker-data-backup.tgz data

# 2. 把 compose 里的 image tag 改成新版本号，然后拉取并重建容器
docker compose pull
docker compose up -d

# 3. 验证：容器 healthy、health 返回新版本号、页面能登录
docker compose ps
curl -s http://127.0.0.1:3001/api/health   # 开了认证时未登录返回 401 也说明服务活着
docker compose logs --tail 40
```

- **不要覆盖或清空 `data/`**，升级只换镜像；`volumes` 保持宿主机绝对路径不变。
- 改 tag 时只动 `image` 一行，内联环境变量、端口、网络都保留。
- 回滚就是把 `image` tag 改回上一版本号，再 `docker compose pull && docker compose up -d`；
  数据格式向后兼容时不用动 `data/`，真要恢复就停容器后用备份包还原。

## 使用要点

- **打开页面自动检测**（10 分钟内旧结果复用），结论在容器页顶部概览条；可更新容器
  置顶高亮。点更新先弹确认框列出动谁、各重启一次，确认后执行面板逐步点亮：
  `登录爱快 → 读取容器配置 → 拉取新镜像 → 等待下载完成 → 就地更新容器 → 验证运行状态`。
- **锁定版本**：`vaultwarden:1.37.5` 这类纯版本号 tag 会比对同前缀同后缀的更高版本
  （`1.37.5-alpine` 是另一条产品线，不互判；`latest`/`ssh`/`slim` 等语义 tag 不参与）。
  行内「版本」可选 tag 或手填，下发前先问上游 tag 是否存在，不存在立刻失败——爱快对
  不存在的 tag 不报错，只会排一个永远下不完的任务。
- **快捷入口**：`#containers` 等 hash 直达页面；`?autorun=check` 打开时先弹确认再检测
  （不再自动发起）；`?autorun=update&container=<名>&dry=1` 预览更新（强制演练、双重确认）；
  `?autorefresh=300` 自动刷新间隔（默认 60 秒，5~3600）；`?autocheck=0` 关自动检测。
- **判断口径**：认容器自己声明的 tag，不看镜像记录的标签集合（一条记录可能同时挂
  `1.37.3,latest`）；坏加速源重试一次后进 600 秒冷却，HTTP 404 不算坏源；
  tag 预检三态 `yes`/`no`/`unknown`，只有全源明确 404 才判不存在。

## HTTP API

页面能力都能用 `curl` 调。开了认证时用 `-u 账号:密码`，或先 `POST /api/login` 拿 cookie。

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/login` · `/api/logout` | 登录（下发会话 cookie）/ 登出（服务端撤销会话） |
| GET | `/api/health` | 健康检查，不缓存 |
| GET | `/api/overview` | 容器（含 repo/tag、CPU、内存、上游状态、alerts）、镜像数、磁盘、最近任务 |
| GET | `/api/stats` · `/api/containers` | 各容器实时资源 / 容器列表 |
| GET | `/api/containers/<name>` · `/logs?minutes=30` | 容器详情 / 日志 |
| POST | `/api/containers/action` · `/api/containers/create` | `{name, action}` 启停重启删除 / 新建容器 |
| GET | `/api/tags?image=<repo>` | 镜像可用版本 |
| GET | `/api/images` · `/api/images/search?keyword=nginx&page=1` | 本地镜像 / 在线搜索 |
| POST | `/api/images/pull` · `/api/images/delete` | `{repo, tag}` 拉取 / 删除 |
| GET/POST | `/api/networks` | 列表 / `{action: add\|delete, ...}` |
| GET | `/api/compose` · `/api/compose/<id>/logs` | 编排项目 / 项目日志 |
| POST | `/api/compose/action` · `/api/compose/create` | `{id, action}` up/down/restart/clean / 新建 |
| GET | `/api/server/disks` · `/api/audit?limit=100` | Docker 磁盘 / 操作审计 |
| POST | `/api/server/mirrors` · `/api/server/action` | 写加速源 / Docker 服务启停 |
| POST | `/api/check` · `/api/update` | 起检测 / 更新任务，返回 `job_id` |
| GET | `/api/jobs/<id>` · `/api/jobs/<id>/stream` | 任务快照 / SSE 事件流 |
| GET | `/api/history` · `/api/history/<id>` | 历史摘要 / 单条详情（含完整日志） |
| GET | `/api/config` · `/api/server` | 前端可见配置（无凭据）/ Docker 服务设置 |
| GET/POST | `/api/settings` · `/api/schedules` | 下载超时与通知 / 定时任务 |
| POST | `/api/alerts/clear` | 清除意图/IPAM 提示标记（`{kind: intent\|ipam}`） |

写接口一律「先做、再回读、最后返回真实状态」：爱快写接口是异步的，`update`/`add`
甚至返回空 body，「回 Success」不等于生效。

## 排错

| 症状 | 原因与处理 |
|---|---|
| 更新报「未在超时内确认下载完成」 | 镜像还在后台拉。调大 `PULL_TIMEOUT` 再试，或先在爱快后台手动拉好。超时只跳过该容器，绝不拿旧镜像重建 |
| 概览横幅提示意图/IPAM 标记 | 上次更新中断或出现孤儿端点迹象。按横幅建议处置（切回 latest / 重建网络等），处理完点清除；IPAM 成因见 [docs/ipam-endpoint-ghost.md](docs/ipam-endpoint-ghost.md) |
| 容器卡 `Created` 报 `Address already in use` | Docker IPAM 孤儿端点，不是 IP 被真实设备占。删容器重建、`docker_server down → up` 都无效，只能重建网络，见上 |
| 历史、定时任务全没了 | 挂载写成了相对路径 `./data`，被执行 compose 的机器解析成空目录。改宿主机绝对路径重建，数据会回来 |
| 版本检测全部「查询失败」 | 检测用爱快 Docker 服务设置里的加速源。先在爱快后台确认源可用；日志会写命中哪个源、什么原因 |
| 检测一直「首次记录」 | `state.json` 刚建，第一次只记录基线，第二次开始才能判断有没有新版 |
| 端口映射栏是空的 | 接口只返回容器侧端口。爱快 `doc_docker` 网络路由直连，访问 `容器IP:端口` 即可，本来就不需要映射 |
| 面板全部「读取失败」，日志 401 | `IKUAI_URL` 带了 `http://`，爱快 302 到 https 时 POST 被降级。工具会自动改 https 重试，也可以直接写 `https://...` |
| 容器 Up 但服务打不开 | 多半是镜像换了 entrypoint、旧 `cmd` 被带过去。清空该容器 `cmd`；工具更新后会核查启动日志并告警 |
| 时间不对 | 确认 `TZ=Asia/Shanghai` |

## 开发

零依赖：Python 标准库 + 原生 JS，没有 pip 包、没有前端构建。Python 3.13 + Node 22。

```bash
python tests/test_webapp.py        # 后端回归：假爱快 + 真 server
node tests/test_frontend.js        # 前端自动刷新时序（DOM 桩跑真 app.js，约 25 秒）
node tests/test_frontend_ux.js     # 前端交互与状态呈现（DOM 桩跑真 app.js）
python -m compileall -q webapp/app tests tools
```

CI（`.github/workflows/ci.yml`）四关串行：test（三套回归）→ build（推 GHCR，PR 不推）→
smoke（真拉镜像起容器探活 + 认证链路）→ tag（冒烟全绿后自动打 `v<版本号>`）。
发版本不用手动打 tag：改 `webapp/app/server.py` 的 `VERSION`（与
`webapp/docker-compose.yml` 的镜像 tag 对齐）后推 `main` 即可。

改代码前读 [AGENTS.md](AGENTS.md)（不变量与坑）和
[docs/API_REFERENCE.md](docs/API_REFERENCE.md)（爱快接口实测参考）。

## 仓库结构

```
webapp/            Web 管理台（部署形态）
├── Dockerfile / docker-compose.yml / .env.example
├── screenshots/   实机截图
└── app/           server.py（HTTP+路由+SSE）· ikuai_api.py（爱快 API 客户端）
                   jobs.py（检测/更新任务引擎）· docker_ops.py（管理操作+回读）
                   audit.py · notify.py · scheduler.py · store.py · healthcheck.py
                   static/（index.html · style.css · app.js）
tests/             三套零依赖回归 + mock_router.py（假爱快），CI 只跑这里
tools/             辅助工具（不属于应用）：接口挖掘、浏览器抓包、fnOS SSH 助手
tools/probes/      真机探针/验证脚本，默认只读或只打印，写操作要加 --go
docs/              API_REFERENCE.md（接口参考）· ipam-endpoint-ghost.md（IPAM 孤儿）
                   CODE_REVIEW.md（v1.4.0 历史审查，条目已修复，留档）
registry-cache/    可选：飞牛侧 pull-through 镜像缓存方案（见其 README）
```

`/data` 里是 `settings.json`（超时/定时任务/豁免名单）、`state.json`（digest 基准）、
`last_check.json`、`history.json`、`audit.json`、`session.json`、`intents.json`、
`ipam.json`。除设置与会话外都是可再生元数据，但备份升级时整目录一起备。数据文件写入为 0600 +
fsync；损坏时先隔离为 `.corrupt-<时间戳>` 再回退默认，不静默覆盖原文件。

固件升级后接口可能变化，用挖掘工具重新提取：

```bash
python tools/mine_ikuai_api.py -k docker
```

它登录爱快、拉下全部前端 JS 分片、把 `/Action/call` 调用点导出到 `_mine/`（已 gitignore）。

## 已知限制

- 爱快 Docker 接口是**未公开接口**（逆向实测，见
  [docs/API_REFERENCE.md](docs/API_REFERENCE.md)）。3.7 → 4.0 改过一次，固件升级后
  先开演练模式跑一遍再真更新。
- 接口覆盖容器/镜像/网络/Compose/服务设置五块；没有 exec 终端、volume 管理、prune、
  历史监控曲线与事件流。进容器敲命令仍用 SSH 或爱快自带终端；镜像清理逐个删（有占用保护）。
- 更新会**重启容器**，有短暂中断，建议低峰期或定时任务定点执行。
- CPU/内存每次现查（爱快无批量接口），容器多时概览刷新稍慢（有 3 秒短缓存）。
- 固定 IP 容器的 IPAM 孤儿端点只能靠重建网络处置，工具只做标记与提示，不自动修。

## 其他路线（已评估，不推荐）

| 方案 | 结论 |
|---|---|
| 容器内跑 Watchtower 全自动重建 | 需路径穿越挂载宿主机 `docker.sock`（4.0 已在 UI 层修补），且重建的容器脱离爱快编排层，后台状态会乱 |
| 提权 root 后用 docker CLI / compose | 非官方支持，固件升级可能失效，改错容易把路由搞挂 |
| 3.7 及更早固件 | 用 `tools/capture-ikuai-api.js` 抓一次包，照 [docs/API_REFERENCE.md](docs/API_REFERENCE.md) 的格式手工套模板 |

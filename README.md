# 爱快 Docker 容器自动更新工具（4.0 原生 API 版）

[![ci](https://github.com/utterliar1/idocker/actions/workflows/ci.yml/badge.svg)](https://github.com/utterliar1/idocker/actions/workflows/ci.yml)
[![ghcr](https://img.shields.io/badge/ghcr.io-utterliar1%2Fidocker-blue)](https://github.com/utterliar1/idocker/pkgs/container/idocker)

带可视化界面的 Web 管理台，跑在 NAS 的 Docker 里，管**爱快（iKuai）4.0 路由器**上的
Docker：容器、镜像、网络、Compose、服务设置、定时任务、操作审计，全在一个界面里。

直接调用爱快自己的 `POST /Action/call` 接口完成容器更新：**不依赖任何漏洞、不需要 SSH、
不需要提权 root、也不会脱离爱快的编排层**（爱快后台里看到的配置始终一致）。

镜像已自动构建发布在 `ghcr.io/utterliar1/idocker`，一段 compose 就能在 NAS 上跑起来，
部署与使用细节见 [`webapp/README.md`](webapp/README.md)。接口细节全部记录在
[`API_REFERENCE.md`](API_REFERENCE.md)。

> 早期版本还有一个等价的命令行工具（`ikuai_docker_updater.py`），已删除：它与 Web 版
> 两套实现逐渐分叉，而它挂计划任务定时检测/更新的用途，Web 版自带的定时任务已经覆盖。

---

## 一句话原理

爱快 4.0 的容器界面背后只有两个动作，工具做的就是把它自动化：

```
① docker_image.install    拉取新版本镜像
② docker_container.update 用原配置 + 新 tag 就地更新容器
```

关键是 **② 的配置不用你手填**——直接从 `docker_container show` / `inspect` 把现有容器的
挂载、环境变量、启动命令、网络、IP、自启状态原样读回来，只把 tag 换掉。

```
读容器现有配置 ─┐
                ├──▶ docker_container.update ──▶ 容器用新镜像重启，配置一字不改
拉取新版本镜像 ─┘
```

更新前先比对上游镜像的内容指纹确认有新版；更新流程六步可视化、实时日志；
`docker_container.update` 抛异常时会回读定性，容器消失则按更新前快照重建并验证
running + tag，单个容器失败不中断整批。

---

## 快速开始

```bash
mkdir -p /vol1/1000/docker/idocker/data && cd /vol1/1000/docker/idocker

cat > docker-compose.yml <<'YAML'
services:
  idocker:
    image: ghcr.io/utterliar1/idocker:latest
    container_name: idocker
    restart: unless-stopped
    read_only: true                 # app 只写 /data 与 /tmp
    tmpfs: ["/tmp:size=16m,mode=1777"]
    cap_drop: ["ALL"]
    security_opt: ["no-new-privileges:true"]
    mem_limit: 512m
    cpus: 1.0
    ports:
      - "3001:8088"                 # 左边是对外端口
    environment:
      IKUAI_URL: "192.168.123.1"    # 爱快后台地址，只写 IP 也行
      IKUAI_USER: "admin"
      IKUAI_PASS: "你的爱快密码"
      AUTH_USER: "admin"            # 网页登录账号（与 AUTH_PASS 必须成对设置）
      AUTH_PASS: "你的网页访问密码"  # 必须改成自己设的强密码；照抄占位符会被拒绝登录
      PULL_TIMEOUT: "1800"          # 等镜像下载秒数（代码兜底 900，模板默认 1800，页面设置优先）
      TZ: "Asia/Shanghai"
    volumes:
      # 写宿主机绝对路径。用 ./data 时，Docker 是按「执行 compose 的那台机器」解析的，
      # 在别的机器/容器里跑 compose 会挂进一个新建的空目录 —— 历史和定时任务就没了。
      - /vol1/1000/docker/idocker/data:/data
YAML

docker compose up -d
```

然后浏览器打开 `http://<NAS 地址>:3001` 登录。完整说明（环境变量、通知、定时任务、
演练模式、已知边界）见 [`webapp/README.md`](webapp/README.md)。

## 部署与升级

发布走 GitHub/GHCR：推 `main` 后 CI 跑三套回归、构建推
`ghcr.io/utterliar1/idocker`（`latest` + `sha-<commit>` + 版本号，如 `:1.6.7`），
冒烟通过后自动打 `v<版本号>` tag。NAS 上不构建、不传源码，只拉镜像。

建议把 compose 的 `image` 固定到版本号（如 `ghcr.io/utterliar1/idocker:1.6.7`），
不要长期用 `latest`，这样升级和回滚都是改一行 tag。升级步骤：

```bash
cd /vol1/1000/docker/idocker

# 1. 先备份 compose 与 data/（data 里是设置、定时任务、豁免名单、历史与审计）
cp docker-compose.yml docker-compose.yml.bak
tar czf idocker-data-backup.tgz data

# 2. 把 compose 里的 image tag 改成新版本号，然后拉取并重建容器
#    image: ghcr.io/utterliar1/idocker:<新版本号>
docker compose pull
docker compose up -d

# 3. 验证：容器 healthy、health 返回新版本号、页面能登录
docker compose ps
curl -s http://127.0.0.1:3001/api/health   # 开了认证时未登录返回 401 也说明服务活着
docker compose logs --tail 40
```

注意：

- **不要覆盖或清空 `data/`**，升级只换镜像；`volumes` 保持宿主机绝对路径不变。
- 改 tag 时只动 `image` 一行，内联环境变量（`AUTH_*` / `IKUAI_*`）、端口、网络都保留；
  compose 里有明文密码，文件权限保持 600。
- 回滚就是把 `image` tag 改回上一版本号，再 `docker compose pull && docker compose up -d`；
  数据格式向后兼容时不用动 `data/`，真要恢复就停容器后用上面的备份包还原。
- 旧的一键同步部署脚本 `deploy_webapp.py` 已删除：它会覆盖远端 compose 且无备份，
  与现在的 GHCR 路线重复。

## 能做什么

| 页面 | 内容 |
|---|---|
| **概览** | 容器数、镜像数、可更新数、Docker 磁盘占用；资源占用 TOP；最近任务与最近操作 |
| **容器** | 列表（镜像 / 状态 / CPU / 内存 / 上游版本）；搜索与筛选；启动、停止、重启、日志、详情、选版本、更新、删除；新建容器；每行可关「自动检测」（检测豁免名单） |
| **镜像** | 本地镜像（大小、拉取时间、被哪些容器使用）；在线搜索并拉取；被占用的镜像拒绝删除 |
| **网络** | 子网、网关、成员容器；新建网络；还有容器在用就不能删 |
| **编排** | Compose 项目列表与日志；启动、停止、重启、清理；新建项目 |
| **定时任务** | 每 N 分钟或每天定点；只检测 / 检测到新版就更新；可指定目标容器 |
| **执行历史** | 最近 60 次执行：成功失败、每步耗时、完整日志，可一键复制 |
| **操作审计** | 手动管理动作、登录成功/失败（含爆破尝试）、登出、设置与定时任务变更、手动任务创建都留痕（含失败），`env`、密码类字段自动打码 |

顶栏有「演练」开关：打开后检测/更新只打印将要发出的请求，不对路由器做任何修改，
第一次使用建议先演练一遍核对请求体。

---

## 目录

| 文件 | 作用 |
|---|---|
| `webapp/` | **Web 管理台**（容器 / 镜像 / 网络 / 编排 / 定时任务 / 审计 + 六步更新流程），Docker / 飞牛部署用，见 `webapp/README.md` |
| `API_REFERENCE.md` | 爱快 4.0 Docker 接口完整参考（实测） |
| `mine_ikuai_api.py` | 接口挖掘工具，固件升级后用来重新提取接口 |
| `capture-ikuai-api.js` | 浏览器抓包脚本（记录前脱敏，导出文件已 gitignore，仍按敏感文件处理） |
| `_test/` | 本地回归测试（假爱快 + DOM 桩，零依赖，CI 跑 `test_webapp.py` / `test_frontend*.js`）；其余 `probe_*` / `do_update.py` 等是真机脚本，默认只打印将做什么、加 `--go` 才执行 |
| `docs/` | 专题记录（如固定 IP 容器的 IPAM 孤儿端点问题） |
| `.github/workflows/ci.yml` | CI：验证 → 构建推 ghcr.io（latest + sha + 版本号）→ 冒烟测试 → 自动打版本 tag |

---

## 首次使用建议

更新会**重启容器**，所以第一次请这样验证：

1. 挑一个**不关键、能接受短暂中断**的容器
2. 打开顶栏「演练」开关跑一次更新，核对日志里的请求体：挂载路径、环境变量、启动命令、IP、自启
3. 关掉演练真正跑一次，然后到爱快后台核对容器配置有没有变化
4. 确认没问题，再放开给其他容器和定时任务

---

## 常见问题

**Q：更新报「未在超时内确认下载完成」**

镜像还在后台拉（大镜像走国内加速源也可能很慢）。把 `PULL_TIMEOUT` 调大再试，
或者先在爱快后台手动把镜像拉好再更新。

**Q：端口映射那一栏是空的**

接口只返回容器侧端口（`PrivatePort`），不返回宿主端口。爱快的 `doc_docker` 网络
（`192.168.3.0/24`，网关是路由器 LAN 地址）是**路由直连**的，本来就访问 `容器IP:端口`，
不需要映射。如果你确实做过端口映射，更新前请在爱快后台截图记下来。

**Q：检测一直是「首次记录」**

`state.json` 是刚建的，第一次只记录基线，第二次开始才能判断"有没有新版本"。

**Q：某个镜像一直「查询失败」**

单个 Docker 加速源常对部分镜像返回 403。工具会自动把坏源挪到回退链末尾冷却，
也可以在爱快后台的镜像加速源设置里调整顺序或增删。

**Q：容器更新后标签/配置不对**

更新用的是"读现有配置 → 原样回填"的策略，理论上不会改配置。真出问题就到爱快后台
手工改回来（挂载目录里的数据一直都在，不会丢）。

**Q：爱快固件升级后接口变了怎么办**

```bash
python mine_ikuai_api.py -k docker
```

它会登录爱快、拉下全部前端 JS 分片、把 `/Action/call` 的调用点连同上下文导到 `_mine/`，
直接就能读出新的 `func_name` / `action` / `param`。

---

## 风险与边界

- **更新会重启容器**，有短暂服务中断，建议放低峰期（定时任务可设定点执行）。
- **`add` / `update` 是异步的**：成功时爱快返回**空响应体**，不是 JSON。所以工具靠
  "之后重新查容器列表"来确认结果，而不是靠返回值。
- **API 是未公开接口**。3.7 → 4.0 之间改过一次（`func_name` 从 `docker` 拆成了
  `docker_container` / `docker_image` / `docker_server` 等）。固件升级后先开演练模式跑一遍。
- **凭据**：爱快密码和网页密码在 compose 环境变量里明文，compose 文件请收紧权限（600），
  不要提交到 Git；审计日志里的密码类字段会自动打码。经反向代理暴露到公网时，
  务必用强 `AUTH_PASS` 并确认代理走 HTTPS（HTTPS 下 cookie 自动带 `Secure` 并下发 HSTS，也可设 `COOKIE_SECURE=1` 强制）；建议同时设 `ALLOWED_HOSTS` 白名单防 DNS rebinding。会话密钥存 `/data/session.json`（600），登出即撤销该会话。

---

## 附：其他路线（已评估，不推荐）

| 方案 | 结论 |
|---|---|
| 容器内跑 Watchtower 全自动重建 | 需要利用 `..` 路径穿越挂载宿主机 `docker.sock`；4.0 已在 UI 层修补，要手工改 `config.v2.json`；且 Watchtower 重建的容器会脱离爱快编排层，后台状态会乱。**不推荐** |
| 提权 root 后用 docker CLI / compose | 非官方支持，固件升级可能失效，改错容易把路由搞挂。**不推荐** |
| 3.7 及更早固件的 API 路线 | 用 `capture-ikuai-api.js` 抓一次包，照着 `API_REFERENCE.md` 的格式手工套模板 |

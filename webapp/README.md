# idocker · webapp 部署细节

主文档在仓库根 [README.md](../README.md)：功能、快速开始、配置表、安全、升级/回滚、
API、排错、开发都在那里，本文件只留 webapp 目录特有的部署细节，避免两处重复维护。

## 本目录有什么

```
webapp/
├── Dockerfile          基础镜像走 ARG BASE_IMAGE；零 pip 安装；非 root appuser
├── docker-compose.yml  本地构建部署模板（.env 注入配置，命名卷 ikuai-updater-data）
├── .env.example        配置模板：cp .env.example .env 后改
├── screenshots/        实机截图（根 README 引用）
└── app/                应用本体，镜像里 COPY 到 /app
```

两种部署形态二选一：

- **拉 GHCR 镜像**（推荐）：根 README「快速开始」的 compose，`image` 固定版本号 tag，
  数据用宿主机绝对路径 bind mount。
- **本地构建**：本目录 `docker-compose.yml` + `.env`，`docker compose up -d --build`。
  注意它用命名卷 `ikuai-updater-data`（卷名刻意不改，改名等于换空卷丢数据）；
  从命名卷形态切到 bind mount 形态时，先把卷里数据拷出来再切换。

## 本地构建注意

- 构建唯一需要联网的是基础镜像。拉不到 docker.io 时在 `.env` 里把 `BASE_IMAGE`
  换成加速源前缀，如 `docker.1ms.run/library/python:3.13-alpine`（飞牛默认源
  `docker.fnnas.com` 曾返回 401 且不回退官方源）。第三方镜像站内容未经官方校验，
  有投毒风险，只在官方源确实拉不到时临时用，构建后建议核对 digest。
- 基础镜像不钉 digest 是刻意取舍：上游月度安全更新会让钉死的 digest 让 CI 变脆、
  且错过补丁；靠 CI 冒烟 + 固定本项目版本 tag 控制风险。想钉可写
  `python:3.13-alpine@sha256:<digest>`。
- compose 模板带容器加固（`read_only` + tmpfs `/tmp`、`cap_drop: ALL`、
  `no-new-privileges`、512m/1.0 限额）：app 只写 `/data` 与 `/tmp`，
  healthcheck 只发 HTTP 不写文件。
- `AUTH_PASS` / `IKUAI_PASS` 在模板里是必填（无默认值），没在 `.env` 设置时
  compose 直接报错，不会用公开占位符起服务。`.env` 含明文密码，权限收 600、不入库。

## 数据目录

`/data` 文件清单与备份口径见根 README「仓库结构」。数据文件写入为 0600 + fsync；
损坏时先隔离为 `.corrupt-<时间戳>` 再回退默认，不静默覆盖原文件。

# Web 应用快速上线测试平台（EASY LAN DEPLOY）

一个面向团队内部、用于快速上线和测试 **AI 生成 Web 应用 / 小工具** 的轻量部署平台。

不需要懂命令行：在首页领取令牌，把提示词发给豆包等 AI Agent，AI 会自动读取部署说明、打包项目、完成部署，并把访问地址告诉你。适合把各种小工具、演示页面、内部表单、轻量 CRUD 应用快速放到局域网里使用。

- 首页：`http://<服务器>:8787/`（systemd 部署示例中为 80 端口）
- 管理后台：`/admin`
- AI 部署说明：`/skill.md`
- 一个用户名 = 一个项目 = 一个令牌 + 一个独立目录/端口/数据目录

## 界面预览

### 首页与两步流程

![首页](docs/screenshots/home.png)

### 领取令牌后：提示词自动生成

![领取令牌后的提示词](docs/screenshots/token-ready.png)

### 管理后台

![管理后台](docs/screenshots/admin.png)

### 移动端

<img src="docs/screenshots/home-mobile.png" width="320" alt="移动端首页">

> 截图来自本地演示实例，账号、令牌、端口均为演示数据，演示实例在截图后已销毁。

## 核心能力

- **两步完成部署**：首页完成「领令牌 → 复制提示词发给 AI Agent」，无需登录服务器、无需敲命令。
- **对 AI 友好**：提供 `/skill.md`、`/AGENTS.md`、`/llms.txt` 机器可读说明；AI 通过 `/api/me` 校验令牌后即可上传项目。
- **支持三类项目**
  - 静态站点：`http://服务器/<username>/`
  - Python 后端：自动创建 venv、安装依赖、分配端口
  - Node.js 后端：自动安装 npm 依赖、分配端口
- **数据持久化**：每个用户有独立的 `DATA_DIR`，适合直接用 SQLite；重新部署不会清空数据。
- **失败回滚**：新版本启动失败时保留上一次成功部署的版本，并返回日志尾部方便排查。
- **崩溃自动拉起**：运行期间应用进程意外退出后自动重启（默认最多连续 5 次，2s 起指数退避）；达到上限标记为启动失败，可在后台手动重启或重新部署。
- **国内依赖镜像**：Python 默认走清华 PyPI 源、Node 默认走 npmmirror；可通过环境变量切换为官方源或内网镜像。
- **更宽松的构建限制**：默认单次上传 256 MB、解压 1 GB、20000 个文件、依赖安装/构建 900 秒、启动检查 60 秒。
- **管理后台**：自动通过 / 人工审核、批量创建用户、重置令牌、查看日志、重启应用、删除用户。
- **开箱即看**：内置瑞士风格首页、Noto Sans SC / Inter / IBM Plex Mono 本地字体，不依赖外网字体 CDN。

## 工作流程

1. 用户在首页输入「用户名或项目名」，领取部署令牌（自动模式即时发放，人工模式等待管理员审核）。
2. 页面生成一段可直接复制的提示词，其中包含服务地址、用户名和部署令牌。
3. 把提示词发给豆包等 AI Agent；AI 读取 `/skill.md` 后，按约定打包项目并调用 `/api/deploy`。
4. 部署成功后返回访问地址；失败时返回错误和日志，AI 可据此修复后重试。
5. 管理员可在 `/admin` 查看所有用户、应用状态、日志，并进行重启、重置令牌、删除等操作。

## 快速开始（本机）

需要：

- Python 3.10+
- 仅当部署 Node.js 应用时需要 Node.js：建议 20+，Node 22+ 可直接使用内置 `node:sqlite`
- Python 依赖安装优先使用 `uv`（可选），没有 `uv` 时回退到 `pip`
- Node 依赖使用 `npm`

```bash
# 建议在项目目录外的位置准备数据目录，或直接使用默认 ./data
python3 -u server.py
```

启动后控制台会打印：

- 首页：`http://127.0.0.1:8787/`
- AI skill：`http://127.0.0.1:8787/skill.md`
- 管理后台：`http://127.0.0.1:8787/admin`
- 管理员令牌：首次启动自动生成，保存在 `data/admin_token.txt`
- 应用端口范围：默认 `20000-20999`

局域网其他电脑访问时，把 `127.0.0.1` 换成服务器局域网 IP；Windows 防火墙需要放行控制面端口以及应用端口范围。

## 使用说明

### 普通用户

1. 打开首页，在「01 申领部署令牌」输入用户名或项目名（2-32 位小写字母、数字、`-`、`_`，以字母或数字开头）。
2. 点击「申请 Token」。自动审核模式下立即生成提示词；人工审核模式下等待管理员通过。
3. 到「02 复制提示词发给 AI Agent」，复制提示词发给豆包等 AI Agent。
4. AI 会先阅读 `http://<服务器>/skill.md`，然后部署你当前的 Web 项目，最后把访问地址告诉你。

**一个用户名对应一个项目**：如果一个人有多个互不相关的项目，请分别使用不同用户名（如 `alice-a`、`alice-b`），目录、端口、数据和令牌天然隔离。

### 管理员

打开 `/admin`，输入管理员令牌后可以：

- 切换审核模式：`自动通过` / `需要管理员审核`
- 查看和处理待审核申请
- 批量创建用户并生成令牌
- 查看用户状态、访问地址，重启/删除用户、重置令牌
- 查看应用日志

管理员令牌保存在 `data/admin_token.txt`，也可以用环境变量 `LAN_DEPLOY_ADMIN_TOKEN` 指定。请勿把真实令牌提交到 Git。

### 给 AI 的部署约定

用户拿到的提示词示例：

```text
请先阅读 http://服务器:8787/skill.md ，然后使用用户名或项目名 alice 和部署令牌 ld_xxx，把我当前的 Web 项目部署到这台服务器，完成后把访问地址告诉我。
```

AI 读取 `/skill.md` 后应：

1. 调用 `GET /api/me`（`Authorization: Bearer <token>`）校验令牌，获取当前用户状态和已有部署信息。
2. 将项目打包为 zip / tar.gz，或直接提交 HTML 单页 / JSON 文件映射。
3. 调用 `POST /api/deploy` 上传；根据返回结果处理失败信息或重试。
4. 把返回的访问地址告诉用户。

#### 静态站点

压缩包根目录需要有 `index.html`；访问地址带 `/<username>/` 前缀，资源建议使用相对路径（Vite 设置 `base: './'`）。

#### Node.js / Python 后端（可选 SQLite）

在压缩包根目录放 `deploy.json`：

```json
{"runtime": "python", "start": "python app.py"}
```

或：

```json
{"runtime": "node", "start": "npm start", "build": "npm run build"}
```

约定：

- 应用监听 `0.0.0.0` 和 `PORT` 环境变量（端口由平台自动分配，不要硬编码）。
- 持久化数据写入 `DATA_DIR`：Python 用 `os.environ["DATA_DIR"]`，Node 用 `process.env.DATA_DIR`。
- Python 依赖写入 `requirements.txt`；Node 依赖写入 `package.json` 并使用 npm。
- 如果入口在子目录，用 `deploy.json` 的 `dir` 指定工作目录：
  `{"runtime": "python", "dir": "backend", "start": "python app.py"}`
- 不写 `deploy.json` 时自动识别：根目录有 `package.json` → Node；有 `requirements.txt` / `pyproject.toml` / `*.py` → Python；否则按静态站点处理。
- 启动失败会自动回滚到上一次成功部署的版本；可通过 `GET /api/logs` 或后台日志页查看日志。

示例项目见 [`example-apps/`](example-apps/) 和 [`example-site/`](example-site/)。

## 支持的项目类型

适合：

- 纯前端静态页面、演示页、活动页、文档站
- 单进程 Python（Flask / FastAPI 等）或 Node.js（Express / 原生 HTTP 等）小工具
- 使用 SQLite 的轻量 CRUD、表单收集、内部看板、数据小工具
- 由 AI 生成、需要快速给同事试用的内部测试项目

不适合（需要更重的平台或单独虚拟机）：

- 需要高并发、长时间稳定运行的生产业务系统
- 需要 PostgreSQL / MySQL / Redis 等独立数据库服务
- 需要 Docker、定时任务、队列 worker、多服务编排的项目
- 需要强隔离、多租户、资源配额、审计和公网 HTTPS 的场景

## Ubuntu / systemd 部署（局域网推荐）

1. 安装基础依赖（Ubuntu 22.04/24.04/25.04）：

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip nodejs npm sqlite3
# 如项目需要 Node 22+，建议通过 NodeSource 安装官方版本
node -v
```

2. 创建专用系统用户和目录，复制代码与静态资源：

```bash
sudo useradd --system --create-home --home-dir /var/lib/lan-deploy --shell /usr/sbin/nologin landeploy
sudo mkdir -p /opt/lan-deploy /var/lib/lan-deploy/data
sudo cp -r server.py assets README.md /opt/lan-deploy/
sudo chown -R landeploy:landeploy /opt/lan-deploy /var/lib/lan-deploy
```

> `assets/` 目录包含 Logo 和本地字体，必须一并复制，否则首页样式和字体无法正常加载。

3. 首次启动会自动生成管理员令牌。建议直接使用启动后的随机令牌，或手动覆盖为强随机口令：

```bash
sudo -u landeploy sh -c 'umask 077; printf "%s\n" "换成强随机口令" > /var/lib/lan-deploy/data/admin_token.txt'
```

4. 安装并启动 systemd 服务（按需修改 `deploy/lan-deploy.service` 中的路径、内存/CPU 上限）：

```bash
sudo cp deploy/lan-deploy.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lan-deploy
sudo systemctl status lan-deploy
sudo journalctl -u lan-deploy -f
```

仓库中的 unit 默认监听 **80 端口**，并通过 `AmbientCapabilities=CAP_NET_BIND_SERVICE` 允许非 root 的 `landeploy` 用户绑定 80 端口。服务已设置 `KillMode=control-group`，停止时会一并结束用户应用；控制面重启后会尝试重新拉起数据库中记录的运行时应用。

unit 中已写入默认国内镜像环境变量（`LAN_DEPLOY_PYPI_INDEX`、`LAN_DEPLOY_NPM_REGISTRY`）；需要切换官方源或内网镜像时，修改 `/etc/systemd/system/lan-deploy.service` 后执行 `sudo systemctl daemon-reload && sudo systemctl restart lan-deploy`。自动重启默认启用，相关参数见下方环境变量表。

5. 用 ufw / 上级防火墙只允许办公网段访问（把 `192.168.20.0/24` 换成你的网段）：

```bash
sudo ufw allow from 192.168.20.0/24 to any port 22 proto tcp
sudo ufw allow from 192.168.20.0/24 to any port 80 proto tcp
sudo ufw allow from 192.168.20.0/24 to any port 20000:20999 proto tcp
sudo ufw enable
```

建议给服务器固定 IP（DHCP 保留/静态 IP），避免 IP 变化导致已发出的部署地址失效。

6. 应用日志轮转（可选但推荐）：

```bash
sudo cp deploy/logrotate-lan-deploy /etc/logrotate.d/lan-deploy
```

7. 备份 `data/` 目录（`state.db`、`sites/`、`app-data/`、`admin_token.txt`）。SQLite 建议使用 `sqlite3 xxx.db ".backup ..."` 或停服务后归档，避免直接复制正在写入的 WAL 数据库。

8. 服务器需要能访问 PyPI / npm 源（或内网镜像）才能安装 AI 项目依赖；完全离线环境需提前把依赖打进构建产物或配置内网源。

9. 如需 HTTPS，注意运行时应用端口（20000-20999）是直连 HTTP 的。反向代理只保护控制面端口时，不要把 `LAN_DEPLOY_PUBLIC_URL` 设为 `https://`，否则返回的地址会变成 `https://主机:端口` 但应用本身仍是 HTTP。需要全站 HTTPS 时，建议改用「每用户子域名 + 反代」或内网 VPN/隔离 VLAN。

## 数据目录

```text
data/
├─ state.db          # 用户、令牌、审核申请、应用端口/状态
├─ admin_token.txt   # 管理员令牌（首次启动生成）
├─ sites/<user>/     # 当前部署的代码（重新部署会替换）
├─ app-data/<user>/  # 持久化 DATA_DIR（SQLite 放这里，重新部署保留）
├─ venvs/<user>/     # 该用户的 Python 虚拟环境
├─ cache/            # uv / npm 缓存
├─ logs/<user>.log   # 应用日志
└─ tmp/              # 部署暂存目录
```

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `LAN_DEPLOY_HOST` | `0.0.0.0` | 监听地址 |
| `LAN_DEPLOY_PORT` | `8787` | 控制面端口 |
| `LAN_DEPLOY_DATA` | `./data` | 数据目录 |
| `LAN_DEPLOY_PUBLIC_URL` | 空 | 对外基地址（反向代理后使用） |
| `LAN_DEPLOY_ADMIN_TOKEN` | 自动生成 | 覆盖管理员令牌 |
| `LAN_DEPLOY_MAX_UPLOAD_MB` | `256` | 单次上传大小上限（MB） |
| `LAN_DEPLOY_MAX_UNPACKED_MB` | `1024` | 解压后大小上限（MB） |
| `LAN_DEPLOY_MAX_FILES` | `20000` | 单次部署最多文件数 |
| `LAN_DEPLOY_APP_PORT_MIN` / `MAX` | `20000` / `20999` | 后端应用自动分配的端口范围 |
| `LAN_DEPLOY_APP_START_TIMEOUT` | `60` | 应用启动健康检查超时（秒） |
| `LAN_DEPLOY_APP_INSTALL_TIMEOUT` | `900` | 依赖安装/构建超时（秒） |
| `LAN_DEPLOY_AUTO_RESTART` | `1` | 是否启用崩溃自动重启；设为 `0` 关闭 |
| `LAN_DEPLOY_AUTO_RESTART_MAX_ATTEMPTS` | `5` | 连续快速失败时的最大自动重启次数 |
| `LAN_DEPLOY_AUTO_RESTART_STABLE_SECONDS` | `120` | 应用稳定运行多少秒后重置失败计数 |
| `LAN_DEPLOY_AUTO_RESTART_INTERVAL` | `2` | 进程健康检查间隔（秒） |
| `LAN_DEPLOY_PYPI_INDEX` | `https://pypi.tuna.tsinghua.edu.cn/simple` | Python 依赖源（pip / uv）；设为 `https://pypi.org/simple` 可切回官方源 |
| `LAN_DEPLOY_NPM_REGISTRY` | `https://registry.npmmirror.com` | Node 依赖源（npm）；设为 `https://registry.npmjs.org` 可切回官方源 |
| `LAN_DEPLOY_TRUST_PROXY` | 不启用 | 设为 `1` 时信任 `X-Forwarded-Proto` |

## 接口速览

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/` | 无 | 浏览器得到首页 HTML；非浏览器/AI 得到 Markdown skill |
| GET | `/skill.md`、`/AGENTS.md`、`/llms.txt` | 无 | 机器可读部署说明 |
| POST | `/api/request-token` | 无 | `{"username":"alice"}`；自动模式下直接返回 token，人工模式下返回 `pending` + `request_id` |
| GET | `/api/requests/<id>` | 无 | 轮询审核状态；通过后一次性返回 token |
| GET | `/api/me` | Bearer | 返回用户名、runtime、端口、访问地址、状态 |
| GET | `/api/logs?lines=200` | Bearer | 查看应用最近日志 |
| POST | `/api/deploy` | Bearer | 上传 `application/zip`、`application/gzip`（tar.gz）、`application/json`（`{"files":{...}}`）或 `text/html` 单页 |
| GET | `/<username>/` | 无 | 静态站点；若该用户是后端应用则重定向到应用端口 |
| GET | `/admin`、`/admin/logs?username=` | 管理员 Cookie | 管理后台 / 应用日志 |
| POST | `/admin/delete` | 管理员 Cookie | 删除用户及其站点、数据、令牌、虚拟环境和日志 |

## 局限性与容量参考

### 参考配置

本仓库开发/演示使用的虚拟机配置为：

- 4 vCPU
- 8 GB 内存
- 500 GB 磁盘（精简置备）
- 应用端口范围 `20000-20999`

### 大致能放多少个项目

- **端口理论上限**：`20000-20999` 共有 **1000** 个端口，因此理论上最多约 1000 个运行时后端应用（静态站点不占应用端口）。
- **静态小项目**：主要受磁盘和文件数量影响。几百个小型站点通常没问题；500 GB 磁盘不是瓶颈。
- **运行时小项目（Python / Node）**：真正的瓶颈是 **内存和 CPU**，不是端口数。按当前 4C / 8G 估算：
  - 轻量 Flask / FastAPI / Express 应用，单实例常驻约 40-100 MB，加上缓存和系统占用，**同时运行 20-40 个**用于内部测试是相对现实的范围；
  - 如果希望长期稳定运行，建议控制在 **20 个以内**，并观察内存和 CPU 使用情况；
  - 应用依赖复杂、Node 依赖多、并发请求多时，单应用内存可能到 200 MB 以上，能放的数量会明显下降；
  - 磁盘方面，一个简单 Python 项目（venv + 代码）约几十 MB，Node 项目含 `node_modules` 常见 100-300 MB；50 个项目通常也只占十几到几十 GB。
- **能放多少和项目复杂度高度相关**。没有资源配额时，一个失控应用（死循环、内存泄漏、大量临时文件）就可能拖慢整台服务器；因此上述数字是经验估算，不是硬保证。

### 适合的项目规模

比较适合：

- 个人或小团队的演示页、表单、看板、内部小工具
- 单进程 Python / Node 后端 + SQLite
- 日活几十到几百、并发不高的内部应用
- 需要快速试用、随时重部署的 AI 生成项目

不太适合：

- 高并发或对延迟敏感的生产服务
- 需要 PostgreSQL/MySQL/Redis、消息队列、后台 worker 的服务
- 需要同时启动多个服务的项目（例如前端 + 独立后端 API + 定时任务）
- 需要强隔离、多租户、资源配额、审计、公网 HTTPS 的正式业务
- 需要上传超大文件或极长时间构建的项目（默认单次上传 256 MB、解压 1 GB、最多 20000 个文件、安装/构建超时 900 秒）

### 其他局限

- **仅适合可信内部环境**：后端应用以同一个系统用户（如 `landeploy`）执行，**不是容器级强隔离**；能读取同机文件和其他用户目录，不适合运行不受信任的代码。
- **没有资源配额**：未限制每个应用的内存、CPU、磁盘和进程数；一个坏应用可能影响所有用户。可按需在 systemd 层设置 `MemoryMax` / `CPUQuota`，或后续改成容器方案。
- **单机、无高可用**：单台服务器、单进程控制面；没有多副本、负载均衡和自动故障转移。重新部署/重启应用时会有短暂中断。
- **自动重启有边界**：只对运行期间进程意外退出的应用生效，默认最多连续自动重启 5 次（2s、4s、8s、16s 退避；120 秒内快速反复退出会累计失败次数）；达到上限后标记为启动失败，需要管理员在后台手动重启或修复后重新部署。部署阶段或初始启动失败不会自动恢复；控制面重启后会尝试重新拉起数据库里记录的运行时应用。
- **访问方式简单**：应用通过端口直连 HTTP，没有自定义域名、HTTPS、统一登录、细粒度访问控制或应用级鉴权；局域网内知道地址的人一般都能访问。
- **数据库建议 SQLite**：没有内置 PostgreSQL/MySQL/Redis 等数据库服务；SQLite 适合低并发写入，不适合高并发写或大数据量。
- **Python/Node 运行时限制**：Python 项目使用每用户 venv，Node 项目每次重新安装 `node_modules`；依赖冲突由各用户独立环境承担，大型依赖安装可能较慢或超时。
- **没有内置备份/监控/审计**：`data/` 需要自行备份；日志轮转、监控告警、访问审计需要额外配置。
- **管理员单一口令**：后台没有多管理员、角色权限或 SSO；请使用强随机口令并限制后台访问来源。
- **单用户单项目**：一个用户名只能部署一个项目；多个项目请使用多个用户名。静态站点必须适配 `/<username>/` 前缀。
- **依赖源仍需要可达**：默认已切到清华 PyPI 和 npmmirror 国内镜像，但服务器仍需能访问这些镜像（或自行配置内网镜像）；完全离线环境需提前打包依赖或搭建内网源。
- **网络配置要求**：防火墙需放行控制面端口和整个应用端口范围；服务器 IP 变化会导致之前发出的访问地址失效。

### 扩容建议

如果要将容量从「小团队测试」提升到更稳定的内部服务，可以按优先级考虑：

1. 增加内存/CPU，并在 systemd 层设置 `MemoryMax` / `CPUQuota` 或限制应用数量；
2. 为应用加统一反向代理、HTTPS、访问控制和监控；
3. 把运行时层替换为 Docker / Coolify / Dokploy 等带资源隔离的平台，本项目的令牌、审核、AI skill 入口可以继续沿用；
4. 数据重要时增加定时备份与恢复演练。

## 安全建议

- 仅在可信局域网使用；不要直接暴露到公网。
- 使用强管理员口令，开启人工审核；不要使用示例或默认口令。
- 管理员令牌、用户令牌和 SQLite 数据都在 `data/`，按敏感数据管理，不要提交到 Git。
- 公共演示/截图请使用演示数据；真实令牌泄露后立即在后台重置或删除用户。
- 定期备份 `data/`，并在变更前先验证恢复流程。

## 测试

服务启动后运行：

```bash
python smoke_test.py     # 静态站点、令牌/审核/后台、删除用户等检查
python runtime_test.py   # Python/Node + SQLite、子目录、依赖安装、回滚、重启、删除等检查
```

`runtime_test.py` 会创建测试用户和应用进程（占用应用端口），跑完后可在后台或重启清空测试数据来清理。测试默认连接 `http://127.0.0.1:8787`，管理员令牌从 `data/admin_token.txt` 或环境变量读取。

## Docker

`Dockerfile` 基于 Node 22 + Python 3，自带 npm 和 python3/venv/pip。运行时应用会直接监听自动分配的端口，因此推荐 Linux 下使用 host 网络：

```bash
docker compose up -d --build
```

`docker-compose.yml` 默认使用 `network_mode: host`（Linux）。Docker Desktop（Windows/macOS）请改写为端口映射，并同时映射控制面端口和 `20000-20999` 端口段，或直接在本机运行 `python server.py`。

## 目录结构

```text
.
├─ server.py                 # 主服务（控制面 + 静态站点 + 运行时应用管理）
├─ assets/                   # Logo、本地字体（Inter / Noto Sans SC / IBM Plex Mono）
├─ deploy/                   # systemd unit、logrotate 配置
├─ example-apps/             # Python / Node + SQLite 示例项目
├─ example-site/             # 静态站点示例
├─ docs/screenshots/         # README 截图
├─ smoke_test.py             # 冒烟测试
├─ runtime_test.py           # 运行时测试
├─ Dockerfile
├─ docker-compose.yml
├─ LICENSE
└─ THIRD_PARTY_NOTICES.md
```

## License

代码以 [MIT License](LICENSE) 开源。

`assets/` 中内置的字体分别属于 Inter、Noto Sans SC、IBM Plex Mono，均以 SIL Open Font License 1.1 授权，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。`assets/logo.png` 为项目品牌素材；如 fork 后用于其他品牌，请替换为自己的 Logo。

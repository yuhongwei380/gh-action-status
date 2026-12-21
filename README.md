# Runner Beacon

一个轻量的 GitHub Actions 和 Gitea Actions 自托管 Runner 监控台。它可以同时通过两个平台的 API 展示 Runner 的在线、空闲、执行中和离线状态，并按 Label 聚合可用容量。

## 功能

- GitHub 支持组织、仓库和企业，Gitea 支持组织、仓库、实例和当前用户
- Runner 状态、操作系统、忙闲状态和全部 Labels
- 公开只读页面无需登录即可查看 Runner、Labels 和状态
- 支持单选或多选 Labels 筛选，多选时匹配包含全部所选 Labels 的 Runner
- 支持可持久化的 Dark/Light 主题和统一的自定义下拉控件
- Token 在网页中配置，只提交到后端；使用 `APP_SECRET` 加密后保存
- Runner 持续离线时通过钉钉自定义机器人告警，恢复在线可选通知
- 在管理页面按 Runner 名称或 Label 配置 @ 人员，无需修改仓库配置
- 在“忽略告警”下拉框中多选 Runner，停用指定机器的离线告警和恢复通知
- 连接设置受管理密码保护，支持自动刷新和 GitHub API 配额显示
- 支持 GitHub.com 和 GitHub Enterprise Server
- 响应式深色运维控制台、Docker Compose 一键部署

界面固定使用 [阿里巴巴普惠体 3.0](https://www.alibabafonts.com/#/font)。Docker 构建时会从阿里巴巴官方字体域下载并校验四个 WOFF2 字重；源码方式运行时，浏览器首次请求字体会触发服务端下载到 `DATA_DIR/fonts`，之后从本地缓存提供。字体二进制不提交到 Git，来源、用途及分发须遵守官方[法律声明](https://www.yuque.com/yiguang-wkqc2/hgpff0/nus9wiinq4aeiegy)。

## Docker Compose 部署

1. 复制环境变量示例并修改密钥：

   ```bash
   cp .env.example .env
   ```

2. 启动服务：

   ```bash
   docker compose up -d --build
   ```

3. 打开 `http://localhost:8000` 即可查看公开状态页。点击右上角设置按钮，使用 `.env` 中的 `ADMIN_PASSWORD` 登录后选择平台并填写 API 地址、访问令牌和作用域。

配置存储在 Docker 命名卷 `runner-beacon-data` 中。修改 `APP_SECRET` 后，已经保存的 Token 将无法解密，需要在网页中重新填写。

### 使用离线镜像升级并保留数据

在原部署目录中操作，沿用原来的 Compose 项目名、`.env` 和 `runner-beacon-data:/data` 挂载。若首次部署时用 `-p` 指定了项目名，以下 Compose 命令也要加上相同的 `-p 项目名`。目录中同时存在 `compose.yaml` 和 `docker-compose.yml` 时，以下命令明确使用 `compose.yaml`。

**升级时不要覆盖 `.env`、更换 `APP_SECRET` 或执行 `docker compose down -v`。** 更换密钥会导致已保存的凭据无法解密，`down -v` 会删除项目数据卷。

将镜像 tar 包放入原部署目录，按实际文件名执行以下命令。确认导入结果包含 `runner-beacon:local` 后再重建容器。

```bash
docker load -i runner-beacon-platform-tabs.tar
docker compose -f compose.yaml up -d --force-recreate --no-build --pull never
```

仅重启旧容器不会切换到新镜像。上述命令使用本地镜像重建容器并在后台启动，不重新构建或拉取镜像。服务会短暂中断。重新挂载原数据卷后，GitHub 和 Gitea 的连接配置、Token、钉钉凭据、人员映射、忽略列表及 SQLite 告警状态都会保留。仅写在容器可写层中的文件会随旧容器一起删除。

升级后检查运行中的容器是否使用新镜像。前两条命令输出的镜像 ID 应一致，服务启动后最后一条命令应显示 `healthy`。

```bash
docker image inspect runner-beacon:local --format '{{.Id}}'
docker inspect runner-beacon --format '{{.Image}}'
docker compose -f compose.yaml ps
```

## 钉钉离线告警

管理弹窗分为“连接设置”“告警配置”“忽略告警”三个页签。在钉钉群中添加“自定义机器人”，建议启用“加签”，然后在“告警配置”中填写 Webhook 和 Secret。配置保存在本服务的数据卷中，Webhook、Secret、手机号与访问令牌一样使用 `APP_SECRET` 加密。管理员重新打开设置时会完整回显 Webhook，Secret 仍保持隐藏。

在「告警配置 → 通知平台」中勾选 GitHub 和 Gitea，即可让两个平台复用当前渠道的 Webhook 和加签密钥。只需在配置机器人的一侧启用渠道，另一侧无需重复填写。可单独勾选一个平台，也可以分别配置机器人。每个平台同时使用一个渠道，如需改用其他渠道，请先在原渠道取消勾选或停用。旧版渠道默认只通知原平台。

通知标题标注 Runner 所属平台。离线确认时间、恢复通知、人员映射和忽略列表由 Runner 所属平台决定。暂停平台监控不会停用其他平台复用的机器人。

在“忽略告警”页签的下拉框中可搜索并多选 Runner，保存后这些机器不会发送离线告警或恢复通知，仍会正常显示在状态页和容量统计中。忽略列表按 Runner ID 保存，机器改名后仍然有效；取消选择并保存即可恢复监控。已选但不在当前机器列表中的 Runner 会保留在选择中，可手动移除。

人员映射直接在网页管理页面配置：

- `Runner 名称`：与平台返回的 Runner 机器名精确匹配
- `Label`：与 Runner 的任一 Label 精确匹配
- `@ 手机号`：填写人员钉钉账号绑定的手机号，多个号码用逗号分隔
- 匹配顺序：Runner 名称规则优先，其次合并所有命中的 Label 规则，均未命中时使用默认人员

服务启动或告警配置变更时，当前 Runner 状态会作为新的基线，不会对已经离线的所有机器集中补发告警。之后检测到 `在线 → 离线`，并持续超过设置的时间，才发送一次离线通知；恢复在线时可发送恢复通知。告警状态保存在数据卷中的 SQLite 数据库，因此重启容器不会重复告警。

“发送测试通知”使用已经保存的配置；新填写或修改 Webhook 后，请先保存再测试。本服务只调用所选平台的 Runner 状态读取接口，不会触发 Actions，也不会向 Runner 下发任务。

> 公开接口会展示 Runner 机器名和 Labels。请仅部署到允许查看这些信息的网络。Compose 提供的默认密码仅用于首次本地体验；对外部署前务必设置随机的 `ADMIN_PASSWORD` 和 `APP_SECRET`，经 HTTPS 反向代理访问时同时设置 `COOKIE_SECURE=true`。

## 同时监控 GitHub 和 Gitea

1. 在「连接设置」的「编辑平台」中选择 GitHub，填写作用域和 Token，勾选「启用此平台的监控和告警检查」，点击「保存当前平台」。
2. 再打开设置，选择 Gitea，按下文填写并保存。已有连接可直接保留，只需配置另一个平台。一次保存一个平台，切换前请先保存修改。
3. 两个平台都启用后，状态页显示 GitHub 和 Gitea 两个标签页。标签上显示各自的在线数和总数，点击即可查看对应平台的 Runner、容量和 Labels。切换时各自保留搜索和筛选条件。同步失败的平台会标记异常，点击可查看原因。仅启用一个平台时直接展示该平台。

每个平台可配置一个作用域。两个平台分别保存访问令牌、刷新间隔、钉钉设置、人员映射和忽略列表。要暂停某个平台，取消勾选并保存即可。暂停期间保留配置，停止该平台的状态查询和告警检查。

## 接入 Gitea

### 第一步：确认 Runner 注册在全局还是组织下

> [!IMPORTANT]
> **在 Gitea 全局配置中注册的 Runner 选「实例」，在某个组织的设置中注册的 Runner 选「组织」。**
> 判断时看当初从哪里获取了 Runner 注册令牌。即使某个组织的工作流能使用全局共享 Runner，该组织的 Runner 接口也不会列出这些共享机器。

| Runner 注册令牌的获取位置 | Runner Beacon 作用域类型 | 监控范围 |
| --- | --- | --- |
| 站点管理 → Actions → Runners（全局配置） | **实例**，无需填写组织名 | 全站已启用的 Runner，包括全局共享机器和各组织、仓库的机器 |
| 目标组织 → 设置 → Actions → Runners | **组织**，填写组织 URL 中的名称，如 `acme` | 仅直接注册在该组织下的 Runner |

**已连接却显示 `0/0`？** 如果实例接口返回 11 台，组织接口返回 0 台，且两者都是 HTTP 200，说明查询成功，但该组织没有直接注册的 Runner。要查看这 11 台机器，请在「连接设置 → Gitea」中将「作用域类型」改为「实例」，使用具有 `read:admin` 权限的站点管理员令牌，点击「保存当前平台」。切换前请确认允许在公开状态页展示全站机器名称和 Labels。

### 生成个人访问令牌（Personal access token）

监控全站 Runner 时，用 **Gitea 站点管理员**账号打开「个人设置 → 应用 → 管理访问令牌 → 生成新的令牌」。

1. 在「令牌名称」中填写 `runner-beacon`。
2. 在「仓库和组织访问权限」中选择「全部（公开、私有和受限）」。
3. 在权限表中，**只将 `admin` 一行设为「可读」**（`read:admin`）。其余各项保持「无访问权限」，无需选择「读写」。
4. 生成并复制令牌，稍后填入 Runner Beacon。请勿使用 Runner 注册令牌。

如果只监控特定组织、仓库或当前用户，按下表选择对应的一行即可，无需额外授予 `admin` 权限。涉及私有或受限资源时，不要选择「仅公开」。

| Runner Beacon 作用域 | 设为「可读」的权限项 | 令牌所属账号要求 | 作用域填写示例 |
| --- | --- | --- | --- |
| 实例 | `admin`（`read:admin`） | 站点管理员 | 无需填写 |
| 组织 | `organization`（`read:organization`） | 组织所有者或站点管理员 | `acme` |
| 仓库 | `repository`（`read:repository`） | 仓库所有者或站点管理员 | `acme/api` |
| 当前用户 | `user`（`read:user`） | 要监控的用户本人 | 无需填写 |

Gitea 会同时检查[令牌权限](https://docs.gitea.com/development/api-usage/)和[账号角色](https://github.com/go-gitea/gitea/blob/release/v1.26/routers/api/v1/api.go)。遇到 `403` 时，请核对这两项。

例如，`required=[read:organization], token scope=read:admin` 表示当前选择了「组织」，但令牌只有实例管理接口的读取权限。`read:admin` 不包含 `read:organization`。监控单个组织时，请使用具有 `organization` 可读权限的令牌。只有需要监控全站且账号为站点管理员时，才选择「实例」并使用 `read:admin`。

### 在 Runner Beacon 中添加 Gitea

1. 点击右上角设置，登录后在「连接设置 → 编辑平台」中选择 Gitea，勾选「启用此平台的监控和告警检查」。
2. 按 Runner 注册位置选择「作用域类型」。**全局注册选「实例」，组织内注册选「组织」**。仓库和当前用户的填写方式见上表。
3. 在「API 地址」中填写 `https://git.example.com/api/v1`，将域名替换为实际域名。部署在子路径时保留路径，例如 `https://example.com/git/api/v1`。
4. 在「Personal access token」中粘贴刚生成的令牌，点击「保存当前平台」。状态页会自动刷新，已有 GitHub 连接会保留。

接口按 [Gitea 1.26 API](https://docs.gitea.com/api/1.26/) 适配。请确认实例提供对应的 `GET .../actions/runners` 接口。已禁用的 Runner 不参与统计和告警。接口缺少操作系统时显示 `unknown`。

旧版单平台配置及告警历史会自动沿用。更换同一平台的 API 地址时需重新输入令牌，保存后清空该平台按 Runner ID 保存的忽略列表。

## GitHub Token 权限

根据 [GitHub 官方 API 文档](https://docs.github.com/en/rest/actions/self-hosted-runners)，不同作用域需要以下只读权限：

- 组织：fine-grained token 需要组织的 **Self-hosted runners: Read**；classic token 需要 `admin:org`（涉及私有仓库时还需要 `repo`）
- 仓库：fine-grained token 需要仓库的 **Administration: Read**；classic token 需要 `repo`，且账号需有仓库管理权限
- 企业：需要 classic token 的 `manage_runners:enterprise`；该接口目前不支持 fine-grained token

作用域填写方式：

- 组织：填写组织名，例如 `acme`
- 仓库：填写 `owner/repository`，例如 `acme/api`
- 企业：填写 enterprise slug，例如 `acme-enterprise`

GHES 的 API 地址通常是 `https://github.example.com/api/v3`。

## 本地开发

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
set ADMIN_PASSWORD=admin
set APP_SECRET=development-secret
set DATA_DIR=./data
uvicorn app.main:app --reload
```

运行测试：

```bash
pytest -q
```

## API

- `GET /healthz`：容器健康检查（无需登录）
- `GET /api/session`：当前登录状态
- `GET/PUT /api/settings`：GET 返回两个平台的脱敏配置（`connections`），PUT 仅更新请求体中 `provider` 指定的平台（默认 `github`），`enabled` 控制是否启用监控
- `POST /api/alerts/test`：通过 `?provider=github` 或 `?provider=gitea` 指定钉钉测试通知的平台（需管理员登录）
- `GET /api/runners`：公开的 Runner、Label 与状态快照。双平台启用时，`sources` 包含各平台的作用域和统计，`errors` 包含同步失败的平台。使用 `(provider, id)` 区分 Runner
- `GET /api/runners?force=true`：管理员登录时绕过短期缓存立即刷新；匿名访问仍使用缓存

## 许可证

Runner Beacon 的原创代码和文档采用 [MIT + NO CLAUDE License（MITNC-1.0）](LICENSE)，SPDX 标识为 `LicenseRef-MITNC-1.0`。使用和分发时请遵守许可原文中的排除条款及通知保留要求。第三方依赖和字体沿用各自的许可条款。

# Star Dream Archive 架构

Star Dream Archive 是基于 [Browsertrix](https://github.com/webrecorder/browsertrix) 的增强版互联网归档平台。本文分两部分：

- **第一部分**：Browsertrix v1.27.3（提交 `ef2a39ef`）的现状分析，包括源码、API、MongoDB 数据模型、Kubernetes Operator、爬虫调度和存储机制。
- **第二部分**：Star Dream Archive 的目标架构总览。

每个子系统的详细设计见 [docs/superpowers/specs/2026-12-17-star-dream-archive-design.md](docs/superpowers/specs/2026-12-17-star-dream-archive-design.md)，分期见 [ROADMAP.md](ROADMAP.md)。

本项目沿用 Browsertrix 的 AGPL-3.0 许可证，原有版权声明（LICENSE、NOTICE）保持不变。

---

## 第一部分：Browsertrix v1.27.3 现状

### 1. 组件

| 组件 | 实现 | 说明 |
|---|---|---|
| 前端 | Lit 3 + Shoelace + Tailwind，nginx 托管 | 管理界面、公开 Collection 页面、ReplayWeb.page 回放（`/replay/`） |
| 后端 API | Python FastAPI（`backend/btrixcloud/main.py`） | 所有 `/api/*` 接口 |
| Operator | 同一个后端镜像，入口 `main_op.py` | 作为 metacontroller 的 webhook，驱动抓取、浏览器配置文件、后台任务、去重索引 |
| 后台任务 | 同一个后端镜像，入口 `main_bg.py` | 以 k8s Job 运行，一次执行一个任务 |
| 数据库迁移 | 同一个后端镜像，入口 `main_migrations.py` | 在 init container 里跑 |
| MongoDB | 单实例 | 全部业务数据 |
| 每个抓取的 Redis | Operator 为每个抓取单独创建 | 爬虫状态、页面队列、错误日志 |
| 爬虫 | `webrecorder/browsertrix-crawler` 镜像 | 每个抓取 1 到多个 Pod |
| metacontroller | Helm 子 chart | 调用 Operator 的 sync/finalize 钩子 |
| 对象存储 | 任意 S3 兼容存储，可选内置 MinIO | WACZ、浏览器配置文件、上传文件、种子文件 |
| 签名服务（可选） | authsign | 给 WACZ 签名 |

部署方式只有 Kubernetes（Helm chart，位于 `chart/`），官方推荐单机用 k3s 或 MicroK8s。

### 2. 后端代码地图

`backend/btrixcloud/`，约 3.2 万行。

| 模块 | 行数 | 职责 |
|---|---:|---|
| `models.py` | 3745 | 全部 Pydantic 模型、抓取状态常量 |
| `orgs.py` | 2399 | 组织、成员、配额、用量统计、导入导出 |
| `operator/crawls.py` | 2357 | 抓取 Operator：建 Pod、读 Redis、状态机、收尾 |
| `crawlconfigs.py` | 2225 | 工作流（抓取配置）、立即运行、定时、爬虫频道和代理 |
| `crawls.py` | 2021 | 抓取记录、停止/暂停、QA、实时观看 |
| `pages.py` | 1824 | 页面入库、搜索、从 WACZ 重新导入 |
| `colls.py` | 1818 | Collection、公开访问、缩略图、去重索引 |
| `basecrawls.py` | 1605 | 抓取和上传共用的归档项逻辑、文件签名地址、删除 |
| `background_jobs.py` | 1273 | 后台任务的创建、状态、重试 |
| `storages.py` | 1110 | 存储读取、签名 URL、上传下载、流式打包 |
| `uploads.py` | 968 | 上传 WACZ |
| `profiles.py` | 900 | 浏览器配置文件 |
| `crawlmanager.py` + `k8sapi.py` | 857 + 583 | 所有 k8s 对象的创建、修改、删除 |
| `users.py` / `auth.py` / `invites.py` | — | 用户、JWT 登录、邀请 |
| `webhooks.py` / `emailsender.py` / `subs.py` | — | 事件 Webhook、邮件、订阅计费 |
| `operator/*.py` | — | 六个 Operator：Crawl、Profile、BgJob、CronJob、CollIndex、CollIndexImportJob |
| `migrations/` | 61 个文件 | 数据库迁移 0001–0060 |

后端模块之间通过 `*Ops` 类互相引用，在 `main.py` 里按顺序初始化：`init_users_api` → `init_orgs_api` → … → `init_storages_api` → … → `init_crawl_config_api` → `init_collections_api` → `init_base_crawls_api` / `init_crawls_api` / `init_uploads_api` → `init_pages_api`。

### 3. API

- 前缀 `/api`，nginx 把 `/api/` 反向代理到后端 8000 端口。
- 登录：`auth.py` 签发 JWT（`PASSWORD_SECRET` 签名，默认有效 60 分钟）。
- 权限：组织内的角色有 viewer、crawler、owner，另有全站超级管理员 `is_superuser`。依赖注入 `org_viewer_dep`、`org_crawl_dep`、`org_owner_dep` 等。
- 主要接口组：`/api/orgs/{oid}/crawlconfigs`（工作流）、`/crawls`、`/uploads`、`/all-crawls`（归档项）、`/collections`、`/profiles`、`/pages`、`/jobs`（后台任务）、`/storage`；公开接口 `/api/public/orgs/{slug}/collections/...`（公开 Collection、下载、缩略图）和 `/api/orgs/{oid}/collections/{id}/public/replay.json`；超级管理员接口 `/api/orgs`（全部组织）、`/api/orgs/all/jobs`、`/api/orgs/all/all-crawls/...` 等。
- `/api/settings` 返回前端需要的部署设置（是否开放注册、计费、语言等）。
- 自定义组织存储接口（`/customStorage`）写在代码里，但在 `init_storages_api` 中被提前 `return` 跳过，未启用。

### 4. MongoDB 数据模型

| 集合 | 内容 | 与本项目相关的字段 |
|---|---|---|
| `organizations` | 组织 | `storage`（主存储 StorageRef）、`storageReplicas`、`customStorages`（**密钥明文**）、`quotas`、`bytesStored*` |
| `crawls` | 归档项（`type` = `crawl` 或 `upload`），QA 运行嵌在里面 | `files[]`：`CrawlFile{filename, hash(sha256), size, storage: StorageRef}`、`state`、`stats`、`collectionIds` |
| `crawl_configs` / `configs_revs` | 工作流及其修订历史 | `schedule`（cron 表达式）、`browserWindows`、`crawlerChannel`、`proxyId`、`dedupeCollId`、`autoAddCollections` |
| `pages` | 每个被抓取的页面 | `crawl_id`、`url`、`ts`、`title`、`isSeed`；索引 `(crawl_id, url)`、`(crawl_id, isSeed, ts)`、`title` 文本索引 |
| `collections` | Collection | `access`（private / unlisted / public）、`crawlIds` 关联在 `crawls.collectionIds` |
| `profiles` | 浏览器配置文件 | `resource: BaseFile`（同样带 storage） |
| `file_uploads` | 种子文件等用户上传的小文件 | `BaseFile` |
| `presigned_urls` | 签名 URL 缓存，按 `signedAt` TTL 过期 | `_id` = 文件名 |
| `jobs` | 后台任务记录 | `type`（BgJobType）、`success`、`started`、`finished` |
| `users` / `invites` | 用户、邀请 | — |
| `webhooks` / `subscriptions` | 事件 Webhook、计费订阅 | — |
| `crawl_logs` | 抓取错误和行为日志 | — |
| `version` | 数据库版本 | 迁移号 |

文件位置的记法：`StorageRef{name, custom}` 加上 `filename`。`filename` 是相对存储根路径（桶名加可选前缀）的对象键。默认存储的文件带 `<oid>/` 前缀（`StorageRef.get_storage_extra_path`）。要找到一个文件，必须能用 `storage.name` 在存储配置里查到同名存储。

迁移机制：`main_migrations.py` 在启动前按编号依次运行 `migrations/migration_XXXX_*.py` 的 `migrate_up()`，当前版本记在 `version` 集合。0059 号迁移删除了文件上的 `replicas` 字段，改为按组织的副本配置批量复制。

### 5. 爬虫调度和 Kubernetes Operator

**自定义资源**（`chart/btrix-crds/`）：`CrawlJob`、`ProfileJob`、`CollIndex`。

**metacontroller 控制器**（`chart/templates/operators.yaml`）：三个 CompositeController（CrawlJob、ProfileJob、CollIndex），三个 DecoratorController（后台 Job、定时 Job、去重索引导入 Job）。metacontroller 定期（抓取默认 10 秒）调用 Operator 的 `/sync`，Operator 返回"期望的子资源列表"和状态。

**手动抓取流程**

1. `crawlconfigs.run_now_internal`：检查配额 → `crawl_manager.create_crawl_job` 渲染 `chart/app-templates/crawl_job.yaml`，创建 `CrawlJob`（名字形如 `manual-<时间>-<cid前12位>`）→ `add_new_crawl` 在 `crawls` 集合里写抓取记录，状态 `starting`。
2. `CrawlOperator.sync_crawls` 每次同步：
   - 首次运行时检查存储配额和执行时长配额，超限则 `skipped_*`；
   - 检查组织并发上限，满了则 `waiting_org_limit`；
   - 等去重索引就绪（`waiting_dedupe_index`）；
   - 生成 Redis Pod、爬虫 ConfigMap（`crawl-config.json`）、N 个爬虫 Pod（`crawler.yaml`）；
   - 连 Redis 读取：`crawls-done`（上传完成的文件）→ `add_file_to_crawl` 入库并累加组织用量；`<id>:pages` → `page_ops.add_page_to_db`；`<id>:e`、行为日志 → `crawl_logs`；`<id>:status` 和统计 → 状态机；
   - 处理暂停（`pausedAt`）、停止（`stopping`）、超时、大小上限、速率限制、自动扩缩内存。
3. 结束：`mark_finished` → `do_crawl_finished_tasks`（更新工作流和组织统计、执行时长、事件 Webhook、自动加入 Collection、触发副本复制、邮件等）→ 删除 `CrawlJob`。

**爬虫参数**：来自 `configmap.yaml` 的 `CRAWL_ARGS`，包括 `--sizeLimit`、`--timeLimit`（会话上限，到了就中断上传再重启续抓）、`--generateWACZ`、`--writePagesToRedis`、`--logErrorsToRedis`、`--screenshot view,thumbnail`、`--restartsOnError` 等。

**定时抓取**：每个带 `schedule` 的工作流对应一个 k8s CronJob（`crawl_cron_job.yaml`）。CronJob 到点创建 Job，`CronJobOperator` 拦截这个 Job，调用 `add_new_crawl` 并创建 `CrawlJob`。

**后台任务**：`background_jobs.py` 通过 `crawl_manager.run_*_job` 创建 k8s Job（`background_job.yaml`，运行 `main_bg.py`）。任务类型见 `BgJobType`：删除副本、删除组织、重算统计、重新导入页面、优化页面、清理种子文件、更新 Collection 统计、上传后处理、重试卡住的上传、删除组织文件、副本批量复制（`copy-replicas`，用 rclone）。

**实时观看**：nginx 把 `/watch/...` 的 WebSocket 直接代理到爬虫 Pod 的 9037 截屏端口。

**浏览器配置文件**：`ProfileJob` 起一个带 VNC 的浏览器 Pod，nginx 把 `/browser/<id>/` 代理到它。

**抓取状态**（`models.py`）：运行中（running、pending-wait、generate-wacz、uploading-wacz、rate-limited）、等待（starting、waiting_capacity、waiting_org_limit、waiting_dedupe_index）、暂停（paused 及四种自动暂停）、成功（complete、stopped_*）、失败（canceled、failed、failed_not_logged_in、skipped_*）。

### 6. 存储机制

- **配置来源**：Helm `values.yaml` 的 `storages` 列表 → 渲染成 `STORAGES_JSON` 文件 → 后端启动时读进内存 `StorageOps.default_storages`。必须有且只有一个 `is_default_primary`，副本用 `is_default_replica` 标记。
- **爬虫拿密钥**：每个存储在 crawlers 命名空间有一个 Secret（`storage-<name>`），里面是 `STORE_ENDPOINT_URL`、`STORE_ACCESS_KEY`、`STORE_SECRET_KEY`。爬虫 Pod 通过 `envFrom` 拿到完整密钥，自己流式上传 WACZ，传完向 `WEBHOOK_URL`（Redis 列表 `crawls-done`）报告文件名、大小、哈希。
- **读取**：`get_presigned_url` 按文件的 `storage` 找到存储，生成签名 GET 地址（缓存在 `presigned_urls`）。可配 `access_endpoint_url` 把内部地址换成外部访问地址。
- **副本**：组织的 `storageReplicas`（默认取 `is_default_replica` 的存储）。0059 号迁移之后不再逐文件记录副本，由 `replicate-files-cron` 定时用 rclone 批量复制。删除时可延迟删除副本（`replica_deletion_delay_days`）。
- **用量**：组织级的 `bytesStored`、`bytesStoredCrawls` 等，在文件入库和删除时增减。没有按存储桶统计的用量。

### 7. 前端

- `frontend/src`：`pages/`（页面）、`features/`（功能组件）、`components/`（通用组件）、`routes.ts`（路由）。
- 超级管理员页面在 `/admin`：组织列表（`pages/admin/admin.ts`）、用户邀请、全站正在运行的抓取。
- 公开页面：`/explore/<组织>`（组织公开主页）、`/explore/<组织>/collections/<collection>`（公开 Collection 和回放）。没有跨组织的总目录，也不能按网址查快照。
- 国际化：lit-localize，`frontend/xliff/` 已有 de、es、fr、pt、sv、zh-Hans。
- 测试：web-test-runner 组件测试，Playwright。

### 8. 资源默认值（`chart/values.yaml`）

后端 100m CPU / 350Mi，前端 64Mi，Mongo 512Mi，每个抓取的 Redis 200Mi，爬虫 Pod 900m CPU / 1Gi 起（2 个浏览器）。另外还有 k3s 本身和 metacontroller 的开销。

### 9. 测试

- `backend/test/`：大部分是集成测试，连 `http://127.0.0.1:30870/api`，需要跑着的集群（CI 用 k3d）；`test_unit_*.py` 是单元测试。
- `backend/test_nightly/`：长时间测试。
- `chart/test/`：Helm 测试配置。

### 10. 对本项目重要的现状限制

1. 存储配置只在 Helm 里。改名或删掉一个存储，所有记着这个名字的文件都打不开；加存储必须改 values 并重启。
2. 爬虫持有完整的 S3 密钥，不适合放到不受控的外部机器上。
3. 抓取、定时、后台任务、配置文件浏览器、去重索引全部是 k8s 对象，后端约 45 处调用 `crawl_manager` / `k8s`，主控离不开 Kubernetes。
4. 没有全局任务队列：并发只按组织限制，排队由 Operator 的 `waiting_*` 状态表达，没有优先级。
5. 按组织自定义存储未完成，且密钥明文存在 Mongo。
6. 没有按存储桶的用量和配额，也没有存储迁移和完整性校验工具。
7. 品牌（名称、Logo、标题）写死在前端构建产物里，改了要重新构建。

---

## 第二部分：Star Dream Archive 目标架构

### 1. 两种部署模式

```
                          ┌──────────────── 主控（k8s 模式或 Docker 模式）────────────────┐
  访客 / 管理员 ──HTTPS──▶ │ 前端 nginx ──/api──▶ 后端 API（无状态）                         │
                          │                        │                                       │
                          │                     MongoDB ◀── worker：调度器、存储任务、门户索引、│
                          │                                 Telegram；Docker 模式下还跑原版  │
                          │                                 后台任务和定时抓取               │
                          │                                   │                            │
                          │                                 执行器 ─┬─ k8s 执行器（仅 k8s 模式）│
                          │                                        │   → CrawlJob + Operator │
                          │                                        └─ 节点执行器             │
                          └───────────────────────────────────────────────▲──────────────────┘
                                                                          │ HTTPS（节点主动连）
                     ┌──────────── 外部爬虫节点（Docker Compose）─────────┴───────┐
                     │ Agent ── 上传网关 ── docker-socket-proxy ── 爬虫容器 ── Redis │
                     └───────────────────────┬────────────────────────────────────┘
                                             │ 签名地址直传
                                  S3 兼容存储（R2 / S3 / B2 / MinIO，多个桶）
```

| | k8s 模式 | Docker 模式 |
|---|---|---|
| 部署 | Helm（原 chart 扩展） | `docker compose up` |
| 抓取执行 | k8s 执行器和节点执行器都可用 | 只有节点执行器（可在同机放一个本地节点） |
| 调度器、存储任务、门户索引、Telegram | worker（Helm 里新增的 Deployment） | worker 容器 |
| 定时抓取 | 原版 k8s CronJob | worker 内置定时器 |
| 后台任务 | 原版 k8s Job | worker 容器 |
| 网页去重 | 原版索引服务（仅 k8s 执行器的抓取） | 索引存在 MongoDB，节点经主控只读查询 |
| 浏览器配置文件交互创建、QA、爬虫代理、实时观看 | 支持（仅 k8s 执行器的抓取） | 暂不支持，界面上明确说明 |
| 目标资源 | 与原版相同 | 主控 1–2 vCPU、4GB |

### 2. 新增后端模块

新代码尽量放在新模块里，对上游文件只做必要的接入改动，便于以后合并上游更新。

| 模块 | 职责 |
|---|---|
| `sd/secrets.py` | AES-256-GCM 加解密，主密钥 `SD_SECRETS_KEY`；密钥打码 |
| `sd/storage_registry.py` | 存储桶注册表：增删改、锁定规则、健康检测、用量统计、选桶算法；替换 `StorageOps` 读 `STORAGES_JSON` 的部分 |
| `sd/storage_jobs.py` | 存储迁移、完整性校验、副本复制（多副本桶） |
| `sd/task_queue.py` | 全局任务队列 `crawl_tasks`：入队、优先级、租约、幂等、重试、超时 |
| `sd/scheduler.py` | 调度循环（Mongo 锁选主）：并发上限、选执行器、选节点 |
| `sd/executors/` | 执行器接口；`k8s.py` 包装原 `crawl_manager`；`agent.py` 走任务队列 |
| `sd/crawl_lifecycle.py` | 从 `operator/crawls.py` 抽出的收尾逻辑，两种执行器共用 |
| `sd/nodes.py` | 节点注册码、令牌（只存哈希）、心跳、在线状态 |
| `sd/agent_api.py` | `/api/agent/*`：领任务、心跳、进度、页面、日志、上传会话、完成 |
| `sd/upload_sessions.py` | 上传会话：决定桶和对象键、签发分片签名地址、HEAD 核对 |
| `sd/settings.py` | 系统设置和品牌设置（`sd_settings`），带短期缓存，改了不用重启 |
| `sd/portal.py` | 访客门户：公开快照索引 `public_captures`、总目录、标题搜索 |
| `sd/external_links.py` | 归档项的网盘下载链接 |
| `sd/telegram.py` | Telegram 机器人：发件箱、实时状态消息、完成推送、定时报告、命令 |
| `sd/runtime.py` | `DEPLOY_MODE`（k8s / docker），功能开关汇总给 `/api/settings` |
| `sd/worker.py` + `main_worker.py` | worker：两种模式都跑调度器、存储任务、门户索引、Telegram；Docker 模式下还跑原版后台任务和定时抓取 |
| `sd/docker_crawl_manager.py` | Docker 模式下替代原版 `CrawlManager` |
| `sd/dedupe.py` | Docker 模式的去重索引：从归档导入和重建、供节点查询、阻止删除仍被引用的归档 |
| `sd/audit.py` | 管理操作和安全事件的审计日志 |
| `sd/ssrf.py` | 出站地址校验（禁止内网、回环、云元数据地址，可显式放行） |
| `sd/migrations/` | Star Dream 自己的迁移 `sd_0001` 起，版本记在单独的 `sd_version` 集合里（原版 `version` 集合用不带条件的 `find_one()` 读版本，不能往里加文档） |

Agent 是一个独立的程序（`agent/` 目录，Python），单独打镜像。其中 `sd_agent/dedupe_proxy.py` 把爬虫的去重查询转给主控。

### 3. 新增 MongoDB 集合

所有改动只新增集合或字段，原有集合的结构和含义不变。

| 集合 | 内容 |
|---|---|
| `sd_storage_backends` | 存储桶：不可变 ID、连接参数、加密密钥、角色、配额、优先级、权重、状态、已用容量、健康记录 |
| `sd_file_replicas` | 每个文件的副本位置和校验时间 |
| `sd_storage_ops` | 迁移、校验任务的进度 |
| `sd_crawl_tasks` | 全局任务队列 |
| `sd_nodes` | 爬虫节点、标签、资源上报、令牌哈希 |
| `sd_upload_sessions` | 上传会话 |
| `sd_settings` | 系统设置、品牌、Telegram 配置 |
| `sd_public_captures` | 公开快照索引 |
| `sd_file_checks` | 每个文件最近一次完整性校验结果 |
| `sd_settings_files` | Favicon、Logo 等品牌图片 |
| `sd_tg_outbox` | Telegram 待发消息 |
| `sd_stats_daily` | 每日统计快照（报告里的增长用它算） |
| `sd_audit_log` | 审计日志 |
| `sd_worker_jobs`、`sd_worker_schedules` | Docker 模式下的后台任务队列和定时任务 |
| `sd_dedupe_entries`、`sd_dedupe_crawls`、`sd_dedupe_queue` | Docker 模式的去重索引：内容哈希及其所在归档、已导入的归档、等待更新的集合 |
| `sd_locks` | 调度器、定时器的锁，以及定时抓取防重复记录 |
| `sd_version` | Star Dream 迁移版本 |

`crawls` 集合新增可选字段 `externalLinks`（网盘下载链接），`organizations` 新增可选字段 `sdStoragePolicy`。

### 4. 兼容性原则

1. 原有的 `StorageRef{name}` 继续有效：升级时把 Helm 里的存储按原名导入注册表，名字就是 ID。
2. 存过文件的桶，地址、桶名、前缀不能改；要换位置只能走"存储迁移"。
3. 抓取记录仍然用原版的状态值，前端原有页面不改也能正常显示外部节点的抓取。
4. 原版迁移 0001–0060 照常运行；Star Dream 迁移单独编号，不跟上游撞号。
5. k8s 模式下，不开外部节点、不加存储时，行为与原版一致。

### 5. 与上游同步

- 开发分支 `stardream`，基于标签 `v1.27.3`。
- 上游发新版时，把上游标签合并进 `stardream`。新功能集中在 `sd/`、`agent/`、`frontend/src/features/sd/` 等新目录，以减少冲突。
- 对上游文件的改动在提交说明里标注，并在 ROADMAP 里登记。

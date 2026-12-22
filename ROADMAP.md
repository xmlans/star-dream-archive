# Star Dream Archive 路线图

- 基线：Browsertrix v1.27.3，本地分支 `stardream`
- 架构：[ARCHITECTURE.md](ARCHITECTURE.md)
- 详细设计：[docs/superpowers/specs/2026-12-17-star-dream-archive-design.md](docs/superpowers/specs/2026-12-17-star-dream-archive-design.md)

## 工作方式

- 每一期开工前，按详细设计写一份实现计划，放在 `docs/superpowers/plans/`，拆成可以单独验证的小任务。
- 每个任务先写测试再写代码，测试通过后在本地 `stardream` 分支提交。不推送到 GitHub，提交说明不加 AI 署名。
- 每一期结束时做一次整期验证：跑单元测试、集成测试和回归测试，把结果记在这份文件的"进度"一栏。
- 不用模拟数据、空按钮或没实现的接口冒充完成。做不到的功能在界面上明确说明。
- 对上游文件的改动尽量少，集中写在新目录里；改了哪些上游文件，记在每一期的"改动的上游文件"里。

## 分期

### 第 0 期：基线

**目标**：搭好开发和测试环境，确认原版在本机能跑、测试能过。

- 本机装 helm、k3d；用 k3d 部署原版，跑通原版的后端测试，作为回归基线。
- 写好 ARCHITECTURE.md、详细设计、ROADMAP.md。
- 建 `backend/btrixcloud/sd/` 包骨架、`sd_version` 迁移框架（`sd/migrations/`，由 `main_migrations.py` 调用）。
- `sd/runtime.py` 和 `/api/settings` 的 `sdFeatures` 字段，内容如实反映部署模式和功能开关。
- 默认显示名改成 Star Dream Archive（前端标题、应用栏），保留 LICENSE、NOTICE。
- 浅粉色主题：按详细设计 7.3 节修改前端主题变量，正文用正常的深色字。

**验收**：原版测试在 k3d 上全部通过（如有原版自带的不稳定用例，记下来）；`sd_` 迁移框架有单元测试。

### 第 1 期：多 S3 存储

**目标**：存储搬进数据库，网页上就能增删改，旧快照永远打得开。

- `sd/secrets.py`：加解密、打码、换密钥。
- `sd/ssrf.py`：出站地址校验。
- `sd/storage_registry.py`：注册表、锁定规则、选桶、用量、健康检测；`StorageOps` 改为查注册表。
- `sd_0001` 迁移：导入 Helm 里的存储，写默认设置；`sd_0002` 迁移：关闭原版副本复制定时任务，回填副本记录。
- 分三份计划：1A 后端注册表和写入路径，1B worker 和存储后台任务，1C 前端页面和整期验收。
- k8s 模式下按注册表生成爬虫用的存储 Secret。
- `sd/storage_jobs.py`：副本复制、存储迁移、完整性校验（先在 worker 里跑；第 4 期 Docker 模式也复用）。
- `main_worker.py` 和 Helm chart 里的 `sd-worker` Deployment。
- `/api/sd/storages*`、`/api/sd/storage-ops*` 接口。
- 前端：`/admin` 标签导航，Storage Management 页面（中英文）。

**验收**：
- 升级一个带数据的原版实例，所有旧归档都能回放；
- 新增 3 个 MinIO 桶以后，新抓取按优先级和权重分布到各个桶；
- 某个桶到了高水位，新抓取自动转到其他桶；
- 把一个桶的文件迁移到另一个桶，回放不受影响，SHA-256 全部一致；
- 停掉一个桶的 MinIO，健康状态变成故障，有副本的文件改用副本回放；
- 接口在任何情况下都不返回完整密钥。

**改动的上游文件**：`storages.py`（查桶、选桶、用量、副本回退签名与延迟清理）、`basecrawls.py`（副本回退签名）、`db.py`、`main.py`、`main_op.py`、`main_bg.py`、`logger.py`、`crawlconfigs.py`、`crawls.py`、`operator/cronjobs.py`、`operator/crawls.py`、`operator/models.py`、`profiles.py`、`uploads.py`、`file_uploads.py`、`colls.py`（新文件先选桶）、`orgs.py`（校验注册表桶名）、`webhooks.py`（事件 Webhook 地址加 SSRF 校验）、`background_jobs.py`（副本接管与组织清理）、`backend/pyproject.toml`、`backend/uv.lock`、`chart/`、`ansible/`、`frontend/docs/`、`frontend/package.json`、`frontend/tsconfig.json`、`frontend/src/routes.ts`、`frontend/src/index.ts`、`frontend/src/pages/admin/`、`frontend/xliff/zh-Hans.xlf`。

**1A 已知限制**（1B、1C 做完前一直有效）：
- 新增的存储池桶在 1B 之前没有副本：原版 `replicate-files-cron` 只复制 Helm 里的默认主存储。
- 非默认桶里的文件在删除时，原版的副本删除任务会留下没用的 rclone 任务。
- 删除组织时只清理默认桶里的 `<oid>/` 前缀。
- 依赖副本的生产实例不要只上 1A。
- 1C 之前没有设置页面：新的内部存储主机要通过 Helm 的 `sd_ssrf_allowlist` 或接口放行。
- 换密钥要等 1B 的重新加密才能做完，在那之前不要删掉旧密钥。
- 已缓存的签名地址在过期前仍用旧密钥或旧的 `accessEndpointUrl`；可以用原版超级管理员的“清除签名地址”接口强制刷新。
- 浏览器配置所在的桶变成只读、停用或已满后，用这个配置的工作流返回 `storage_unavailable`（定时的会被跳过），配置本身也不能编辑，直到桶回到 `active` 或在 1B 里迁移。
- 没有可写的桶时，定时抓取会被跳过而不是排队；排队在第 2 期做。
- 用量会漂移（去重索引、组织导入、桶里的杂散对象）；1B 的每日重算会修正，现在可以用重算接口。
- 导入时，`storage` 指向非默认 Helm 桶的组织，新文件会进存储池，因为那个桶导入后是只读；需要手工固定。
- 回滚步骤和“空闲时升级”见设计文档第 12 节。

### 第 2 期：任务队列和执行器抽象

**目标**：所有抓取先进全局队列，k8s 原有行为不变。

- `sd/crawl_lifecycle.py`：把收尾逻辑从 `operator/crawls.py` 里抽出来，Operator 改为调用它。
- `sd/task_queue.py`、`sd/scheduler.py`、`sd/executors/k8s.py`。
- `run_now_internal` 和 `CronJobOperator` 改为入队；`shutdown_crawl` 和 `pause_resume_crawl` 按执行器分别处理。
- `sd_0003` 迁移：给正在运行的抓取补任务记录。
- `/api/sd/tasks*`、`/api/sd/scheduler` 接口；Task Scheduler 页面。

**验收**：原版 k8s 回归测试全部通过；全局并发上限、优先级、暂停派发都按预期生效；同一个抓取不会被派发两次（并发派发的测试）。

**改动的上游文件**：`operator/crawls.py`、`operator/cronjobs.py`、`crawlconfigs.py`、`crawls.py`、`main.py`（挂载任务队列接口）、`frontend/src/routes.ts`、`frontend/src/index.ts`、`frontend/src/pages/admin/index.ts`（Task Scheduler 路由）。

### 第 3 期：外部节点和 Agent

**目标**：外部 Docker 节点能接入并完成抓取，节点不持有任何 S3 密钥。

- `sd/nodes.py`、`sd/agent_api.py`、`sd/upload_sessions.py`、`sd/executors/agent.py`。
- `agent/`：Agent 程序、上传网关、Redis 中转、Docker 控制、断点恢复、`docker-compose.yml`、`firewall.sh`、说明文档。
- 节点执行器加入调度：选节点、租约、确认超时、断线重试、暂停、继续、停止、超时。
- 上传核对、深度校验入队。
- Crawler Nodes 页面；抓取详情页对外部节点的抓取显示执行节点，实时观看处明确写"外部节点不支持"。

**验收**：在 k3d 主控上加一个本机 Docker 节点，完整跑一次抓取并能回放；拔掉节点后任务在宽限期之后自动重试；伪造的上传回报（错的大小、别的路径、作废的租约）都被拒绝；吊销令牌后节点立即失效。

**改动的上游文件**：`main.py`（挂载 Agent API 与 `NodesStore`/`UploadSessionStore`/`AgentExecutor`）、`models.py`（`CrawlOut` 新增 `sdTaskId`/`sdExecutor`/`sdNodeId`）、`crawls.py`、`crawlconfigs.py`（外部节点暂停/恢复/停止/取消与禁用实时观看/配置热更新）、`orgs.py`、`webhooks.py`（外部节点收尾恢复幂等）、`frontend/src/routes.ts`、`frontend/src/index.ts`、`frontend/src/pages/admin/index.ts`（Crawler Nodes 路由）、`frontend/src/types/crawler.ts`、`frontend/src/pages/org/workflow-detail.ts`、`frontend/src/pages/org/archived-item-detail/archived-item-detail.ts`（显示执行节点并说明外部节点不支持实时观看）、`frontend/xliff/zh-Hans.xlf`。

### 第 4 期：Docker 模式主控

**目标**：不用 k8s，在 1–2 vCPU、4GB 的机器上用 `docker compose up` 跑起来。

- `sd/docker_crawl_manager.py`，`main.py` 按 `DEPLOY_MODE` 选择。
- 重构 `main_bg.py`，让后台任务可以在 worker 进程里直接调用；worker 的定时器负责定时抓取和定时后台任务。
- 前端 nginx 的 Docker 模板。
- `deploy/docker/`：Compose、`.env.example`、`gen-env.sh`、MinIO 和 Caddy 可选服务、本机节点可选服务、说明文档。
- 不支持的功能在前端隐藏或说明，后端返回 `feature_unavailable_in_deploy_mode`。
- `import-from-k8s.sh`，用测试实例演练。

**验收**：
- 全新安装：一条命令启动，登录，建工作流，本机节点完成抓取，回放；
- 定时抓取按时触发；
- 后台任务（删除、重算统计等）正常；
- 主控常驻内存不超过 2.5G；
- 测试实例导入后，原有归档都能回放。

**改动的上游文件**：`crawlmanager.py`（`CrawlManagerLike`）、`main.py`、`ops.py`、`main_migrations.py`、`main_bg.py`（Docker 模式 `DockerCrawlManager` 选择、跳过 k8s 检查、引导初始存储、抽离 `run_bg_job`）、`storages.py`、`emailsender.py`、`crawlconfigs.py`（Docker 模式可选环境配置与默认渠道）、`models.py`、`orgs.py`、`operator/collindexes.py`（`Organization.storage` 可选与空值保护）、`db.py`、`basecrawls.py`、`background_jobs.py`、`crawls.py`、`colls.py`、`profiles.py`（`CrawlManagerLike` 兼容与 Docker 模式功能禁用返回 `feature_unavailable_in_deploy_mode`）、`frontend/src/features/crawl-workflows/workflow-editor.ts`、`frontend/src/pages/org/`（`index.ts`、`workflow-detail.ts`、`archived-item-detail/`、`archived-item-qa/`、`browser-profiles-list.ts`、`browser-profiles/profile.ts`、`collection-detail/`、`settings/` 按 `sdFeatures` 隐藏或提示不支持功能）、`frontend/xliff/zh-Hans.xlf`。

### 第 5 期：品牌、系统设置、网盘下载

- `sd/settings.py`（品牌、系统两组设置的读写和缓存；Telegram 设置本轮暂缓）。
- Branding 页面；首页 HTML 由后端替换 meta；favicon、Logo、英文展示字体上传；页脚的源代码链接（默认 `https://github.com/xmlans/star-dream-archive`）。
- System Settings 页面；调度器、选桶、健康检测、Operator 的爬虫资源都改为读设置。
- `externalLinks`：接口、编辑对话框、归档项详情页、公开 Collection 下载区。

**验收**：改网站名称、Logo、Favicon 以后，不用重启就生效，分享链接预览也是新名字；系统设置改完下一轮调度就生效；网盘链接只在公开内容里对访客可见。

**改动的上游文件**：`main.py`（挂载 `init_sd_settings_api` 与 `BrandingStore`）、`operator/crawls.py`（读取系统设置爬虫 CPU/内存上限）、`models.py`、`crawls.py`、`basecrawls.py`、`colls.py`（`externalLinks` 校验与规范化、公开 Collection `externalDownloads`、公开工作流回放过滤）、`frontend/frontend.conf.template`（`/index.html` 代理至 `/api/sd/index.html` 与原始回退）、`frontend/src/routes.ts`、`frontend/src/pages/admin/index.ts`、`frontend/src/index.ts`、`frontend/src/utils/app.ts`、`frontend/src/utils/state.ts`、`frontend/src/components/layout/app-bar.ts`、`frontend/src/types/crawler.ts`、`frontend/src/types/collection.ts`、`frontend/src/features/archived-items/item-metadata-editor.ts`、`frontend/src/pages/org/archived-item-detail/archived-item-detail.ts`、`frontend/src/pages/collections/collection.ts`、`frontend/xliff/zh-Hans.xlf`。

### 第 6 期：访客门户

- `sd/portal.py`：公开快照索引的建立和维护、`sd_0004` 迁移、每晚对账。
- 公开接口和限速。
- 门户首页、网址快照日历、标题搜索、公开 Collection 总目录（中英文）。

**验收**：把 Collection 设为公开以后，几分钟内就能按网址查到它的页面；改回私有以后查不到；"仅链接可见"的 Collection 从来不出现；超过频率限制返回 429。

**改动的上游文件**：`main.py`（挂载 `init_portal_api`）、`basecrawls.py`、`colls.py`、`pages.py`（抓取删除、Collection 变更及页面重索引时标记公开索引刷新）、`frontend/frontend.conf.template`（`/api/` 透传 `X-Forwarded-For`）、`frontend/src/routes.ts`、`frontend/src/pages/index.ts`、`frontend/src/index.ts`（门户首页、`/search`、`/collections` 路由与组件）、`frontend/xliff/zh-Hans.xlf`。

### 第 7 期：Telegram 统计监控机器人（本轮暂缓）
**范围变更**：本轮不实现或验收 Telegram 统计监控机器人；以下设计仅供以后参考，不作为本轮完成条件。其他阶段保持原计划。

- `sd/telegram.py`：发件箱、实时状态消息、完成推送、`sd_stats_daily` 和定时报告、命令轮询。
- Telegram 设置页面、发送测试消息、失败消息列表。

**验收**：用你提供的测试 Bot 和测试频道：状态消息按时编辑更新；完成的公开备份推送且只推一次；日报内容和后台数字一致；只有白名单里的人能用命令；配置代理后能正常连接。

### 第 8 期：备份、回滚和全面回归

- `scripts/sd-backup.sh`、`scripts/sd-restore.sh`（k8s 和 Docker 两种）。
- 升级、回滚、迁移文档（中英文）。
- k8s 模式和 Docker 模式各做一次完整回归；用测试实例演练"备份 → 升级 → 回滚"。
- 可选：用你提供的 R2 或 B2 测试桶做兼容性测试。

**验收**：演练记录写进文档；两种模式的回归测试全部通过。

**改动的上游文件**：无（仅新增 `scripts/sd-backup.sh`、`scripts/sd-restore.sh`、`scripts/sd-mongo-common.sh` 与运维文档 `docs/ops/sd-upgrade.*.md`）。

### 第 9 期：统一门户与多服务器媒体存储

先接通公开门户与存储，再对接应用。Browsertrix 负责网页，Calibre-Web 负责电子书，Audiobookshelf 负责有声书。三类内容共用星梦入口，现有网页回放、下载权限和管理界面保留。

- **9A 统一门户**　首页按网页、电子书、有声书选择搜索范围。书库支持按标题或作者搜索、分页、公开阅读和音频播放，提供可配置的 Calibre-Web 和 Audiobookshelf 入口。未发布或已撤下的内容不进入访客目录。
- **9B 存储适配**　复用第 1 期多 S3 注册表、组织选桶、用量、迁移、完整性校验和已验证副本回退。每个文件使用不可变对象键。管理员先导入私有文件，再审核发布。媒体按需读取，支持 HTTP Range。数据库与应用配置保留在各自服务本地。
- **9C 应用接入**　先用本地离线样本验证导入，再用隔离服务验证 Calibre-Web 书库快照和 Audiobookshelf 媒体目录同步、更新与下架。原库保持单写，不把 SQLite 放到共享对象存储。禁止默认公开源库或跨库继承权限。
- **9D 后续**　跨库联合检索、统一身份与授权映射、多章节和多版本关联。备份演练覆盖应用数据库、媒体记录和所有桶，独立验证单节点故障恢复。

**验收**　同一门户可搜索、查看和播放已发布样本。源桶不可读时可从已验证副本读取。切换私有后目录与新读取请求均拒绝访问。分别记录本地替身、真实对象存储与两个原生应用的验证范围。

## 以后再做

- Docker 模式下的浏览器配置文件、QA 分析、爬虫代理。
- 外部节点抓取的实时观看。
- 跨节点断点续抓。
- 访客提交网址存档。
- 全文搜索。

## Docker 模式的网页去重

同一个集合里，内容没变的资源只存一份，以后的抓取只写一条指向旧记录的 `revisit`。沿用 Browsertrix 自带的去重，归档格式和依赖关系不变，只替换 Kubernetes 专用的索引服务。Kubernetes 模式仍用原来的索引。见[设计](docs/superpowers/specs/2026-12-21-docker-dedupe-design.md)和[使用说明](docs/ops/sd-dedupe.zh.md)。

已实现：

- 索引存在现有的 MongoDB 里，由 worker 从归档自带的索引文件导入、更新和重建。
- 爬虫的查询经节点转给主控，只能查当前任务所用的集合，不能修改索引。查询失败时按没有重复处理，抓取继续。
- 仍被其他归档引用的归档不能删除，要先删引用它的归档。
- 按网站下载时，补上被引用的原始记录。
- Compose 部署的新组织默认显示去重选项，可用 `DEDUPE_FEATURE_ENABLED_DEFAULT` 关闭。

和原方案的差别：原方案为每个集合另跑一个 Redis 索引，空闲时保存到 S3。现在改用 MongoDB，不需要额外的服务和内存，不需要保存和恢复，也不用向节点开放可写的 Redis。索引丢失时可以从归档重建。

开发前的试验：2026-12-21 用爬虫镜像和一个 Redis 容器，对同一页面连续抓取两次。第一次 749,600 字节，第二次 99,436 字节，42 个资源全部识别为重复，节省约 87%。这是短时间内重复抓取的结果，内容有变化时节省会减少。

限制：

- 后来的归档依赖较早的归档，丢失一份会影响多份，所以启用前应先设置存储副本。
- 小于 1 KB 的记录不去重。
- 被引用的归档移出集合后，整个集合的回放和下载可能缺内容。
- 旧版节点照常抓取，但不去重。用了 `agent/scripts/firewall.sh` 的节点，升级后要重新运行它。

**改动的上游文件**：`basecrawls.py`（删除前检查引用，删除后解除登记）、`orgs.py`（删除组织时不受引用限制）、`frontend/src/features/archived-items/delete-item-dialog.ts`、`frontend/src/features/collections/templates/purge-index-dialog.ts`、`frontend/src/pages/org/collection-detail/collection-detail.ts`、`frontend/src/pages/org/settings/components/deduplication.ts`（Docker 模式的提示文字）。

**验收（2026-12-21）**

[真实抓取检查](scripts/sd-dev/verify_dedupe_crawl.py)在全新的 Compose 部署和本机节点上，把同一个测试网站抓了三次：

- 第一次 416,363 字节。改动首页后再抓，第二次 22,330 字节，少 95%：首页重新保存，图片只写引用。测试页以图片为主，真实网站节省多少取决于内容变化。
- 第二次的归档在浏览器里能完整回放，两个域名各自的单站下载也能单独回放。
- 从头重建索引后统计一致。
- 挡住查询接口再抓第三次，抓取照常完成，内容完整保存。
- 被引用的归档拒绝删除，先删引用方后可以删除。

后端 `test_sd` 823 项、节点 107 项、前端 122 项通过。代码审查发现的 16 处问题已修，其中 3 处可能让归档缺内容，1 处可能让抓取一直卡住。

未验证：另一台服务器上的节点、真实的旧版防火墙规则（自动改为不去重只有单元测试）、大量归档时的导入速度。

## 进度

| 期 | 状态 | 实现计划 | 验证记录 |
|---|---|---|---|
| 0 | 完成 | 0 期计划 | k3d 环境可重建，上游基线 638 过 12 败 |
| 1A | 完成 | 1A 计划 | 1A 存量数据升级到当前版本通过 |
| 1B | 完成，已在集群验收 | 1B 计划 | 副本、迁移、故障回放、修复和 worker 接管通过 |
| 1C | 完成，窄屏和键盘操作未系统检查 | 1C 验收清单 | 生产构建和六个管理页的浏览器检查通过 |
| 2–3 | 完成 | [Agent 运行说明](agent/README.md) | 本机节点真实抓取、上传、回放通过，未在另一台服务器试过 |
| 4 | 完成 | [Compose 配置](deploy/docker/docker-compose.yml) | 全新安装、真实抓取、丢库恢复通过 |
| 5 | 完成 | [设计](docs/superpowers/specs/2026-12-17-star-dream-archive-design.md) | 接口、NGINX 和管理页检查通过 |
| 6 | 完成 | [设计](docs/superpowers/specs/2026-12-17-star-dream-archive-design.md) | 权限切换、按网址查快照和首页检查通过，未压测 |
| 7 | 本轮暂缓 | - | - |
| 8 | 备份恢复完成，换回旧镜像未演练 | [中文](docs/ops/sd-upgrade.zh.md) · [English](docs/ops/sd-upgrade.en.md) | Compose 丢库恢复后回放通过，Kubernetes 恢复未演练 |
| 9 | 9A–9C 完成，9D 未开始 | [存储服务器部署指南](docs/ops/sd-media-storage.zh.md) | 两套存储服务器和两个原生应用在一台机器上联调通过，未在多台真实服务器上运行 |

### 接手复查与整体验收（2026-12-21）

以下均在本机执行。前面各节保留当时的记录，其中的待验收项以本节为准。

| 检查 | 结果 |
|---|---|
| 后端 `test_sd` | 796 项通过 |
| Agent、前端 Node | 92 项、122 项通过，前端生产构建通过 |
| 上游 Kubernetes 回归 | 完整运行 631 过 19 败。其中 8 项只在 Windows 上失败；5 项是上传单元测试的替身过时，已修；5 项配置文件测试在新集群重跑通过。剩下 1 项是排队中的抓取被停止后没有记录停止请求，已修，并放宽了该测试的一处断言：排队中的抓取会立即取消，工作流不会显示“停止中”。停止与取消测试在新集群上 6 项通过。修复后没有再跑完整回归 |
| [集群存储验收](scripts/sd-dev/verify_storage_jobs.py) | 副本、迁移、断桶回放、损坏修复和 worker 接管通过 |
| k3d 从 1A 升级 | `sd_version` 1 → 4，6 个归档项保留 |
| [Compose 抓取验收](scripts/sd-dev/verify_compose_crawl.py) | 按安装文档全新部署，本机节点抓取真实网页，访客可查到网页、封面和两种下载，SHA-256 一致。主控四个容器内存峰值约 595 MiB |
| Compose 丢库恢复 | 停写、备份、删除数据库卷、恢复后，记录数一致、归档可回放，节点用原令牌重连 |
| [媒体验收](scripts/sd-dev/verify_media_e2e.py) | 上传、发布、撤回、断桶切换和 Calibre 快照同步通过 |
| [存储服务器验收](scripts/sd-dev/verify_media_storage.py) | 两套 Garage、Calibre-Web 0.6.28 和 Audiobookshelf 2.39.0：上传、播放、导入、公开阅读、单台断开、挂载进程崩溃后恢复通过 |
| 对象存储兼容性 | 后端 S3 测试改用 Garage 2.6.0 运行，除写死 MinIO 端口的 2 项和 1 项超时外全部通过 |

复查中修复的问题：

- 主控短暂中断时，节点会放弃正在进行的抓取。现在在租约期内重试。
- 一个无法生成的任务会让节点心跳一直失败。现在只退回该任务。
- worker 重启后，Docker 模式的后台任务可能停在运行中。现在会重排，三次后判失败。
- worker 退出时可能留下未释放的租约，推迟接管。
- 管理页读取失败后仍可保存，会用默认值覆盖现有设置。现在读取成功前禁止保存。
- 爬虫容器可访问宿主机服务和局域网，已补防火墙规则。Linux 主机需手动安装该脚本。
- 经 Caddy 访问时，所有访客共用一份限速额度。见 `SD_TRUSTED_PROXIES`。
- 重建后端容器后，前端一直返回 502。现在按请求解析后端地址。
- 有声书快照目录为空时，会撤回该来源的全部已发布内容。现在拒绝执行并提示检查目录。
- Docker 部署使用自带 MinIO 时，访客下载整个集合和查看封面得到 0 字节。原因是后端按 Kubernetes 服务名读取文件，现在按部署方式选择内部地址。
- 真实 HTTPS 抓取的归档无法按网站下载（422），因为爬虫会重复写入 `WARC-Protocol` 头。现在只要求决定内容归属的头唯一。
- 管理员给集合设置的封面没有显示在首页和集合目录。
- 归档登记被拒后，没有文件的抓取仍标为完成。现在与 Kubernetes 一致，按失败处理并重试。未抓到页面就被停止的，记为已取消。
- 工作流设置了抓取大小上限时，归档会比上限略大，上传因此被拒。现在上传限额至少是全站上限，并且不低于抓取上限的两倍。
- 没有设置公开地址的存储桶使用旧版签名链接，Garage 等服务会拒绝，导致无法回放和下载。现在统一使用 V4 签名。
- Docker 模式抓取时没有截图，也没有提取网页文字，集合因此选不到封面。现在保存缩略截图和文字；全尺寸截图只供 QA 使用，仍不保存。已有归档要重新抓取才有。
- 集合封面只能选页面截图或默认图，从别处上传的 WACZ 常常没有截图。现在可以上传自己的图片，服务器按内容检查类型。
- 上传被服务器以 400 拒绝时，页面一直转圈。现在会提示失败。网址列表文件被拒绝时，工作流也不会再被存成没有网址的状态。
- 按网站下载的元数据上限是 32 MiB，一个约一万页的论坛就会超出。现在是 64 MiB，抓取程序的内部记录不再占用额度。
- 存储页顶部显示总容量、已用比例和已启用存储桶的剩余配额。
- 在一台独立的 Docker 主机上装节点并真实抓取，结果正确，重启后自动恢复（测试用 HTTP，没有经过 Cloudflare）。创建节点时给出的配置改用 `APP_ORIGIN`，不再因为反向代理没转发协议而写成 `http://`。

访客页面（2026-12-21）：

- 首页、搜索、书库、集合、组织、登录和使用指南页统一为粉蓝渐变和圆角卡片，已在 1360 和 375 像素宽度检查。
- 首页新增“第一次来？”模块，链接到 `/guide` 的六篇指南。
- 界面语言取浏览器语言列表中第一个支持的语言，繁体中文归入简体中文界面，都不支持时用英文。访客在菜单中选过的语言优先。首屏最多等待翻译文件 1.5 秒，避免先闪英文。回放器（ReplayWeb.page）自身的按钮仍是英文。

媒体库更新与在线阅读（2026-12-21）：

- 书和有声书按 16 MiB 分段上传，直接写入 S3 分段上传，不在主控落盘。完成后在后台回读校验，再登记。中断的上传 24 小时后清理。
- 替换保留条目编号、链接和公开设置，新对象校验通过后才切换，旧对象延迟十分钟删除。删除同样走延迟清理，副本随后回收。由 Calibre-Web 或 Audiobookshelf 管理的条目拒绝这两种操作。
- EPUB 用 epub.js 在浏览器里阅读。书页放在禁止脚本的沙箱框架里，并禁止加载外站内容。支持目录、字号、三种背景和续读。
- 有声书支持倍速和续播。续读和续播的位置只存在访客浏览器里。
- 公开的 EPUB 现在不需要“允许下载”就能读取全文，与 PDF 一致。

界面语言、图标和页脚（2026-12-21）：

- 简体中文的 2,809 条界面文字全部译完，包括管理后台，用词已统一。
- 工作流表单、列表表头等约 180 条文字以前总显示英文，因为它们在语言包载入前就已固定。现在由 `frontend/src/main.ts` 先载入语言包，再运行主程序。在菜单里切换语言会刷新页面。
- 每种语言单独一个文件，访客只下载自己的那种。以前语言包被并进约 1 MB 的大文件，网速低于 4 Mbit/s 时会先显示英文。现在 1.6 Mbit/s 下约 3.8 秒直接显示对应语言。
- 德语、法语、西班牙语、葡萄牙语（巴西）和瑞典语译完访客能看到的文字和通用组件。登录后的页面仍有一部分显示英文：德、葡、瑞典语各约 2,200 条，法语约 1,430 条，西班牙语约 840 条。译文未经母语者校对。
- 所有页面换用新的标签页图标。图标源图裁到头部，16 像素下也能辨认；手机主屏幕和默认分享图用整张图。在“站点品牌”上传的图标仍然优先。
- 页脚的帮助论坛改为 Telegram 频道，Browsertrix 致谢和版本号改为“© 当前年份 Star Dream”。源代码链接保留，LICENSE 和 NOTICE 不变。
- 验证：六种语言各开首页、指南、登录、集合目录、集合和机构页，宽 1280 和 390 像素，没有横向溢出、脚本错误或漏译。占位符逐条核对。

安装包（2026-12-21）：

- `scripts/sd-package.sh` 构建镜像并生成 `dist/` 下的压缩包，内含镜像、`install.sh` 和[部署教程](docs/ops/sd-deploy.zh.md)。只打包已提交的文件。
- 容器日志每小时归档，按天压缩，保留 365 天（`SD_LOG_KEEP_DAYS`）。Docker 自己的日志每个服务最多 100 MB。
- 用户手册改为第一次打开时才加载，访客打开首页不再连接 Google 和 GitHub。
- 在全新的 Debian 12 容器里按教程验证：现装 Docker、安装（266 秒，含下载）、HTTPS 登录、抓取、访客回放、日志归档和过期删除、备份、升级、重启后自动恢复。证书用 Caddy 的本地证书，没有测试真实域名的申请。用自己的 Nginx 和证书安装也已验证：照抄教程的配置，8080 被占用时换到 8081，模拟 Cloudflare 转发时能识别真实访客，伪造的地址不被采用。没有接真实的 Cloudflare，“存到 S3”的安装方式也没有跑过。
- 公开集合页顶部的 Browsertrix 标志按用户要求去掉。首页标题下默认显示“那些属于我们的记忆，已经渐渐模糊了...”，可在后台改。
- 默认信任 Cloudflare 的地址段，经过它时仍按访客的真实 IP 限流。默认站名改为“星梦档案馆”，默认端口改为 23234，被占用时安装脚本自动换端口。
- 开源文件夹用 `git archive` 导出，`.gitattributes` 里的 `export-ignore` 排除上游的 GitHub 自动任务和内部计划。

搜索引擎优化（2026-12-21）：

- 每个公开页面有自己的标题、描述、规范网址、分享卡片和结构化数据，由后端写入 HTML，不运行 JavaScript 也能读取。
- 新增 `/sitemap.xml`，`robots.txt` 指向它。搜索结果、登录页、后台和仅限链接访问的集合标为 `noindex`。
- 不存在的页面以前返回 200，现在返回 404。
- 脚本启用压缩和长期缓存，主脚本传输量由 1,026 KB 降到 280 KB。生产页面不再加载未使用的 Sentry 脚本。
- 品牌设置里的标题模板以前只在预览中生效，现在用于所有页面。
- 说明见[搜索引擎优化指南](docs/ops/sd-seo.zh.md)。中英文共用网址，搜索引擎通常只收录一种。

尚未验证：搜索引擎的实际收录、真实云 S3、另一台服务器上的节点、公网域名与 Caddy 证书、Kubernetes 备份恢复、换回旧镜像。

### 1B 本地验证记录

- `backend/test_sd` 全量 538 项通过，9 条 Pydantic 和 FastAPI 弃用警告。整理执行器参数后重跑调度、队列与生命周期测试，47 项通过。
- Ruff 检查和格式、Linux 目标 mypy、Helm lint 及 worker 启停两种渲染通过。Windows mypy 仍报告 `utils.py` 的 3 个 Unix 专用接口。Pylint 为 9.99/10，仍报告这 3 个接口和重复代码。
- 本地 MongoDB 与 MinIO 使用独立临时库和桶。已覆盖租约续租超时与接管、重复调度、迁移断点、损坏副本重检、回放回退和组织清理竞争。当前 worker 还运行第 2 期的抓取调度器。
- MongoDB 租约用于协调主进程。进程暂停或网络延迟期间，已发出的 S3 和 Kubernetes 请求仍可能完成。任务通过条件更新、稳定的任务 ID 和检查点降低重复执行风险。创建 CrawlJob 请求发出后若结果未知，需按抓取 ID 核对集群状态后再重试。
- Task 22 的上游集群回归和 Task 23 的 k3d 演练仍待执行。演练脚本按接口上限使用优先级 100，通过暂时切换 Service 选择器模拟故障，保留第二个 MinIO 的 `emptyDir` 数据。

### 第 2–3 期本地验证记录

- 调度 worker 处理外部节点任务，主 API 提供节点注册、回报和上传接口。任务确认同时校验确认期限、租约期限、节点和序号。重派时保留原存储绑定，更换租约和 Agent 工作卷。
- `backend/test_sd` 全量 554 项通过，10 条弃用警告。调整节点槽位上限和抓取输出字段后，相关 69 项回归通过。Agent 68 项、前端 71 项通过。后端 Ruff、Linux 目标 mypy 和本轮改动的 Agent 文件 Ruff 检查通过。
- 本机 MongoDB、MinIO 覆盖注册竞争、租约过期与撤销、暂停和离线宽限、退避重试、迟到回报、预签名单次和分片上传、错误大小拒绝、文件入库、深度检查排队及过期分片清理。上传使用测试字节，未验证真实网页抓取结果。Docker Engine、Redis 和组织用量服务在相应测试中使用替身。
- Agent 结束回报及租约撤销共用 `finishing` 状态。任务先保存本次结果和序号并解除租约，worker 每 15 秒检查未收尾任务。MongoDB 隔离测试覆盖并发处理、跨月恢复、用量和工作流计数、Webhook 创建和发送前后的中断。发送结果不明时需要人工核对，测试使用模拟发送器。普通租约无法严格隔离迟到的写入，页面、集合、配置文件等处理可能重跑。
- 失败和取消时把文件清单暂存到抓取记录，按本次收尾 ID 扣减用量，沿用延迟删除和引用检查。MinIO 隔离测试覆盖中断重放、延迟删除及保留清理任务的退避期限。
- 沿用 `PAUSED_CRAWL_LIMIT_MINUTES`。到期后调度器请求停止，节点成功回报后记录 `stopped_pause_expired`。节点失联未确认时仍按租约规则处理。测试覆盖暂停期间停止、恢复与超时竞争、容器退出回报迟到、失败后手动重试。
- 收尾恢复和暂停修正后的全量回归通过，后端 `test_sd` 570 项（36 条弃用警告）、Agent 74 项、前端 Node 71 项。后端 Ruff、Linux 目标 mypy、Agent 改动文件 Ruff 均通过。测试库、桶及两个本机测试容器的运行状态均已恢复。
- 已用断网的 Browsertrix 1.15.6 和 Redis 抓取合成站点。暂停、恢复分别生成一段 WACZ。两段都检查正文、大小和哈希，完整 URL 回调和上传由测试程序转发到实际 Agent 网关及控制面，MinIO 逐字节读回一致。见 [verify_agent_capture.py](scripts/sd-dev/verify_agent_capture.py)。Docker 控制、部分进度上报和组织用量仍用替身。
- 待验收项目包括真实断线重派、直接从爬虫连接网关、完整 WACZ 回放、上游 Kubernetes 回归及浏览器管理页。进程中断目前通过测试注入异常和取消来模拟，尚未进行真实进程强制终止演练。

### 第 4–6、8 期本地验证记录

- 本轮重跑后端 `test_sd` 642 项通过，57 条弃用警告。Agent 74 项、前端 Node 82 项通过。独立运行的存储表单、双段 WACZ 和备份恢复联调各 1 项通过。后端 Ruff、格式和 Linux 目标 mypy 通过。前端只做 Node 用例、门户相关文件语法检查、辅助函数类型检查和中文资源检查。
- 公开索引在首次运行和 UTC 跨日时对账，平时由变更队列刷新。上游迁移可能重置索引，因此由 `create_sd_indexes` 重建。查询时再次核实页面、归档项、组织和公开集合归属。标题搜索每页 20 条，网址搜索每页 100 条，年度总数涵盖全部匹配项，月历只展示当前页。限速为每进程每个客户端 IP 一个令牌桶，需在实际代理链核对来源地址。
- [备份演练](scripts/sd-dev/verify_backup_restore.py) 覆盖随机库版本 3 → 4、恢复至新的空库、非空库保护和损坏检测。未执行部署、k3d、实际 Helm 渲染或真实镜像回退。上述结果仅覆盖本地验证范围。

### 门户、回放与单站下载增量验证

- 首页使用粉蓝渐变检索区、Telegram 订阅与归档请求链接、三栏公开统计和管理员精选集合。未配置可见精选时展示最近更新。全站统计仅计入仍有组织归属的公开集合。按成功且未删除的归档项汇总抓取与上传的页数、归档字节数，同一归档项跨集合只计一次。页数包括重复抓取，容量不含副本。归档项计数器可能滞后，汇总超时保留集合信息并以短横线表示其余项。
- 保留 Browsertrix 集合页和整包下载。回放右上角按当前主机导出新的无签名 WACZ。沿用公开或未列出集合的下载许可，在返回前复核集合成员和下载权限。按精确主机匹配，不区分端口，不包含子域或第三方资源，用到跨站资源的页面可能无法完整回放。去重引用指向的原始记录会一并写入，在其他主机或集合外的归档里也一样，但不列为页面。原始归档已不存在时，`datapackage.json` 会写明缺少几条。
- 单站导出需有界扫描集合中的源包，每进程同时处理一份，最多 256 个 WACZ、合计 2 GiB 输入（含集合外被引用的归档），存储读取阶段限时 180 秒。需为源包和输出预留临时磁盘。超限或不支持的索引、嵌套包会拒绝导出。大集合仍需分段索引和异步导出设计。
- 本地后端 `test_sd` 705 项通过（57 条警告），Linux 目标 mypy 检查 162 个文件通过。Agent 87 项、前端 Node 111 项通过。[浏览器组件验证](scripts/sd-dev/verify_portal_browser.py) 覆盖中英文、加载、空结果、缺失统计、限流重试与回放下载入口。未安装前端依赖，完整应用构建与登录管理页尚未验收。
- [本地抓取联调](scripts/sd-dev/verify_agent_capture.py) 两项通过。覆盖真实 HTTP 断线与租约重派、爬虫直接签名上传、MongoDB 和 MinIO、单站下载接口及撤销下载权限。断网 ReplayWeb.page 分别从原始双段和单站导出文件重放两页正文。节点容器控制、部分进度、组织服务仍有测试替身。
- [导入脚本验证](scripts/sd-dev/verify_import.py) 12 项通过，外部命令使用替身。备份恢复、两套 Nginx 模板各 2 项本机验证通过。尚未执行真实集群导入、部署或生产验收。

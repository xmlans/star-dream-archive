# Star Dream Archive 详细设计
> **本轮范围调整**：Telegram 统计监控机器人暂不实施或验收。本文相关机器人、设置、界面和测试描述保留备查，不作为本轮要求；其他设计不变。详见 ROADMAP 第 7 期。

- 日期：2026-12-17
- 基线：Browsertrix v1.27.3（提交 `ef2a39ef`），本地分支 `stardream`
- 现状分析和架构总览：[ARCHITECTURE.md](../../../ARCHITECTURE.md)
- 分期：[ROADMAP.md](../../../ROADMAP.md)

本文是已和项目负责人逐段确认的设计。每一期开工前，按这份设计另写实现计划（`docs/superpowers/plans/`）。

## 0. 已确认的决定

| 问题 | 决定 |
|---|---|
| 接入外部节点的架构 | 执行器抽象 + 全局任务队列 + 节点上传网关（节点不持有 S3 密钥） |
| Docker 部署 | 主控也支持 Docker Compose（Docker 模式），原 k8s 部署保留 |
| 现有数据 | 有一个测试用的 Browsertrix，可用来演练兼容性，数据不要求保留 |
| 测试环境 | 本机 Docker Desktop：Docker 模式 + 多个 MinIO 桶 + 本地节点；k8s 模式用 k3d + helm |
| 访客 | 首页是访客门户，访客不登录也能用；公开注册保持关闭；右上角保留"登录"按钮给内部人员 |
| 访客功能 | 按网址查快照、跨组织公开 Collection 总目录、按标题和关键词搜页面（不做访客提交存档） |
| 网盘下载 | 只设在每个归档项上 |
| Telegram | 置顶实时状态消息、推送已完成的备份、定时统计报告、命令查询（不做逐条故障事件通知） |
| 代码提交 | 只在本地 `stardream` 分支提交，不推送；提交说明不加 AI 署名 |
| 外观 | 浅粉色主题，正文用正常的深色字；英文展示字体 Energetic Script Limited 只用在网站名称和标题上，通过 Branding 页面上传，不放进代码仓库（7.3 节） |
| 源代码链接 | 默认 `https://github.com/xmlans/star-dream-archive` |

## 1. 运行时结构

### 1.1 部署模式

环境变量 `DEPLOY_MODE`：`k8s`（默认）或 `docker`。`sd/runtime.py` 汇总当前模式下的功能开关，通过 `/api/settings` 的新字段 `sdFeatures` 告诉前端：

```json
{
  "deployMode": "docker",
  "k8sExecutor": false,
  "profileBrowser": false,
  "qa": false,
  "dedupe": false,
  "crawlerProxies": false,
  "liveWatch": false
}
```

前端据此隐藏入口，或者显示"当前部署方式暂不支持"。后端对不支持的接口返回 400 `feature_unavailable_in_deploy_mode`。外部节点上的抓取在两种模式下都不支持实时观看（`liveWatch` 按抓取判断）。

### 1.2 worker

新入口 `main_worker.py`，单副本，部分循环靠 `sd_locks` 里的锁保证同一时刻只有一个实例在跑。两种模式都部署（k8s 模式下给 Helm chart 加一个 `sd-worker` Deployment）。

| 循环 | k8s 模式 | Docker 模式 |
|---|---|---|
| 调度器（派发任务、处理租约过期、节点离线） | ✓ | ✓ |
| 存储健康检测、用量重算、副本复制、迁移、完整性校验 | ✓ | ✓ |
| 公开快照索引维护 | ✓ | ✓ |
| Telegram 发件箱、实时状态、定时报告、命令轮询 | ✓ | ✓ |
| 每日统计快照 | ✓ | ✓ |
| 定时抓取（按工作流 cron） | — 原版 CronJob | ✓ |
| 原版后台任务（`BgJobType`） | — 原版 k8s Job | ✓ |

后端 API 进程保持无状态，可以多副本。

### 1.3 主密钥

环境变量 `SD_SECRETS_KEY`：32 字节随机数的 base64。讨论时叫 `STORAGE_SECRETS_KEY`，因为 Telegram Token 也要用它加密，所以改了这个名字。

- 算法：AES-256-GCM，随机 96 位 nonce。密文格式为 `v1:` + base64(nonce ‖ ciphertext ‖ tag)。
- 换密钥：同时设置 `SD_SECRETS_KEY_PREVIOUS` 后启动，worker 会把所有密文用新密钥重新加密一遍。
- 没有设置主密钥时，后端拒绝启动，并在日志里给出生成命令。k8s 模式下由 Helm 值 `sd_secrets_key` 生成 `sd-secrets` Secret，没填时 Helm 直接拒绝渲染。
- 接口只返回打码后的值：前 4 位 + `…` + 后 4 位，长度不足 12 时只显示 `••••`。

## 2. 多 S3 存储

### 2.1 数据模型 `sd_storage_backends`

| 字段 | 类型 | 说明 |
|---|---|---|
| `_id` | str | 不可变 ID。导入的存储沿用原名；新建的由显示名生成 slug，重名时加数字后缀。不能以 `cs-` 开头（原版 `StorageRef` 用这个前缀表示自定义存储） |
| `name` | str | 显示名 |
| `provider` | enum | `r2`、`s3`、`b2`、`minio`、`other`，只用于默认值和界面提示 |
| `endpointUrl` | str | 不含桶名的地址，比如 `https://<账户>.r2.cloudflarestorage.com/` |
| `bucket` | str | 桶名 |
| `prefix` | str | 桶内前缀，可为空，以 `/` 结尾 |
| `region` | str | 区域 |
| `accessEndpointUrl` | str? | 签名下载地址替换成的对外地址 |
| `accessAddressingStyle` | `virtual` / `path` | 同原版 |
| `accessKeyEnc`、`secretKeyEnc` | str | 加密后的密钥 |
| `role` | `pool` / `replica` | 主存储池或副本 |
| `status` | `active` / `readonly` / `disabled` | 管理员设定。`readonly`：不再写入新文件，照常做健康检测和回放。`disabled`：不再写入，也不做健康检测；回放时有核对过的副本就用副本，没有副本仍然用它签名，不会让历史快照打不开 |
| `health` | `ok` / `degraded` / `failed` / `unknown` | 健康检测结果，系统维护 |
| `quotaBytes` | int | 0 表示不限 |
| `priority` | int | 越大越优先，默认 0 |
| `weight` | int | 1–100，默认 10 |
| `usedBytes`、`objectCount` | int | 主文件用量（副本另算） |
| `replicaBytes` | int | 作为副本桶存了多少 |
| `healthLog` | list | 最近 20 次检测：时间、成功与否、耗时、错误 |
| `created`、`modified`、`createdBy` | | |

是否锁定（`locked`）不存库，每次按"有没有文件或副本引用它"现算。

**由注册表生成原版对象**：`S3Storage(endpoint_url = endpointUrl + bucket + "/" + prefix, endpoint_no_bucket_url = endpointUrl, …)`。原版 `StorageOps` 里查 `default_storages` 的地方全部改成查注册表（内存缓存 10 秒，修改时主动刷新）。原版的按组织自定义存储（`org.customStorages`）保持原样，仍不启用。

### 2.2 导入和兼容

- `sd_0001` 迁移：如果 `sd_storage_backends` 是空的，就把 `STORAGES_JSON` 里的存储全部导入。
  - `is_default_primary` 的存储 → `pool` + `active`；
  - `is_default_replica` 的存储 → `replica` + `active`；
  - 其他存储 → `pool` + `readonly`，管理员确认后再启用，避免新文件突然写到原来没在用的桶。
- 之后 `STORAGES_JSON` 只在注册表初始化之前作为后备。Helm 里改存储不会生效，以网页为准。导入的存储地址加入存储专用的 `storageEndpointAllowlist`（Webhook 不用它），初始用量按现有文件记录算出。
- 导入要么全部成功，要么一条不写：任何一个 Helm 存储无法原样导入（地址解析不了、桶名或密钥不合法、注册表还原出的 `S3Storage` 和原版不同、`s3_provider` 没有对应的提供商）都让迁移失败，报错里写存储名和原因，不带密钥和地址。改好 Helm 值再启动会从头重跑。
- 提供商按 Helm 的 `s3_provider`（没写时是 `Other`）选，保证爬虫 Secret 里的 `STORE_S3_PROVIDER` 和原来一字不差；所以 Helm 默认的本地 MinIO 导入后是 `other`。
- 一个存储既是默认主存储又是默认副本时，按 `pool` + `active` 导入并记警告，否则就没有桶能接新文件。
- 多个后端副本同时跑导入时，后到的一方把"已存在"当作已导入，不报错。
- Docker 模式第一次启动时，从环境变量 `SD_INIT_STORAGE_*` 导入一个初始存储。Compose 自带 MinIO 时会预先填好。也可以不填，第一次登录后在 Storage Management 里添加。
- 组织上的 `storage` 和 `storageReplicas` 字段保持不动，方便回滚到原版。新增可选字段 `sdStoragePolicy: {mode: "pool" | "pinned", storageId?: str}`，没有这个字段就等于 `pool`。

### 2.3 锁定规则

`locked = true` 时：

- 不能修改：`endpointUrl`、`bucket`、`prefix`。
- 可以修改：显示名、密钥、`accessEndpointUrl`、寻址方式、区域、配额、优先级、权重、状态、角色。
- 不能删除；必须先通过迁移把文件搬走，副本也清空，才能删除。

以下任一成立就算锁定：桶里有文件记录（含 QA 文件和已结束的 QA）、用量计数不为 0、有副本记录，或者有组织的 `storage` / `storageReplicas`（非自定义存储）指向它——去重索引和原版副本放在那里，却没有文件记录。所以 Helm 导入的默认桶在有组织用着它时一直是锁定的。

删除还另有几道检查，返回的原因各不相同：
- `storage_protected`：Helm 的默认主存储和默认副本，原版代码仍按名字用它们（删除组织文件、副本）。
- `storage_used_by_org`：有组织的 `storage` / `storageReplicas` 指向它。
- `storage_in_use`：锁定，或者还有 CrawlJob / ProfileJob 在用它。
- `storage_pinned_by_org`：有组织固定在这个桶上。
- 删除时先删记录、再删爬虫 Secret，这样记录一消失就不会再有新抓取选到它。

固定了组织的桶不能改成副本，也不能改成非 `active` 状态（`storage_pinned_by_org`）；组织只能固定到存储池桶上：固定到副本桶返回 `storage_not_pool`，固定到非 `active` 的桶返回 `storage_not_writable`。连接测试失败时，错误的 `detail` 是对象 `{code, result}`（`code` 为 `storage_test_failed`，`result` 是每一步的结果），不是字符串。只读的桶改回 `active` 时会重新做一次写入测试。

### 2.4 选桶

`select_primary(org, purpose)`，`purpose` 取 `crawl`、`upload`、`profile` 或 `small`（种子文件、缩略图）：

1. 组织是 `pinned` → 用指定的桶。这个桶不可写时：`crawl` 和 `upload` 报 `storage_unavailable`，`small` 回退到存储池。
2. 候选桶 = `role=pool` 且 `status=active` 且 `health≠failed`。
3. 有配额的桶：`usedBytes ≥ quotaBytes × 高水位`（默认 90%）就排除。`small` 用途放宽到 100%。
4. 取优先级最高、而且还有候选的那一组。
5. 组内按 `score = weight × remainingBytes` 加权随机。`remainingBytes = quotaBytes − usedBytes`；不限配额的桶按系统设置 `nominalUnlimitedBytes`（默认 1 TiB）计算。
6. 没有候选桶时：抓取留在队列里（原因 `no_storage_capacity`）；上传接口返回 400 `storage_full`。

随机数生成器可以注入，方便测试。一次抓取的所有 WACZ 都写进派发时选定的那个桶，抓取过程中不换桶；定时抓取把选定的桶记在抓取记录的 `sdStorage` 上，Operator 每次调和都用同一个。

例外：

- 用了浏览器配置文件的抓取必须写进配置文件所在的桶，因为爬虫从自己的桶里读配置文件（`--profile @<文件名>`）。那个桶不可写时报 `storage_unavailable`。
- 配置文件浏览器：基于已有配置文件时用它所在的桶；新建时按"优先用组织原来的 `storage`，否则剩余空间最多"确定性地选，保证启动和提交用同一个桶。
- 去重索引（k8s 独有，原地覆盖的工作文件）仍写在组织原来的 `storage` 桶里。
- 第 1 期还没有任务队列，没有可写的桶时抓取直接返回 400 `storage_full`；第 2 期起改为留在队列里。
- 进程启动后、注册表第一次加载成功之前（通常 2 秒以内），选桶返回 503 `storage_registry_not_ready`，不退回 Helm 存储；定时抓取遇到 503 不跳过，让 metacontroller 2 秒后再调和一次。API 的 `/healthzStartup` 也要等注册表第一次加载和第一次同步爬虫 Secret 都完成才返回 200。
- 同一个随机数总是选中同一个桶：候选桶按 id 排序后再加权。

### 2.5 用量

- 增减：文件入库和删除时调用 `registry.inc_used(storage_id, delta, objects)`。覆盖的文件类型：抓取 WACZ、上传、浏览器配置文件、种子文件、Collection 缩略图。用量不会减到 0 以下；记用量失败只写日志，不让已经成功的上传或删除报错。
- 浏览器配置文件重新提交到另一个桶时，用量从旧桶移到新桶；旧对象留在原桶不删（可能还有排队的抓取要读它），由 1B 的完整性清理处理。
- 重算：worker 每天对 `crawls.files`、`profiles.resource`、`file_uploads`、`collections` 里的文件按 `storage.name` 汇总一次，纠正偏差；也可以在页面上手动触发。
- 副本用量按 `sd_file_replicas` 汇总。

### 2.6 健康检测

- 每隔 `healthIntervalMinutes`（默认 5 分钟）对每个 `active` 或 `readonly` 的桶做一次：写 `prefix + ".sd-health/probe"`（16 字节）→ HEAD → 删除。`readonly` 的桶只做 HEAD 加 ListObjects（最多 1 个对象）。
- 连续 3 次失败 → `failed`；成功一次但有失败的历史 → `degraded`；连续 3 次成功 → `ok`。
- 变成 `failed` 时，清掉这个桶相关的签名地址缓存，之后的回放签名改用已核对过的副本（2.8 节）。

### 2.7 签名地址

- 原版的逻辑不变：按文件的 `storage.name` 找到桶。
- `presigned_urls` 新写入的记录多一个 `storage` 字段，方便按桶清缓存。
- 主桶是 `failed` 或 `disabled`，并且 `sd_file_replicas` 里有核对过的副本时，改用副本签名；没有副本时仍然用主桶签名。

### 2.8 副本

`sd_file_replicas`：`{_id, storageId(副本桶), sourceStorageId, filename, size, sha256, state: pending|copied|verified|failed, copiedAt, verifiedAt, error}`，唯一索引 `(filename, storageId)`。

- 系统设置 `replicaCount`：每个文件保留几份副本，`0` 表示不复制，`all` 表示每个副本桶各一份（等于原版行为）。默认值：导入时有副本桶就是 `all`，没有就是 `0`。
- 新文件入库后入队复制。复制方式：从源桶流式读出，分片上传到目标桶，边传边算 SHA-256，和文件记录里的 `hash` 一致才标成 `verified`。用 aiobotocore 实现，不再依赖 rclone。
- 接管原版副本：`sd_0002` 关掉原版的 `replicate-files-cron`，以免重复复制。存量文件做一次回填：目标桶里已有同名对象且大小一致的，直接记成 `copied`，等完整性校验时再升级成 `verified`。
- 删除文件时一并删除副本。原版的 `replica_deletion_delay_days` 照样生效。

### 2.9 存储迁移

`sd_storage_ops` 里的一条记录：`{type: "migrate", source, target, scope: {orgId?}, deleteSourceAfterDays (默认 7), cursor, counts{total, done, failed, bytes}, state, errors[]}`。

worker 逐个文件处理：

1. 流式复制到目标桶，边传边算 SHA-256，和 `hash` 不一致 → 这个文件标成失败，继续处理下一个。
2. 用带条件的更新改文件记录：`crawls.files.$[f].storage` 和 `profiles`、`file_uploads`、`collections` 里对应的文件，条件是 `filename` 相同且 `storage.name == source`。
3. 删除这个文件的签名地址缓存，调整两个桶的用量。
4. 源对象记入待删除名单，`deleteSourceAfterDays` 天后再删。

中断后从 `cursor` 继续；已经改过记录的文件自动跳过。可以暂停、取消。取消后已经搬完的文件留在目标桶。去重索引文件不迁移（见 2.4）。

### 2.10 完整性校验

`sd_file_checks`：`{filename, storageId, kind: quick|deep, ok, checkedAt, error}`，每个文件和桶的组合只保留最近一次结果。

- **快速**（HEAD 核对大小）：按 `quickCheckCron` 定期全量跑，默认每周一次。
- **深度**（下载并重算 SHA-256；如果是 WACZ，再检查能否作为 zip 打开、有没有 `datapackage.json` 和 `pages/`）：
  - 外部节点上传的新文件：`deepCheckNewUploads` 默认开；
  - 迁移和复制时边传边算，结果直接记录；
  - 也可以对某个桶手动全量跑，带速率上限设置。
- 失败的文件在 Storage Management 页面上列出来，并显示在 Telegram 实时状态消息里。

### 2.11 k8s 模式下爬虫用的存储 Secret

k8s 执行器派发抓取之前（立即运行、定时抓取、QA、配置文件浏览器），确保 crawlers 命名空间里有 `storage-<id>` Secret，而且内容和注册表一致（解密后写入）。某个桶写 Secret 失败只跳过它，下一轮再试。存储密钥一改，就更新 Secret；API 进程每 60 秒以内也会全部重写一遍。Helm 不再生成这些 Secret（`sd_legacy_storage_secrets: false`），只有换回原版镜像时才打开。

### 2.12 管理接口（只有超级管理员能用）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/sd/storages` | 列表，带用量、健康、`locked`，密钥打码 |
| POST | `/api/sd/storages` | 新建。保存前先做 SSRF 校验和一次读写测试，失败返回具体原因 |
| PATCH | `/api/sd/storages/{id}` | 修改，遵守锁定规则；密钥字段留空表示不改 |
| DELETE | `/api/sd/storages/{id}` | 只有不锁定的桶能删 |
| POST | `/api/sd/storages/test` | 用还没保存的参数测试连接 |
| POST | `/api/sd/storages/{id}/check-health` | 立即做一次健康检测 |
| POST | `/api/sd/storages/{id}/recalculate` | 重算用量 |
| POST | `/api/sd/storage-ops` | 发起迁移或校验 |
| GET | `/api/sd/storage-ops`、`/api/sd/storage-ops/{id}` | 进度 |
| POST | `/api/sd/storage-ops/{id}/pause`、`resume`、`cancel` | |
| GET | `/api/sd/storages/{id}/failed-checks` | 校验失败的文件 |
| PUT | `/api/orgs/{oid}/sd-storage-policy` | 超级管理员给组织指定桶或恢复存储池 |

## 3. 全局任务队列和调度

### 3.1 数据模型 `sd_crawl_tasks`

| 字段 | 说明 |
|---|---|
| `_id` | 任务 ID（UUID） |
| `crawlId` | 原版抓取记录 ID，**唯一索引**，也是幂等键：同一次抓取只会有一个任务 |
| `oid`、`cid`、`type` | `type` 取 `crawl` 或 `qa` |
| `priority` | int，默认 0，可在 Task Scheduler 页面调整 |
| `state` | `queued`、`assigned`、`running`、`pausing`、`paused`、`stopping`、`finishing`、`done`、`failed`、`canceled` |
| `waitReason` | 排队原因：`global_limit`、`org_limit`、`no_storage_capacity`、`no_executor`、`requirements_unmet`、`dispatch_paused` |
| `requirements` | `{browserWindows, needsProfile, dedupe, qa, proxy, regions[], nodeId?}`。`dedupe`、`qa`、`proxy` 只能交给 k8s 执行器 |
| `executor` | `k8s` 或 `agent` |
| `nodeId` | 外部节点 ID |
| `storageId` | 派发时选定的桶 |
| `lease` | `{id, nodeId, expiresAt, ackDeadline}` |
| `attempt`、`maxAttempts` | 第几次执行、最多几次 |
| `lastSeq` | 当前租约下已接受的最大回报序号 |
| `desired` | `{pause, stop, cancel}`：等待下发给节点的指令 |
| `queuedAt`、`assignedAt`、`startedAt`、`finishedAt`、`lastProgressAt`、`nextAttemptAt` | 时间 |
| `history` | 最近 50 次状态变化 |

### 3.2 入队

- **手动**：`run_now_internal` 改为写抓取记录（原版的 `add_new_crawl`，状态 `starting`）并写入任务（`queued`），不再直接创建 `CrawlJob`。
- **k8s 模式定时**：`CronJobOperator` 拦截到定时 Job 后，同样改为写抓取记录和任务。
- **Docker 模式定时**：worker 的定时器每 30 秒检查一次 `crawl_configs.schedule`（用 croniter 计算，时区与原版一致，按 UTC），到点就入队。用 `sd_locks` 里的 `(cid, 计划时间)` 记录防止重复入队。
- **QA**：也入队，只能交给 k8s 执行器。
- 重复的 `crawlId` 直接返回已有任务。

### 3.3 派发循环（worker，每 3 秒）

1. 处理租约：
   - 已派给节点、但过了 `ackDeadline`（30 秒）还没确认的 → 退回 `queued`；
   - 节点离线超过宽限期 `offlineGraceSeconds`（默认 300 秒）的 `running`、`pausing`、`stopping` 任务 → 当前租约作废，按 3.6 节重试或失败；
   - `paused` 的任务，节点离线超过 `pausedOfflineGraceSeconds`（默认 24 小时）→ 同样按重试处理。
2. 读取 `queued` 且 `nextAttemptAt` 已到的任务，按 `priority` 降序、`queuedAt` 升序排列。
3. 对每个任务依次检查：
   - 是否暂停了派发（`dispatchPaused`）；
   - 全局并发上限 `globalMaxConcurrent`（0 表示不限）；
   - 组织并发上限：原版的 `quotas.maxConcurrentCrawls`；
   - 选桶（2.4 节）；
   - 选执行器（3.4 节）。
4. 不能派发的任务写上 `waitReason`，并把抓取记录的状态设为对应的原版等待状态：组织满了 → `waiting_org_limit`，其他原因 → `waiting_capacity`。
5. 能派发的任务：
   - k8s 执行器：把 `queued` 原子改成 `running`，调用原版的 `create_crawl_job`（存储用选定的桶），之后由 Operator 照原样管理；
   - 节点执行器：原子改成 `assigned`，写入 `nodeId`、新的租约 ID、`ackDeadline`。

### 3.4 选执行器

系统设置 `executorPreference` 取下面四种之一：

- `prefer_nodes`（默认）：有合适的节点就用节点，否则用 k8s；
- `prefer_k8s`：先用 k8s，k8s 没有空位再用节点；
- `k8s_only`；
- `nodes_only`。

Docker 模式下只有节点执行器可选。

- **k8s 执行器可用**：模式是 k8s，`k8sExecutorEnabled` 打开，正在运行的 k8s 抓取数小于 `k8sMaxConcurrent`（0 表示不限）。
- **候选节点**：
  - 状态：在线、已启用、没有被吊销；
  - 标签：`requirements.regions` 为空，或者节点的 `region` 在其中；指定了 `nodeId` 时只能用那个节点；
  - 槽位：`slotsUsed < slotsTotal`；
  - 资源：空闲内存 ≥ `browserWindows × memPerBrowser`（系统设置），磁盘空闲 ≥ `minFreeDisk`（默认 10 GiB）。
- **节点打分**：`0.5 × 空闲槽位比例 + 0.3 × 空闲内存比例 + 0.2 × (1 − CPU 负载 / CPU 核数)`。分数最高的胜出；同分时选最近一次心跳更新的节点。

### 3.5 状态对应

| 任务状态 | 原版抓取记录的状态 |
|---|---|
| queued | `waiting_capacity` 或 `waiting_org_limit` |
| assigned | `starting` |
| running | `running`；节点上报的 `generate-wacz`、`uploading-wacz`、`pending-wait` 原样写入 |
| pausing / paused | `paused`；自动暂停（配额等）沿用原版的 `paused_*` |
| stopping / finishing | 维持当前状态，直到收尾完成 |
| done / failed / canceled | 由收尾逻辑写入原版的最终状态 |

不新增抓取状态值，原版前端可以直接显示。

### 3.6 重试、超时、停止

- **失败判定**：节点上报爬虫异常退出（非 0 退出码，并且不是暂停、停止或达到限制造成的），或者节点失联超过宽限期，都算这一次执行失败。
- **重试**：`attempt < maxAttempts`（默认 3）时退回 `queued`，`nextAttemptAt = 现在 + retryBackoffSeconds × 2^(attempt−1)`（默认 60 秒）。重试时整个抓取从头开始，同一条抓取记录下保留前几次已经核对过的 WACZ 和页面（回放时等于多了一次快照）。WACZ 文件名带执行序号，不会互相覆盖。
- **最终失败**：收尾逻辑写入 `failed`。
- **超时、大小上限、执行时长配额**：
  - 由主控按节点上报的数据判断，判断规则与原版 Operator 的 `is_crawl_stopping` 相同（抽到收尾模块里共用）；
  - 到限时设置 `desired.stop`，最终状态和原版一致。
- **用户停止、暂停、取消**：沿用原版接口。`crawls.py` 里的 `shutdown_crawl` 和 `pause_resume_crawl` 会先看任务的执行器：k8s 走原路径；节点则写入 `desired`，在下一次心跳回复里下发。
- **暂停超时**：原版的 `paused_expires_delta` 照样生效，到期后停止。

### 3.7 收尾逻辑抽取（`sd/crawl_lifecycle.py`）

从 `operator/crawls.py` 抽出这些与 k8s 无关的部分，Operator 改成调用它们，行为保持不变：

- `add_file_to_crawl`（文件入库、组织用量；新增注册表用量和副本入队）；
- 页面、日志入库；
- `is_crawl_stopping` 的判断规则；
- 执行时长累计（`increment_pod_exec_time` 里写库的部分）；
- `mark_finished`、`do_crawl_finished_tasks`、`inc_crawl_complete_stats`、`fail_crawl` 里写库、发 Webhook、自动加入 Collection 的部分。

节点执行器的接口调用同一套函数。验收标准：原版 k8s 集成测试全部通过。

### 3.8 管理接口（只有超级管理员能用）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/sd/tasks?state=&executor=&node=&oid=` | 队列列表，分页 |
| PATCH | `/api/sd/tasks/{id}` | `{priority}` |
| POST | `/api/sd/tasks/{id}/requeue` | 失败的任务立即重试（新的一次执行） |
| POST | `/api/sd/tasks/{id}/cancel` | 等同于原版的取消抓取 |
| GET/PUT | `/api/sd/scheduler` | `{dispatchPaused, globalMaxConcurrent}` 快速开关；其余调度参数在系统设置里 |

## 4. 外部爬虫节点

### 4.1 数据模型 `sd_nodes`

| 字段 | 说明 |
|---|---|
| `_id`、`name` | |
| `labels` | `{region: str, ...}`，自由键值，调度时用 `region` |
| `enabled` | 停用后不再派新任务，已在跑的任务跑完 |
| `slotsTotal` | 最多同时跑几个抓取，默认 1 |
| `tokenHash`、`tokenPrefix` | 令牌的 SHA-256 和前 8 位（用于显示） |
| `registration` | `{codeHash, expiresAt, usedAt}` |
| `revokedAt` | |
| `lastSeen`、`lastIp` | |
| `reported` | `{cpuCount, load1, memTotal, memAvailable, diskTotal, diskFree, slotsUsed, agentVersion, dockerVersion, crawlerImages[]}` |
| `created`、`createdBy` | |

在线判断：`lastSeen` 在 `offlineAfterSeconds`（默认 45 秒）之内。状态从离线变在线、从在线变离线时，记一条审计日志。

### 4.2 令牌

- 注册码：`sdr_` + 128 位随机数（base64url）。只在创建时显示一次，24 小时有效，只能用一次，库里只存 SHA-256。
- 节点令牌：`sdn_` + 256 位随机数。注册成功时只返回一次，节点存在本地 `/data/node-token`（权限 0600），库里只存 SHA-256。验证时按哈希查找。
- **轮换**：管理员点"轮换"会生成新的注册码。节点用新注册码完成注册后，旧令牌立即失效。
- **吊销**：所有请求立即返回 401；这个节点上的任务按失联处理（3.3 节）。
- 节点令牌只能访问 `/api/agent/*`，对其他接口一律 401。
- 主控地址必须是 HTTPS。只有设置了 `SD_AGENT_ALLOW_INSECURE=1` 才允许 HTTP，仅用于同机本地节点和测试。

### 4.3 节点接口 `/api/agent/*`

所有回报都带 `taskId`、`leaseId`、`seq`：

- 租约号和当前租约不一致 → 409 `lease_revoked`，节点必须中止这个任务；
- `seq ≤ lastSeq` → 200 `{duplicate: true}`，不处理。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/register` | `{code, agentInfo}` → `{nodeId, token}`（不需要令牌） |
| POST | `/heartbeat` | 上报资源和正在运行的任务 → 回复 `{assign: [任务说明], commands: {taskId: pause|resume|stop|cancel}, revoke: [taskId], settings: {heartbeatSeconds, ...}}` |
| POST | `/tasks/{id}/ack` | 确认接单，租约开始，任务变成 `running` |
| POST | `/tasks/{id}/progress` | `{state, stats{found, done, failed, size}, execSeconds, pages[], logs[]}`；页面按爬虫给的页面 ID 写入，天然幂等 |
| POST | `/tasks/{id}/uploads` | 申请上传会话 `{key, multipart: bool}` |
| POST | `/tasks/{id}/uploads/{sid}/parts` | 申请某几个分片的签名地址 |
| POST | `/tasks/{id}/uploads/{sid}/complete` | `{parts: [{n, etag}]}`，由主控调用 CompleteMultipartUpload |
| POST | `/tasks/{id}/files` | 爬虫报告"文件完成" `{key, size, hash}` → 主控核对后入库 |
| POST | `/tasks/{id}/downloads` | 申请浏览器配置文件的一次性下载地址（只有任务指定的那个文件） |
| POST | `/tasks/{id}/finished` | `{exitCode, reason, finalStats}` → 进入收尾 |

**任务说明**的内容：

- `taskId`、`leaseId`、`crawlId`；
- `crawlerImage`（来自原版爬虫频道）；
- `crawlConfig`：原版 ConfigMap 里的 `crawl-config.json`，由同一段代码生成；
- `args`：结构化参数，比如 `{workers, sizeLimit, timeLimit, maxPageLimit, …}`，与原版 `CRAWL_ARGS` 一一对应，节点按自己的白名单拼成命令行；
- `env`：`STORE_PATH`、`STORE_FILENAME`、`WARC_PREFIX`、`STORE_USER`、`CRAWL_ID`；
- `profileKey`（可选）；
- `limits`：`{cpu, memory}`。

### 4.4 上传会话 `sd_upload_sessions`

`{_id, taskId, leaseId, storageId, key, multipart, uploadId?, maxBytes, state: open|completed|verified|rejected|aborted, createdAt, expiresAt, parts[]}`

申请会话时主控检查：

1. 租约有效。
2. 对象键必须匹配 `^{oid}/[A-Za-z0-9._@-]+\.(wacz|json|yaml)$`，而且文件名必须符合主控下发的 `STORE_FILENAME` 模板，不能带 `..`，也不能是绝对路径。
3. 目标桶里还没有这个对象（HEAD 一下），同一个键只能开一个会话。
4. `maxBytes`：取工作流的 `maxCrawlSize`，没设就用全局上限 `maxUploadBytes`（默认 50 GiB）。

签名地址 15 分钟过期，可以重新申请。会话 24 小时内没完成就自动 Abort。

**核对**（`/files`）：

- HEAD 一下对象，必须存在，并且大小和上报的一致；
- 上报的 `hash` 是 64 位小写十六进制；
- 通过 → 调用收尾逻辑的 `add_file_to_crawl`，然后安排深度校验（2.10 节）；
- 不通过 → 拒绝，记审计日志，任务里记一条错误日志。

能挡住的：节点声称上传了但实际没传、大小不对、写到别的路径、覆盖别人的文件、用作废的租约回报。挡不住的：可信节点自己产出的内容是否真实。这也是节点默认只允许超级管理员接入的原因。

### 4.5 Agent

`agent/` 目录，Python 3.12，asyncio + httpx + aiohttp（网关服务端）+ redis + docker SDK（经过 socket proxy）。

**Compose 服务**（`agent/docker-compose.yml`）：

- `agent`：数据卷 `/data`（令牌、任务状态、抓取数据）。
- `redis`：每个槽位用一个 DB 编号（0–15）。
- `socket-proxy`：tecnativa/docker-socket-proxy，只开放 `CONTAINERS`、`IMAGES`、`NETWORKS`、`POST`，其余都关。
- 网络：`sd-control`（agent、redis、socket-proxy）和 `sd-crawl`（爬虫容器、agent 网关）。

**配置**（`.env`）：`SD_MAIN_URL`、`SD_REGISTRATION_CODE`（只在第一次用）、`SD_IMAGE_ALLOWLIST`（默认 `docker.io/webrecorder/browsertrix-crawler:*`）、`SD_SLOTS`、`SD_REGION`。

**跑一个任务**：

1. 心跳拿到任务 → 校验镜像在白名单里、参数在白名单里，不合格就上报失败并拒单 → `ack`。
2. 为任务生成一对随机的网关密钥（access key / secret key）。
3. 启动爬虫容器：
   - 网络 `sd-crawl`，`no-new-privileges`，CPU 和内存按 `limits` 限制，不挂载宿主机路径，只挂这个任务的数据卷；
   - 命令：`crawl --config … --redisStoreUrl redis://redis:6379/<db> …`；
   - 存储地址指向网关：`STORE_ENDPOINT_URL=http://agent:9000/sd/`，`STORE_ACCESS_KEY` 和 `STORE_SECRET_KEY` 用上一步的那对密钥；
   - `WEBHOOK_URL=http://agent:9000/_hook/<任务令牌>`。
4. 中转循环每 5 秒一次：从 Redis 读页面、错误、行为日志、状态和统计（和原版 Operator 读的键一样）→ `progress`。
5. **上传网关**：
   - 用 SigV4 验证请求确实来自这个任务的爬虫；
   - PutObject 或 CreateMultipartUpload → 申请会话；
   - UploadPart → 申请这个分片的签名地址，把请求体原样流式 PUT 到 S3，ETag 转回给爬虫；
   - CompleteMultipartUpload → 调主控的 `complete`；
   - GetObject 只允许任务指定的配置文件，走 `downloads`；
   - 其他 S3 操作一律返回 403。
6. 爬虫通过 webhook 报告文件完成 → 网关调 `/files`。
7. 指令处理：
   - 暂停：给 Redis 设暂停标记（和原版 Operator 用的键一样），爬虫停下后保留数据卷和 Redis DB；
   - 继续：用相同参数重新启动容器；
   - 停止：设停止标记，爬虫自己收尾上传；
   - 取消：直接删容器，并清理数据。
8. 容器退出 → 最后中转一次 → `finished` → 清理这个任务的数据卷和 Redis DB。
9. Agent 重启后：读 `/data/tasks/*.json`，按容器标签找回还在跑的爬虫，接着中转；找不到的上报失败。

**局域网隔离**：提供 `agent/scripts/firewall.sh`，在宿主机的 `DOCKER-USER` 链加规则，禁止 `sd-crawl` 网段访问私有地址段、链路本地地址和云元数据地址（网关地址除外）。需要宿主机 root 权限，属于可选步骤，文档里写明。

### 4.6 管理接口（只有超级管理员能用）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/sd/nodes` | 列表，含在线状态、资源和正在跑的任务 |
| POST | `/api/sd/nodes` | 新建 → 返回注册码和 Compose 片段（只显示一次） |
| PATCH | `/api/sd/nodes/{id}` | 名称、标签、槽位、是否启用 |
| POST | `/api/sd/nodes/{id}/rotate` | 生成新注册码 |
| POST | `/api/sd/nodes/{id}/revoke` | 吊销 |
| DELETE | `/api/sd/nodes/{id}` | 只有已吊销、并且没有任务的节点能删 |

## 5. Docker 模式主控

### 5.1 Compose

位于 `deploy/docker/`：`docker-compose.yml`、`.env.example`、`README.md`、`scripts/gen-env.sh`（生成各种随机密钥）。

| 服务 | 镜像 | 说明 |
|---|---|---|
| `migrate` | 后端镜像 | 一次性运行，先跑原版迁移、再跑 `sd_` 迁移，之后退出 |
| `backend` | 后端镜像 | `DEPLOY_MODE=docker`，uvicorn，依赖 `migrate` 成功完成 |
| `worker` | 后端镜像 | `main_worker.py` |
| `frontend` | 前端镜像 | nginx 模板新增 Docker 版本：`resolver 127.0.0.11`，去掉 `/watch` 和 `/browser` 的 k8s 地址 |
| `mongo` | mongo（与 chart 版本一致） | `--wiredTigerCacheSizeGB 0.5` |
| `minio` | 可选（profile `minio`） | 自带存储，初始化时建好桶 |
| `caddy` | 可选（profile `https`） | 自动申请 HTTPS 证书，反向代理到 frontend |
| `agent`、`agent-redis`、`agent-socket-proxy` | 可选（profile `local-node`） | 本机节点；走内部网络，设置 `SD_AGENT_ALLOW_INSECURE=1` |

- 超级管理员和默认组织，沿用原版的环境变量 `SUPERUSER_EMAIL` / `SUPERUSER_PASSWORD` / `DEFAULT_ORG`。
- 邮件可选，填了 SMTP 环境变量才发。
- 内存上限（`mem_limit`）：backend 512M、worker 512M、mongo 1G、frontend 64M、minio 384M。主控合计不超过 2.5G。

### 5.2 去掉对 k8s 的依赖

- 新增 `sd/docker_crawl_manager.py`，实现原版 `CrawlManager` 里所有被调用的方法：
  - 抓取相关 → 任务队列；
  - `run_*_job` → 在 `jobs` 集合写入原版格式的任务记录，再放进 `sd_worker_jobs` 队列，由 worker 在进程里调用重构后的 `main_bg` 处理函数；
  - 定时类任务（`ensure_*_cron_job_exists`、`create_scheduled_deletion_job`）→ 写进 `sd_worker_schedules`，由 worker 按时执行；
  - 浏览器配置文件、QA 相关的方法 → 返回 `feature_unavailable_in_deploy_mode`。
- `main.py` 按 `DEPLOY_MODE` 选择 `CrawlManager` 或 `DockerCrawlManager`。Docker 模式不调用 `config.load_incluster_config()`，Operator 也不启动。
- 原版副本复制用的 rclone Job，在两种模式下都由 2.8 节的复制器取代。

### 5.3 从 k8s 版搬到 Docker 版

`deploy/docker/scripts/import-from-k8s.sh`：

1. 在 k8s 的 Mongo 里运行 `mongodump`，导出成归档文件；
2. 对象存储如果是集群内的 MinIO，就用 `mc mirror` 复制到新存储；外部 S3 不用动；
3. 导入到 Compose 的 Mongo；
4. 启动，`migrate` 自动跑 `sd_` 迁移；
5. 核对抽样文件能否回放。

用现有的测试实例演练一遍。

## 6. 超级管理员后台

- 路由：`/admin/storage`、`/admin/nodes`、`/admin/scheduler`、`/admin/branding`、`/admin/settings`、`/admin/telegram`。在原来的 `/admin` 顶部加标签导航。
- 代码放在 `frontend/src/pages/admin/sd-*.ts`、`frontend/src/features/sd/`，用原版的 Shoelace 组件、`btrix-*` 组件和 API 控制器。
- 所有文字用 `msg()` 包起来，同时补上 `zh-Hans` 翻译。

| 页面 | 内容 |
|---|---|
| Storage Management | 桶列表（提供方、角色、状态和健康、用量与配额进度条、优先级、权重、对象数、锁定标记）；新建和编辑对话框（锁定字段置灰，密钥字段只写不读）；测试连接；启用、只读、停用；删除；迁移（选目标桶和范围）；快速和深度校验；重算用量；任务进度；校验失败列表 |
| Crawler Nodes | 节点列表（标签、在线状态、最近心跳、CPU、内存、磁盘、槽位、版本、正在跑的任务）；新建后显示一次注册码和 Compose 片段（带复制按钮）；编辑；轮换；吊销；删除 |
| Task Scheduler | 队列表（任务、组织、工作流、状态、排队原因、执行器和节点、优先级、第几次、排了多久）；改优先级、取消、立即重试；暂停派发开关；全局并发上限 |
| Branding | 见 7.1 |
| System Settings | 见 7.2 |
| Telegram | 见第 10 节 |

## 7. 品牌和系统设置

都存在 `sd_settings`，一个文档对应一组设置（`_id`：`branding`、`system`、`telegram`），读取有 10 秒缓存，改完不用重启。每次修改记一条审计日志。

### 7.1 品牌

| 字段 | 说明 |
|---|---|
| `siteName` | 默认 "Star Dream Archive"，界面上原来写 "Browsertrix" 的地方都改用它 |
| `titleTemplate` | 默认 `{page} - {siteName}` |
| `description` | 用于 meta description 和 og:description |
| `favicon` | ico、png 或 svg，≤ 256 KB |
| `logo`、`logoDark` | png、svg 或 webp，≤ 512 KB |
| `homepage` | `portal`（默认）或 `login` |
| `portalFeaturedCollections` | 精选 Collection 的 ID 列表，必须是公开的 |
| `portalIntro` | 门户首页的简介文字，纯文本，可以换行 |
| `footerText` | 页脚附加文字 |
| `sourceCodeUrl` | 源代码链接，不能为空，默认 `https://github.com/xmlans/star-dream-archive`。这是 AGPL 第 13 条对网络服务的要求 |
| `displayFont` | 英文展示字体文件（woff2、otf 或 ttf，≤ 1 MB），可为空。见 7.3 节 |

- **图片**：存在 `sd_settings_files`，二进制保存，由 `/api/sd/branding/{kind}` 输出，带 `Cache-Control` 和内容哈希做版本号。SVG 只按图片输出（`Content-Type: image/svg+xml`，`Content-Security-Policy: default-src 'none'`），并且只在 `<img>` 里使用，不内联到页面里。
- **首页 HTML**：前端 nginx 把 `/`、`/index.html` 和前端路由的回退页交给后端 `/api/sd/index.html`。后端读取构建好的 `index.html`，替换掉 title、description、og/twitter 的 meta 标签和 favicon 链接，然后返回（缓存 10 秒）。后端不可用时，nginx 回退到原始的 `index.html`。
- **页脚**：源代码链接（AGPL 要求，后台不能关）、Telegram 频道和“© 当前年份 Star Dream”。2026-12-21 按用户要求去掉 Browsertrix 致谢和版本号，LICENSE 和 NOTICE 不变。

### 7.2 系统设置

| 分组 | 字段（默认值） |
|---|---|
| 抓取默认资源 | `defaultBrowserWindows` (2)、`agentCpuPerBrowser` (0.5)、`agentMemPerBrowser` (1 GiB)、`minFreeDisk` (10 GiB)、`k8sCrawlerCpu` / `k8sCrawlerMemory`（为空则用 Helm 值） |
| 存储策略 | `highWatermarkPercent` (90)、`nominalUnlimitedBytes` (1 TiB)、`replicaCount`（见 2.8）、`healthIntervalMinutes` (5)、`quickCheckCron` (`0 3 * * 0`)、`deepCheckNewUploads` (true)、`deepCheckMaxMBps` (20)、`deleteSourceAfterDays` (7)、`maxUploadBytes` (50 GiB) |
| 调度策略 | `globalMaxConcurrent` (0)、`executorPreference` (`prefer_nodes`)、`k8sExecutorEnabled` (true)、`k8sMaxConcurrent` (0)、`leaseSeconds` (60)、`heartbeatSeconds` (15)、`offlineAfterSeconds` (45)、`offlineGraceSeconds` (300)、`pausedOfflineGraceSeconds` (86400)、`maxAttempts` (3)、`retryBackoffSeconds` (60) |
| 安全 | `storageEndpointAllowlist`（只用于存储检查；`sd_0001` 写入）、`privateEndpointAllowlist`（主机名或 CIDR 列表，默认空；Docker 模式自带 MinIO 时预填 `minio`）、`requireHttpsForAgents` (true) |

`k8sCrawlerCpu` 和 `k8sCrawlerMemory` 在 Operator 生成爬虫 Pod 参数时覆盖 Helm 的默认值。

### 7.3 主题和字体

**浅粉色主题**：改的是前端的主题变量（`frontend/src/theme.stylesheet.css` 里的 Shoelace 变量和 Tailwind 配置），所有页面一起生效，包括访客门户和后台。回放区域显示被归档网页本来的样子，不受影响。

| 用途 | 颜色 | 对比度 |
|---|---|---|
| 页面背景 | `#FFF5F9`（浅粉） | — |
| 卡片、面板、表格、输入框 | `#FFFFFF` | — |
| 正文、次要文字 | 沿用原版中性灰阶（接近黑色） | 正文在页面背景上 ≥ 15:1 |
| 主色色阶 | 500 `#C8336F`（链接文字）、600 `#B92D66`（按钮底色），完整色阶见第 0 期计划 | 链接 4.7:1；按钮白字 5.8:1 |
| 浅色强调：悬停、标签底色、选中行 | `#FCE4EE` | — |
| 边框 | `#F6D6E3` | — |
| 成功、警告、错误 | 沿用原版的语义色 | — |

**英文展示字体**：

- 字体是 Energetic Script Limited（Studio Dot by dot，设计师 Sjoerd Kulsdom）。
- 只用在网站名称、页面大标题、访客门户首页标语上；正文、表格、网址、日期、数字、代码都用原版字体。
- 这个字体缺少 `- / : ( ) ? @ ! " ' & % [ ] _` 等符号，缺的字符自动用原版字体显示。
- 字体文件由管理员在 Branding 页面上传（`displayFont`），存在 `sd_settings_files`，以 `@font-face` 的形式提供（`font-display: swap`）。没上传时标题用原版字体。
- 字体文件不放进代码仓库。原因有两个：一是授权不明，文件里没有授权信息，名字里的"Limited"通常表示精简版；二是仓库以 AGPL 公开，放进去等于把字体一起发布。网站对外提供这个字体之前，需要部署者自己确认有网页使用授权。

## 8. 访客门户

### 8.1 公开快照索引 `sd_public_captures`

| 字段 | 说明 |
|---|---|
| `_id` | `{crawlId}:{pageId}` |
| `url`、`urlKey`、`host` | `urlKey` 是规范化后的网址：协议统一、主机名转小写、去掉 `www.` 和默认端口、去掉 `#`，查询参数保留原顺序 |
| `ts` | 抓取时间 |
| `title`、`status`、`mime` | 来自 `pages` |
| `crawlId`、`oid` | |
| `collIds` | 包含这个归档项的**公开** Collection |

索引：`(urlKey, ts)`、`(host, ts)`、`title` 文本索引、`crawlId`、`collIds`。

**维护**（worker）：

- 触发重建一个 Collection 的索引：
  - Collection 的访问级别变化（`colls.py` 里修改 access 的地方）；
  - Collection 增删归档项；
  - Collection 删除；
  - 归档项删除；
  - 页面重新导入。
- 每晚做一次全量对账，作为兜底。
- 只要 `collIds` 变空，就删除这条记录。

结构保证：私有和"仅链接可见"的内容不会出现在这张表里。

### 8.2 页面

| 路由 | 内容 |
|---|---|
| `/`（`homepage=portal` 时） | 搜索框（网址或关键词，自动识别）、门户简介、精选 Collection、最近更新的公开 Collection |
| `/search?url=…&prefix=0/1` | 按网址查快照：按年份分组 → 月历视图，每个快照显示时间、所属 Collection、网盘下载链接；点开进入公开 Collection 的回放页，并定位到这个网址和时间。`prefix=1` 时查这个网址下的所有子页面 |
| `/search?q=…` | 按标题和关键词搜索，每页 20 条 |
| `/collections` | 跨组织的公开 Collection 总目录，可搜索名称、按组织筛选、按更新时间或名称排序 |

- 访客没有登录也能访问，右上角保留"登录"按钮。
- `homepage=login` 时，`/` 和原版行为一样；门户页面仍然可以从 `/search`、`/collections` 访问。

### 8.3 公开接口（不需要登录）

- `GET /api/sd/public/captures?url=&prefix=&year=`
- `GET /api/sd/public/search?q=&page=`
- `GET /api/sd/public/collections?q=&org=&sort=&page=`
- `GET /api/sd/public/portal`：简介、精选、最近更新

**限速**：按 IP，每分钟 60 次，超出返回 429。用进程内的令牌桶实现；多个后端副本时上限会按副本数放大，这一点在文档里注明。

## 9. 网盘下载

- `crawls` 集合新增可选字段 `externalLinks: [{id, label, url, code?, note?}]`，最多 10 条。
  - `label`：1–40 字符；
  - `url`：只接受 http 和 https，≤ 2048 字符；
  - `code`：提取码，≤ 32 字符；
  - `note`：≤ 200 字符。
- **编辑**：在原版的修改归档项接口（`UpdateCrawl` 模型）加上这个字段，权限沿用原版：抓取员和所有者。前端的"编辑归档信息"对话框里加一段"网盘下载"。
- **显示位置**：
  - 归档项详情页，放在"下载"按钮旁边；
  - 公开 Collection 页面新增"下载"区，列出有网盘链接的归档项；
  - 访客门户的快照结果。
- **公开接口**：只在归档项属于某个公开 Collection 时才返回这些链接。
- **展示方式**：链接加 `rel="noopener noreferrer nofollow"` 和 `target="_blank"`；提取码旁边有复制按钮。

## 10. Telegram 统计监控机器人

### 10.1 设置（`sd_settings` 里的 `telegram`）

| 字段 | 说明 |
|---|---|
| `enabled` | |
| `botTokenEnc` | 加密保存，接口只返回打码的值 |
| `apiBaseUrl` | 默认 `https://api.telegram.org`，可改成自建的 Bot API 服务器 |
| `proxyUrl` | `http://`、`https://` 或 `socks5://`，可为空 |
| `channelChatId` | `-100…` 或 `@频道名` |
| `language` | `zh`（默认）或 `en` |
| `status` | `{enabled, intervalMinutes: 5, pin: true}`，消息 ID 由系统维护 |
| `publishCompleted` | `off`、`public_only`（默认）、`all` |
| `report` | `{schedule: off|daily|weekly, time: "09:00", weekday: 1, timezone: "Asia/Shanghai"}` |
| `commands` | `{enabled, allowedChatIds[], allowedUserIds[]}`，两个列表都为空时不响应任何命令 |

页面上有"发送测试消息"按钮。保存前校验地址格式。`apiBaseUrl` 和 `proxyUrl` 只有超级管理员能改，所以不做内网地址限制。

### 10.2 发件箱 `sd_tg_outbox`

`{_id, dedupeKey(唯一), method, payload, state: pending|sent|failed, attempts, nextTryAt, lastError, created, sentAt}`

- worker 按顺序发送，同一个 chat 每秒最多 1 条。
- 收到 429 时按 `retry_after` 等待。
- 其他错误按指数退避重试，最多 8 次，之后标成 `failed`，可以在页面上手动重发。

### 10.3 四个功能

1. **实时状态消息**：每隔 `intervalMinutes` 生成一次内容：
   - 正在进行的备份：名称、组织、执行器或节点、已抓页面数和发现数、大小、已运行多久；
   - 排队数以及主要排队原因；
   - 节点在线数和总数，离线节点的名称；
   - 各个桶的用量和配额百分比、健康状态，校验失败数；
   - 总归档数、总页面数、总存储量、更新时间。

   内容没变就不发。有消息 ID 时用 `editMessageText` 更新；消息被删了，就发一条新的，并在 `pin=true` 时置顶。用 HTML 格式，所有变量都做转义。
2. **推送已完成的备份**：
   - 触发：一个归档项完成时，或者它所属的 Collection 变成公开时，按 `publishCompleted` 判断要不要推。
   - 内容：标题、种子网址、页面数、大小、完成时间、回放链接、网盘下载链接。`public_only` 时只推公开 Collection 里的归档项，链接指向公开回放页；`all` 时没公开的归档项链接到后台的归档项页面（需要登录才能看）。
   - 去重键 `done:{crawlId}`，每个归档项只推一次。
3. **定时统计报告**：
   - 每天由 worker 写一份统计快照 `sd_stats_daily`：`{date, totals{items, pages, bytes}, perStorage{id: usedBytes}, crawls{succeeded, failed}}`。
   - 报告内容：归档总数、总页面数、总存储量，各个桶的用量、增长和配额，本期备份成功和失败的次数，节点情况。增长按和上一期快照的差值计算。
4. **命令查询**：
   - worker 用 `getUpdates` 长轮询（超时 30 秒，offset 保存在设置里），所以不需要开入站端口。
   - 命令：`/stats`、`/queue`、`/nodes`、`/storage`、`/help`。
   - 只回应白名单里的群和用户，其他请求一律忽略，不回复。

## 11. 安全

| 威胁 | 措施 |
|---|---|
| S3 密钥泄露 | 用 AES-GCM 加密存储；接口只返回打码的值；日志里过滤 `secret`、`token`、`key` 字段；节点永远拿不到密钥 |
| 节点越权 | 令牌只能访问 `/api/agent/*`，只能操作自己的任务；租约号和序号校验；对象键白名单；同一个键只能开一个会话；上传后核对 |
| 节点拿到 k8s 权限 | 节点只连主控的 HTTPS 接口，不连集群里的任何服务；k8s 的 RBAC 不动 |
| 任意命令执行 | 主控只下发结构化参数；节点端有镜像和参数两份白名单；爬虫容器加 `no-new-privileges`、不挂载宿主机路径；docker-socket-proxy 收紧可用接口 |
| SSRF | `sd/ssrf.py`：解析域名，拒绝回环、私有、链路本地、组播、云元数据地址（169.254.169.254、fd00:ec2::254），除非在白名单里。用在存储连接测试、健康检测，以及原版的事件 Webhook 地址上。白名单分两份：Webhook 只用环境变量 `SD_SSRF_ALLOWLIST` + 系统设置里的 `privateEndpointAllowlist`；存储检查（连接测试、创建、修改、健康检测）在此之外再加存储专用的 `storageEndpointAllowlist`，`sd_0001` 导入的存储主机写在这一份里，否则组织所有者能把 Webhook 指向内部 MinIO。Webhook 连接时用只接受公网地址的 aiohttp 解析器，并且不再跟随跳转（3xx 记为失败）。S3 地址在保存时和每次探测前检查；`accessEndpointUrl` 是绝对地址时同样检查（创建、修改、测试；以 `/` 开头的路径不查）。aiobotocore 没有解析钩子，DNS 重绑定的剩余风险留着，只由“只有超级管理员能配置存储地址”这一条兜底 |
| 测试接口转发已存密钥 | `POST /sd/storages/test` 带 `storageId` 且不带密钥时，会把已存的密钥发到管理员填写的地址。这在超级管理员的信任范围内，作为已接受的风险记录；接口只对超级管理员开放，操作写审计 |
| 越权访问管理接口 | `/api/sd/*` 除了 public 接口，都要求超级管理员；网盘链接沿用原版归档项权限 |
| 公开内容泄露 | 门户只查 `sd_public_captures`；Telegram 默认只推公开内容 |
| 审计 | `sd_audit_log`：记录存储、节点、设置、任务优先级的修改，节点上线和下线，上传核对失败；后台没有关闭审计的开关 |

原版的权限控制和 k8s NetworkPolicy 保持不变。

## 12. 数据库迁移、备份、回滚

- Star Dream 的迁移放在 `backend/btrixcloud/sd/migrations/sd_XXXX_*.py`，版本记在单独的 `sd_version` 集合里。原版的 `version` 集合用不带条件的 `find_one()` 读版本，不能往里加别的文档。
- 运行顺序：原版迁移 → Star Dream 迁移，都在 `main_migrations.py` 里（k8s 是 init container，Docker 是 `migrate` 服务）。
- 计划中的迁移：
  - `sd_0001`（第 1 期）：导入存储，写入默认设置，把导入的存储地址（以及绝对的 `accessEndpointUrl` 主机）写进存储专用白名单，算初始用量；
  - `sd_0002`（第 1 期）：关闭原版的副本复制定时任务，回填副本记录；
  - `sd_0003`（第 2 期）：给正在运行和排队中的抓取补建任务记录（只在 k8s 模式下补 `executor=k8s` 的 `running` 记录）；
  - `sd_0004`（第 6 期）：建立公开快照索引（交给 worker 在后台做）；
- sd 用到的索引（包括原版集合上按 `storage.name` 查引用的索引）不放在迁移里，每次启动由 `create_sd_indexes` 建：原版迁移之后会删掉所有集合的索引。
  - 其余按期追加。
- 所有迁移都只新增，不改原有字段的含义，可以重复运行。
- **备份**：`scripts/sd-backup.sh`，k8s 和 Docker 两种写法，内容是 `mongodump --archive --gzip` 加上设置导出（不含主密钥），并在输出里提醒单独保管 `SD_SECRETS_KEY`。对象存储不在这个脚本的范围里，建议用副本桶或者服务商自己的版本控制。
- **恢复**：`scripts/sd-restore.sh`。
- **回滚**：恢复升级前的备份，再换回原版镜像。没恢复备份就直接换回原版也要做下面几件事，否则不是起不来就是文件打不开：
  1. **先删后端建的 Secret**：在爬虫命名空间里删除带标签 `btrix.org=` 的 `storage-*` Secret（Star Dream 后端按注册表创建的）。然后设 `sd_legacy_storage_secrets: true`，再 `helm upgrade` 或 `helm rollback`。不删的话 Helm 3 会报 “exists and cannot be imported”。
  2. **把注册表里的每个桶补回 Helm 的 `storages`**：`name` 用注册表 id，密钥用当前密钥。原版代码遇到不认识的桶名（例如 `sd-pool-b`）会抛 KeyError，整个抓取或合集的 replay.json 返回 500，这些条目也删不掉。
  3. Helm 里的密钥只在导入那一刻是准确的；之后在后台换过的密钥要手工同步。
- **升级时机**：从原版升级要在空闲时做。Helm 会先删掉 `storage-*` Secret，新后端启动后才重建它们，这段时间里正在跑的抓取会读不到存储密钥。
- **升级步骤**（写进文档）：备份 → 拉新镜像 → 迁移自动运行 → 检查 Storage Management 和 Task Scheduler。

## 13. 测试

| 层级 | 内容 | 在哪跑 |
|---|---|---|
| 后端单元测试 | 加解密和换密钥、选桶算法（固定随机数）、锁定规则、SSRF 校验、租约和序号、状态对应、对象键校验、网址规范化、Telegram 消息生成和转义、cron 计算 | 本机 pytest，Mongo 用 Docker 里的临时实例 |
| 后端集成测试（Docker 模式） | Compose：主控 + 3 个 MinIO 桶 + 本地节点 + 本地测试网站容器。完整走一遍：抓取 → 上传 → 核对 → 回放 → 迁移 → 校验 → 节点断线后重试 → 暂停、继续、停止 → 门户搜索 → 网盘链接 | 本机 Docker Desktop |
| 后端集成测试（k8s 模式） | 原版 `backend/test` 整套作为回归测试，再加上 k8s 执行器 + 外部节点混合调度 | 本机 k3d + helm |
| Agent | 网关的 SigV4 验证、白名单、断点恢复（用假主控和假 S3 做单元测试）；对真实爬虫镜像跑集成测试 | 本机 |
| 前端 | 新组件用 web-test-runner；页面冒烟检查用浏览器 | 本机 |
| 真实云存储（可选） | R2 / B2 / S3 的读写、签名、分片上传兼容性测试 | 你把测试桶的密钥写进本地 `.env.cloudtest`（不入库）后运行 |

## 14. 不在这次范围里

- Docker 模式下的浏览器配置文件交互创建、QA 分析、爬虫代理、实时观看。
- 跨节点断点续抓（需要把爬虫状态存到 S3，以后再做）。
- 访客提交网址存档。
- 全文搜索。
- 原版的按组织自定义存储（保持关闭）。
- 逐条的故障事件推送到 Telegram（实时状态消息里已经包含故障信息）。

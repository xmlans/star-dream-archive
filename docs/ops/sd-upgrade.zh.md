# Star Dream 升级与回滚

[English](sd-upgrade.en.md)

## 准备

- 记录当前应用镜像摘要、Helm values 或 Compose 配置、上游 `version` 和独立的 `sd_version`。先在隔离环境验证目标版本。
- 停止接单，等待爬虫、上传、复制和删除作业结束，停止 API、worker 和其他写入方。升级期间存储 Secret 会交接，正在运行的抓取可能失去访问权。下列单库备份依赖停写才能保持一致。
- 单独保存 `SD_SECRETS_KEY` 以及轮换期间仍需使用的旧密钥，参见[更换主密钥](sd-key-rotation.md)。备份文件含敏感数据，放在加密、受限的目录内。S3 文件需单独做版本保留或一致副本，记录与数据库快照对应的对象版本。

## 备份与恢复

宿主机需要 Bash、gzip、sha256sum、cmp 和相应客户端。容器需要 Bash、mongosh、MongoDB Database Tools 及本地 Mongo 服务。脚本读取 Mongo 容器里的 `MONGO_INITDB_ROOT_USERNAME` 和 `MONGO_INITDB_ROOT_PASSWORD`，均缺失时仅适用于无认证测试实例。使用内置 Mongo 时，Docker 指定 Mongo 容器，Kubernetes 指定主库所在的 Pod 和命名空间。外部托管 Mongo 使用服务商的快照流程。

以下占位变量需明确指定。备份目录必须不存在。按部署方式选择一组，恢复时明确选择隔离的空实例。

```bash
bash scripts/sd-backup.sh "$BACKUP" browsertrixcloud docker "$CONTEXT" "$MONGO_CONTAINER"
bash scripts/sd-restore.sh "$BACKUP" browsertrixcloud docker "$RESTORE_CONTEXT" "$EMPTY_MONGO_CONTAINER"

bash scripts/sd-backup.sh "$BACKUP" browsertrixcloud k8s "$CONTEXT" "$NAMESPACE" "$MONGO_POD"
bash scripts/sd-restore.sh "$BACKUP" browsertrixcloud k8s "$RESTORE_CONTEXT" "$RESTORE_NAMESPACE" "$EMPTY_MONGO_POD"
```

备份含压缩归档、源库名、system 和 branding 设置的扩展 JSON 及 SHA256SUMS。设置已包含在归档内。只接受可信来源的备份，校验和只能发现损坏。恢复前脚本检查校验和、压缩包和目标库为空，恢复中不删除数据。独占目标实例以避免检查后写入。失败可能留下部分写入，请另选空实例重试。应用固定使用 `browsertrixcloud`，其他库名仅供验证。

## 升级和回退

1. 先实际恢复一份备份，核对版本、组织及归档数、索引、存储绑定和抽样回放。
2. 切到已验证的目标镜像。Docker 的 migrate 服务或 Kubernetes 的迁移初始化容器先运行上游迁移，再建立 Star Dream 索引并执行增量迁移。检查 `sd_version` 到达 4，worker 开始处理公开快照。检查存储管理、调度器、上传和回放，再恢复接单。
3. 回退时重新停写，保留故障现场。把升级前备份恢复到空实例，匹配原密钥和对象版本，切回原镜像和配置。明确处理快照之后的写入，再开放流量。不要手工降低版本号。
4. 回到上游 Helm 时，核对注册表和每个文件引用的桶名、当前凭据以及 Secret 所有权。先在隔离环境核对后端管理的 `storage-*` 与旧 chart 的冲突，按变更流程交接，再启用 `sd_legacy_storage_secrets` 并补全 Helm 的 `storages`。缺失的桶名可能导致回放和删除失败。脚本不自动处理 Secret 或 Helm。

## 本地演练范围

`scripts/sd-dev/verify_backup_restore.py` 在本机无认证 Mongo 7 上验证合成数据备份、3 → 4 迁移、恢复到另一个随机空库、UUID 和唯一索引保留、非空目标拒绝和篡改检测。另在断网临时 Mongo 7 实例上验证启用认证时的备份和恢复。

`scripts/sd-dev/verify_compose_crawl.py` 在独立的 Compose 项目里抓取一个真实网页，停写并备份，删除数据库卷，恢复到空库后核对记录数、归档内容和节点重连。

未验证 Kubernetes 恢复、换回旧镜像或 S3 时间点恢复。

门户限速为每进程每个 ASGI 客户端 IP 容量 60，每秒补充 1 次。副本会放大配额。前端 NGINX 使用 `$remote_addr` 覆盖客户端传入的 `X-Forwarded-For`。前方还有 Caddy 等代理时，NGINX 只对 `SD_TRUSTED_PROXIES` 里的代理地址采用 `X-Forwarded-For` 中的访客 IP，否则所有访客会共享一份额度。Docker 部署默认信任私有网段，已覆盖自带的 Caddy；前面还有公网 CDN 时，把 CDN 的网段也加进去。Kubernetes 的 Ingress 把 `/api/` 直接转给后端，需要单独核对。

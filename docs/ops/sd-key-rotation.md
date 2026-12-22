# 更换主密钥（SD_SECRETS_KEY）

主密钥加密 MongoDB 里保存的密钥（存储桶的 Access Key / Secret Key 等）。更换时旧密钥要保留到所有记录都改用新密钥加密为止。

## k8s（Helm）

1. 生成新密钥：

   ```bash
   python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"
   ```

   新旧两把密钥都先存到集群外面（密码管理器等）。没有它们，库里的密钥就再也解不开。

2. 在仓库外准备仅运维账号可读的 Helm values 文件。限制对 Helm 发布历史和 Kubernetes Secret 的读取权限。不要把密钥写入命令行或日志。

   分两轮更新，每轮都等后端和 sd-worker 全部完成滚动更新。第一轮保留原来的 `sd_secrets_key`，把新密钥写入 `sd_secrets_key_previous`，让所有进程先能读两把密钥。第二轮交换两项，让新密钥成为写入用的主密钥，旧密钥放在 `sd_secrets_key_previous`。每轮使用对应的配置文件。

   ```bash
   helm upgrade <release> <chart> --reuse-values --wait -f <受保护的配置文件>
   ```

3. sd-worker 取得租约后立即尝试重加密，之后约每 6 小时一次。查看持有租约的 worker 日志。

   ```bash
   kubectl logs -l app=<name>,role=sd-worker --prefix --timestamps --tail=-1 | grep sd_secrets_reencrypt_done
   ```

   - `rewritten=N failed=0 skipped=0`：改写了 N 条记录。
   - `skipped` 不为 0：那几条记录正好被人修改，下一次会接着做。等下一次（或重启 sd-worker 触发）。
   - `failed` 不为 0：有记录两把密钥都解不开（日志 `sd_storage_reencrypt_failed` 写了是哪个桶）。在"存储管理"里重新填写那个桶的密钥即可。

4. 确认使用旧主密钥写入的进程都已退出。等到此后开始的一轮完整扫描返回 `rewritten=0 failed=0 skipped=0`，再移除运行环境中的旧密钥。保留旧密钥的离线备份，直到不再需要恢复轮换前的备份。回滚时也要保证两把密钥都可读。

   ```bash
   helm upgrade <release> <chart> --reuse-values --wait --set-string sd_secrets_key_previous=""
   ```

## 说明

- 爬虫用的存储 Secret 里存的是明文密钥，换主密钥不影响它们；已经签出的回放地址也不受影响。
- 只放了 `sd_secrets_key_previous` 但没换 `sd_secrets_key`，什么都不会发生（记录本来就是用当前密钥加密的）。
- 旧密钥删掉后，还用它加密的记录会在启动日志里报 `sd_storage_decrypt_failed`，对应的桶不能用，直到重新填写它的密钥。

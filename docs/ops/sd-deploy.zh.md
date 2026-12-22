# 部署教程

用安装包把星梦档案馆（Star Dream Archive）装到自己的服务器。镜像已经构建好，服务器上不用编译。

## 1. 准备

| 用途 | CPU / 内存 | 磁盘 |
| --- | --- | --- |
| 只放网站，不在本机抓取 | 2 核 4 GB | 40 GB |
| 网站和抓取放同一台 | 4 核 8 GB | 80 GB 以上 |

- 系统用 Ubuntu 22.04 / 24.04 或 Debian 12，CPU 为 x86_64（常见的 Intel、AMD 服务器都是）。
- 准备一个域名，添加 A 记录指向服务器 IP。没有域名也能装上试用，但**网页回放需要 HTTPS，没有域名就不能回放**。
- 在服务商的防火墙或安全组里放行 80 和 443 端口。没有域名只是试用时，放行 23234。

## 2. 安装 Docker

登录服务器，切换到 root（`sudo -i`），运行：

```bash
curl -fsSL https://get.docker.com | sh
docker compose version
```

第二条能显示版本号就可以。已经装过 Docker 的跳过这一步。

## 3. 上传并解压

在自己的电脑上运行，把文件名和 IP 换成实际的：

```bash
scp stardream-archive-版本.tar.gz root@服务器IP:/opt/
```

也可以用宝塔、WinSCP 等工具传到 `/opt`。然后在服务器上解压：

```bash
cd /opt
tar -xzf stardream-archive-*.tar.gz
cd stardream-archive
```

## 4. 安装

```bash
bash install.sh
```

脚本会问几个问题：

| 问题 | 怎么选 |
| --- | --- |
| 网站域名 | 填第 1 步准备的域名，不带 `https://` |
| 管理员邮箱 | 登录后台用 |
| HTTPS 证书 | 服务器上没有别的网站选 1，会自动申请和续期。用 Nginx、宝塔或 Cloudflare 的证书选 2，再看第 6 节 |
| 归档存在哪里 | 选 1 存在本机。想用云 S3 选 2，装好后在后台“存储管理”添加 |
| 这台服务器也抓取网页吗 | 4 核 8 GB 以上可以选 `y`，会多下载约 1 GB |

公共镜像约 0.5 GB，下载完约 1 分钟启动。最后会显示网址和账号，密码用这条命令查看：

```bash
grep SUPERUSER_PASSWORD /opt/stardream-archive/deploy/docker/.env
```

**把 `.env` 文件另存一份到别处。** 里面的 `SD_SECRETS_KEY` 丢了，数据库里保存的存储密钥就解不开。

## 5. 第一次使用

1. 打开网址，点“登录”。
2. 在“抓取”里新建工作流，填网址后开始抓取。没有抓取节点时任务会一直排队，见第 7 节。
3. 新建集合，把归档项加进去，设为“公开”。访客在首页就能看到。
4. 网站名称、首页标题下面那行字（“门户介绍”）和图标，在后台的品牌设置里改。

要改管理员的邮箱或密码，请改 `.env` 里的 `SUPERUSER_EMAIL` 和 `SUPERUSER_PASSWORD`，再运行第 9 节的重启命令。只在网页上改的话，下次重启会变回 `.env` 里的值。

公开给访客之前，请先把当前版本的源代码传到页脚“源代码”指向的仓库。AGPL 协议要求访客能拿到源码。

### 归档存到 S3

安装时“归档存在哪里”选了 2 的话，抓取之前先做这两步：

1. 在存储服务商那里给存储桶加跨域规则（CORS），把域名换成自己的。不加的话能抓取，但访客打不开归档：

   ```json
   [
     {
       "AllowedOrigins": ["https://archive.example.com"],
       "AllowedMethods": ["GET", "HEAD"],
       "AllowedHeaders": ["Range"],
       "ExposeHeaders": ["Accept-Ranges", "Content-Length", "Content-Range", "ETag"],
       "MaxAgeSeconds": 86400
     }
   ]
   ```

2. 在后台“存储”里点“添加存储桶”，填端点 URL、存储桶、区域和密钥，先点“测试连接”，成功后再创建。端点 URL 只写到域名，不带存储桶名。Cloudflare R2 的区域填 `auto`。

存储桶保持私有，不用公开访问。

## 6. 用 Nginx 或宝塔，证书用 Cloudflare 的

安装时“HTTPS 证书”选 2。网站只在本机的 23234 端口提供 HTTP，外网访问不到，由 Nginx 负责 HTTPS 并转发过去。23234 被占用时，脚本会自动换一个端口，以安装结束时显示的地址为准。

### 申请 Cloudflare 证书

1. 在 Cloudflare 的 DNS 页面添加 A 记录指向服务器，打开代理（橙色云朵）。
2. 在 SSL/TLS → Origin Server 点 Create Certificate，得到证书和私钥。私钥只显示一次。
3. 在 SSL/TLS → Overview 把加密模式设为 **Full (strict)**。

这种证书只有 Cloudflare 认，关掉代理后浏览器会提示不安全。

### 宝塔

新建网站，在 SSL 里选“其他证书”，粘贴证书和私钥。再添加反向代理，目标地址填 `http://127.0.0.1:23234`。

宝塔默认只允许上传 50 MB。打开网站的“设置”→“配置文件”，在 `server_name` 那行下面加上这三行并保存：

```nginx
client_max_body_size 10g;
proxy_request_buffering off;
proxy_read_timeout 600s;
```

第一行是单个文件的上限，可以按需要改。第二行让文件边收边传，不先占用服务器硬盘。保存时提示 `duplicate`，说明已经有同名的一行，改那一行的数值即可。

### 自己写 Nginx 配置

把证书和私钥存成下面两个文件，换掉域名：

```nginx
server {
    listen 80;
    server_name archive.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name archive.example.com;
    ssl_certificate     /etc/nginx/ssl/archive.pem;
    ssl_certificate_key /etc/nginx/ssl/archive.key;

    client_max_body_size 10g;
    location / {
        proxy_pass http://127.0.0.1:23234;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_request_buffering off;
        proxy_read_timeout 600s;
    }
}
```

运行 `nginx -t && systemctl reload nginx` 生效。

### 用 Cloudflare 时要知道

- 免费版每次上传最多 100 MB。更大的网页归档（WACZ），要绕过 Cloudflare 上传：在自己电脑的 hosts 文件里把域名指向服务器 IP，传完再删掉那一行。这时浏览器会提示证书不受信任，是正常的。书和有声书会分段上传，不受这个限制。本机抓取的归档不经过 Cloudflare，也不受影响。
- 访客的真实 IP 能正常识别，不用另外设置。前提是保留上面的 `X-Forwarded-For` 那一行。

## 7. 抓取节点

**用本机抓取**：安装时没选的话，之后运行 `bash install.sh node`。

**用另一台服务器抓取**：不用发布到 Docker Hub，节点镜像在主站上已经有了。新服务器建议 4 核 8 GB 以上，至少剩 10 GB 磁盘，处理器和主站同为 x86_64（或同为 ARM），先按第 2 步装好 Docker。节点主动连接主站，不用域名，也不用开放端口。主站的归档要存在 S3 这类外部存储里，节点会把归档直接传过去。

1. 在主站上打包节点文件，得到约 50 MB 的 `/root/sd-node.tar.gz`：

   ```bash
   cd /opt/stardream-archive
   docker save stardream-agent:latest | gzip > agent/agent-image.tar.gz
   tar -czf /root/sd-node.tar.gz agent
   ```

2. 在主站后台“抓取节点”里点“创建节点”，填名称，“并发抓取总数”先填 1。复制弹出的配置，注册码只显示一次，24 小时内有效。
3. 把 `sd-node.tar.gz` 传到新服务器的 `/opt`，载入镜像并下载爬虫（约 1 GB）。节点不会自己下载爬虫，少了这一步，任务会一直卡在启动，日志里显示 `No such image`：

   ```bash
   cd /opt
   tar -xzf sd-node.tar.gz
   cd agent
   docker load -i agent-image.tar.gz
   docker pull docker.io/webrecorder/browsertrix-crawler:latest
   ```

4. 运行 `nano .env`，粘贴第 2 步的配置并保存。`SD_MAIN_URL` 必须是 `https://` 开头的主站域名。
5. 启动，并限制爬虫访问内网：

   ```bash
   docker compose up -d --no-build
   bash scripts/firewall.sh --install
   ```

   防火墙规则在服务器重启后会消失，要重新运行第二行。节点本身会自动启动。

一分钟内后台应显示“在线”。没有的话，在新服务器的 `/opt/agent` 里运行 `docker compose logs --tail 50 agent`：

- `SD_MAIN_URL must use https://`：把 `.env` 里的地址改成 `https://`，再运行一次 `docker compose up -d --no-build`。
- `https_required`：主站的 Nginx 没有转发协议。在反向代理配置里加上 `proxy_set_header X-Forwarded-Proto $scheme;`。
- 证书错误：节点要用正常解析的域名。Cloudflare 源服务器证书只有 Cloudflare 认，不要在节点上改 hosts 直连主站。
- 返回 403 和一段网页：被 Cloudflare 的机器人防护拦下。在 Cloudflare 里给路径 `/api/agent/` 加一条跳过规则。

升级节点时，在升级后的主站上重新打包，传过去覆盖解压，再运行 `docker load -i agent-image.tar.gz` 和 `docker compose up -d --no-build`。`.env` 会保留。

**限制爬虫访问内网**：用本机抓取时，安装脚本会加好防火墙规则，并在重启后自动恢复。如果提示没有成功，先装 `iptables`，再运行 `bash agent/scripts/firewall.sh --install`。

## 8. 日志

日志按天压缩保存在 `deploy/docker/logs`，每小时更新一次，保留一年，过期自动删除。

```bash
cd /opt/stardream-archive/deploy/docker
zcat logs/2026-12-31/backend.log.gz | less    # 某一天的日志
docker compose logs --tail 100 -f backend     # 实时日志
```

常看的有 `backend`（网站接口）、`worker`（后台任务）、`frontend`（访问记录）和 `sd-agent`（抓取）。访问记录包含访客 IP。想换保留时间，改 `.env` 里的 `SD_LOG_KEEP_DAYS`，单位是天。

## 9. 日常操作

都在 `/opt/stardream-archive/deploy/docker` 目录里运行：

```bash
docker compose ps                    # 查看状态
docker compose up -d --no-build      # 启动，或让 .env 的修改生效
docker compose stop                  # 停止
```

不要运行 `docker compose down -v`，它会删除数据库和本机存储里的归档。

### 集合封面

打开集合，点封面图，可以选三种：

- **页面截图**　本站抓取的网页会自动截图，选一页就行。
- **自己的图片**　上传 JPG、PNG、WebP、GIF 或 AVIF，横向的最合适。太大的图片会自动缩小。
- **默认封面图**　四种颜色。

页面显示“没有封面图”，说明归档里没有截图。常见于从别处上传的 WACZ，以及 2026 年 12 月 22 日之前的版本抓取的归档。可以上传自己的图片，或者重新抓取。自己用 Browsertrix Crawler 抓取时，加上 `--screenshot thumbnail` 就会带截图。

### 管理书和有声书

在后台“媒体库”里操作：

- **上传**　可以一次选多个 PDF、EPUB、MP3 或 M4B。标题默认用文件名，之后再改。上传完成前不要关闭页面。
- **替换文件**　换成新版本，链接、标题和公开设置不变。新文件检查无误后才会删除旧文件。
- **删除**　访客立即无法访问，约十分钟后开始清理存储空间，副本也会一起清理。删除后不能恢复。
- 从 Calibre-Web 或 Audiobookshelf 导入的条目，要在原来的应用里改，再重新导入。

访客可以在线阅读 PDF 和 EPUB。读到、听到的位置只记在访客自己的浏览器里。公开的书可以被读者的浏览器完整读取，关闭“允许下载”只是不提供下载按钮。

### 备份

先停掉写入再备份，一般一两分钟，期间网站不能用：

```bash
docker compose stop backend worker
bash ../../scripts/sd-backup.sh /root/sd-backup-$(date +%F) browsertrixcloud docker default $(docker compose ps -q mongo)
docker compose start backend worker
```

把 `/root/sd-backup-日期` 和 `.env` 一起复制到别的机器。这份备份只有数据库。归档文件选了存在本机时，还要备份 MinIO 的数据，或在“存储管理”里添加另一个存储桶作为副本。恢复方法见 `docs/ops/sd-upgrade.zh.md`。

### 升级

先备份，再把新安装包传到 `/opt`，覆盖解压后重新运行安装脚本。`.env` 和数据不会被覆盖：

```bash
cd /opt
tar -xzf stardream-archive-新版本.tar.gz
cd stardream-archive
bash install.sh
```

## 10. 常见问题

- **镜像下载失败**：国内服务器常连不上 Docker Hub。在 `/etc/docker/daemon.json` 里设置服务商提供的镜像加速地址，运行 `systemctl restart docker`，再运行 `bash install.sh`。
- **证书申请失败或网页打不开**：确认域名已指向这台服务器，80 和 443 端口已放行，再看 `docker compose logs caddy`。
- **显示 502**：网站还在启动，等一分钟。一直这样就看 `docker compose logs --tail 100 backend`。
- **抓取一直排队**：后台“抓取节点”里要有在线的节点，并且那台服务器至少剩 10 GB 磁盘。
- **能看到归档但不能回放**：确认用的是 `https://` 地址。回放程序从 jsDelivr 加载，访客的网络要能连上它。
- **上传归档时大小显示成 4.29 GB 并失败**：文件没有问题，是 Nginx 或 Cloudflare 的上传上限拒绝了它，见第 6 节。
- **内存不足**：`docker stats` 查看占用。在“系统设置”里把默认浏览器窗口数改为 1，或把抓取放到别的服务器。

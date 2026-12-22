# 书和有声书放在其他存储服务器

主服务器运行网站、Calibre-Web 和 Audiobookshelf，文件放在一台或多台存储服务器上。

| 位置 | 内容 |
|---|---|
| 主服务器 | 网站数据库、`metadata.db`（Calibre 书库）、两个应用的设置和封面缓存、最多 5 GB 的文件缓存 |
| 存储服务器的 `media` 桶 | Calibre-Web 和 Audiobookshelf 使用的书和音频文件 |
| 存储服务器的 `archive` 桶 | 网页归档，以及发布到网站的书和音频 |

SQLite 数据库不能放在远端存储上，会损坏。

## 1. 准备存储服务器

每台存储服务器都做一遍。需要 Linux、Docker，以及一个指向它的域名（如 `s3-1.example.com`），开放 80 和 443 端口。

```bash
cd deploy/storage-node
./scripts/setup.sh s3-1.example.com https://archive.example.com
```

第二个参数是网站地址，浏览器据此允许网页回放读取文件。脚本会启动 [Garage](https://garagehq.deuxfleurs.fr/)（S3 存储服务）和自动申请证书的 Caddy，并创建两个桶。密钥保存在同目录的 `.env`，不会显示在屏幕上。重复运行不会更换密钥。

- 数据默认存到 `deploy/storage-node/data`。要放到别的磁盘，先在 `.env` 写入 `SD_STORAGE_DATA_DIR=/mnt/disk1/garage`，再运行脚本。
- 只在内网使用时，把第一个参数写成 `http://10.0.0.5`，并把 `10.0.0.5` 加入主服务器 `.env` 的 `SD_SSRF_ALLOWLIST`。这样传输没有加密，网站若用 HTTPS，浏览器也会拒绝从该地址回放网页，因此只适合 `media` 桶。
- 已有其他 S3 服务（如 R2、B2）时不需要这一步，直接使用它的地址和密钥。

## 2. 让网站使用它

登录网站，在“存储管理”中新增存储：

| 字段 | 填写 |
|---|---|
| 端点 URL | `https://s3-1.example.com/` |
| 桶 | `archive` |
| 区域 | `us-east-1` |
| 密钥 | `.env` 中的 `SD_ARCHIVE_ACCESS_KEY` 和 `SD_ARCHIVE_SECRET_KEY` |
| 寻址方式 | path |

保存后点“检查健康状态”。之后可以给组织选桶，或把它设为副本。直接在网站后台上传的书和音频也存到这里。

## 3. 让 Calibre-Web 和 Audiobookshelf 使用它

在主服务器上（必须是 Linux，需要 FUSE）：

```bash
cd deploy/docker
sudo ./scripts/media-setup.sh
sudo nano rclone.conf      # 填存储服务器地址，以及它 .env 里的 SD_MEDIA_* 密钥
docker compose -f docker-compose.yml -f docker-compose.media.yml up -d
```

使用了其他 profile 时要一并带上，例如 `--profile caddy --profile local-node`。

`rclone.conf` 里每台服务器一段，在两个应用中显示为 `/media/storage/<名称>`。增加服务器时，加一段并写进 `upstreams`，再重启 `media-mount`，两个应用不用重启。

两个应用只监听本机端口。首次设置前不要对外开放，可以用 SSH 转发打开：`ssh -L 8083:127.0.0.1:8083 -L 13378:127.0.0.1:13378 主服务器`。

**Calibre-Web**（`http://127.0.0.1:8083`）
1. 用 `admin` / `admin123` 登录，**先改密码**。
2. 在“编辑 Calibre 数据库配置”里，“Calibre 数据库路径”填 `/library`，勾选“将书籍文件与书库分开”，书籍路径填 `/media/storage/books1/calibre`。该文件夹要先创建：
   `docker compose -f docker-compose.yml -f docker-compose.media.yml exec -u 1000 calibre-web mkdir /media/storage/books1/calibre`
3. 需要在网页上传书时，在基本配置里勾选“启用上传”。

已有 Calibre 书库时，把 `metadata.db` 放进 `calibre-library`，其余文件夹复制到存储服务器的 `media/calibre`。书库只能由 Calibre-Web 修改，不要同时用桌面版 Calibre 打开。

**Audiobookshelf**（`http://127.0.0.1:13378`）
1. 创建管理员账号。
2. 新建书库，文件夹填 `/media/storage/books1/audiobooks`。一个书库可以添加多台服务器上的文件夹。
3. 要发布到网站时，在设置里开启“Store metadata with item”（把元数据存到书籍文件夹）。

**用域名访问**　在 `.env` 设置 `SD_BOOKS_DOMAIN` 和 `SD_AUDIO_DOMAIN`，并使用 `--profile caddy`。然后在网站后台填写两个入口链接。

## 4. 发布到网站

访客在网站上看到的书和音频，是从两个应用复制过来的，需要管理员审核后公开。导入电子书前先停止 Calibre-Web：

```bash
dc="docker compose -f docker-compose.yml -f docker-compose.media.yml"
$dc stop calibre-web
$dc run --rm media-import --org 组织短名 --kind calibre --source /library --books /media/storage/books1/calibre --dry-run
$dc start calibre-web
$dc run --rm media-import --org 组织短名 --kind audiobookshelf --source /media/storage/books1/audiobooks --dry-run
```

确认无误后去掉 `--dry-run`。导入的内容默认不公开。

- 文件会在 `archive` 桶里再存一份，请预留空间。
- 电子书支持 PDF 和 EPUB。
- 有声书支持每本一个 MP3 或 M4B，每本书一个文件夹，直接放在 `--source` 目录下。
- 更新或删除导入的内容，在原来的应用里改，再运行一次导入。网站后台的替换和删除只用于直接上传的文件。

## 5. 故障与备份

- **一台存储服务器断开**　只影响放在它上面的文件，其他服务器的内容照常可用。恢复后自动重连。
- **未挂载时**　挂载目录是锁定的，应用不会把文件误写到主服务器磁盘。
- **上传刚完成时**　文件先进主服务器缓存，几秒后传到存储服务器。此时主服务器断电会丢失尚未传完的文件。
- **备份**　Garage 在每台服务器上只存一份。`archive` 桶可以在“存储管理”设置副本。`media` 桶、`calibre-library` 和两个应用的数据卷需要自行备份，例如用 `rclone sync` 复制到另一台服务器。[数据库备份脚本](sd-upgrade.zh.md)不包含这些内容。
- **内存**　主服务器约增加 1.1 GB 上限（三个容器各 384 MB）。4 GB 内存的主服务器不建议同时在本机抓取网页。

## 验证范围

[verify_media_storage.py](../../scripts/sd-dev/verify_media_storage.py) 在一台机器上启动两套存储服务器和一套主服务器，检查上传、播放、导入、断开和恢复。尚未在真实的多台服务器上运行，也没有验证公网域名和证书。

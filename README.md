# 星梦档案馆 Star Dream Archive

网页归档平台：抓取网站，保存成可以回放的副本，并让访客搜索和浏览。也能收藏电子书和有声书。

基于 [Browsertrix](https://github.com/webrecorder/browsertrix) v1.27.3 修改，可以只用 Docker 部署，不需要 Kubernetes。

*Star Dream Archive is a self-hosted web archive based on Browsertrix v1.27.3. It runs on plain Docker and adds a public portal, remote crawler nodes, multiple storage backends, e-books and audiobooks. The guides are in Chinese.*

## 主要功能

- **访客首页**：不用登录就能按网址查快照、搜索页面标题、浏览公开集合和回放网页。
- **抓取节点**：主服务器可以自己抓取，也可以把任务交给其他服务器。
- **存储**：支持多个 S3 兼容存储，可设副本、迁移和损坏修复，也可以用自带的 MinIO。
- **去重**：同一个集合里，内容没变的资源只存一份。
- **电子书和有声书**：支持 PDF、EPUB、MP3 和 M4B，可以在线阅读和收听，并记住上次的位置。
- **界面语言**：简体中文和英文完整，德、法、西、葡、瑞典语覆盖访客页面。

## 部署

需要一台 x86_64 的 Linux 服务器。在装有 Docker 和 Git 的电脑上生成安装包，构建前端大约需要 3 GB 内存：

```bash
git clone https://github.com/xmlans/star-dream-archive.git
cd star-dream-archive
bash scripts/sd-package.sh
```

安装包在 `dist/` 里。把它传到服务器，按[部署教程](docs/ops/sd-deploy.zh.md)安装。

其他文档：

- [升级、备份和恢复](docs/ops/sd-upgrade.zh.md)
- [抓取节点](agent/README.md)
- [电子书和有声书的存储服务器](docs/ops/sd-media-storage.zh.md)
- [网页去重](docs/ops/sd-dedupe.zh.md)
- [搜索引擎优化](docs/ops/sd-seo.zh.md)
- [Docker Compose 配置说明](deploy/docker/README.md)（英文）

## 开发

[ARCHITECTURE.md](ARCHITECTURE.md) 介绍代码结构，[ROADMAP.md](ROADMAP.md) 记录进度和做过的检查。

| 目录 | 内容 |
| --- | --- |
| `backend` | FastAPI 后端，新增代码在 `btrixcloud/sd` |
| `frontend` | Lit 前端，新增代码在 `src/features/sd` 和 `src/pages/sd-*` |
| `agent` | 抓取节点程序 |
| `deploy` | Docker Compose 配置和安装脚本 |
| `chart` | Kubernetes Helm chart |

## 许可证

[GNU AGPL v3](LICENSE)。Browsertrix 的版权归 Webrecorder Software 所有，见 [NOTICE](NOTICE)。本项目由个人维护，与 Webrecorder 没有关联。

如果你修改后对外提供服务，AGPL 要求你向访客公开修改后的源代码。后台的品牌设置里可以改页脚“源代码”的链接。

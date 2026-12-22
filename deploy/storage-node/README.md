# Storage server

Runs S3 storage ([Garage](https://garagehq.deuxfleurs.fr/), behind Caddy with automatic HTTPS) on a server of its own. The main server uses it for archives, books and audio.

```bash
./scripts/setup.sh s3-1.example.com https://archive.example.com
```

Needs Linux, Docker, a domain name that points to this server, and open ports 80 and 443. The second argument is the address of the main site, for CORS.

| Bucket | Used by | Keys in `.env` |
|---|---|---|
| `archive` | Star Dream Archive, added in **Admin → Storage Management** (region `us-east-1`, path addressing) | `SD_ARCHIVE_*` |
| `media` | Calibre-Web and Audiobookshelf, through `deploy/docker/rclone.conf` | `SD_MEDIA_*` |

Data is stored in `./data`, or in `SD_STORAGE_DATA_DIR` if you set it in `.env` before the first run. Garage keeps one copy, so set up a replica or a backup on another server.

Full guide (Chinese): [docs/ops/sd-media-storage.zh.md](../../docs/ops/sd-media-storage.zh.md)

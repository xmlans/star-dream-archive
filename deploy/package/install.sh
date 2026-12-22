#!/usr/bin/env bash
# 安装或升级星梦档案馆。用 root 在解压后的目录里运行：
#   bash install.sh          第一次安装，或解压新版本后升级
#   bash install.sh node     让这台服务器也抓取网页
# 不想逐个回答时，先设好同名变量：SD_DOMAIN SD_ADMIN_EMAIL SD_HTTPS SD_STORAGE SD_CRAWL
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
root="$PWD"
cd deploy/docker

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n出错：%s\n' "$*" >&2; exit 1; }
setting() { sed -n "s/^$1=//p" .env | tail -n 1; }

# set_env FILE KEY VALUE
set_env() {
  KEY="$2" VALUE="$3" awk '
    index($0, ENVIRON["KEY"] "=") == 1 { if (!done) print ENVIRON["KEY"] "=" ENVIRON["VALUE"]; done = 1; next }
    { print }
    END { if (!done) print ENVIRON["KEY"] "=" ENVIRON["VALUE"] }' "$1" >"$1.part"
  cat "$1.part" >"$1"
  rm -f "$1.part"
}

# ask VARIABLE QUESTION DEFAULT
ask() {
  [[ -z "${!1+x}" ]] || return 0
  local answer
  read -r -p "$2" answer || fail "没有读到回答"
  printf -v "$1" '%s' "${answer:-$3}"
}

check_host() {
  [[ "$(id -u)" -eq 0 ]] || fail "请用 root 运行，例如 sudo bash install.sh"
  docker compose version >/dev/null 2>&1 || fail "没有找到 Docker 或 Compose 插件，先按教程第 2 步安装"
  docker info >/dev/null 2>&1 || fail "Docker 没有运行，试试 systemctl start docker"
  local arch
  arch="$(docker info --format '{{.Architecture}}')"
  [[ "$arch" == "$(cat "$root/images/arch")" ]] || fail "这个安装包适用于 $(cat "$root/images/arch")，这台服务器是 $arch"
  local free
  free="$(df -Pk . | awk 'NR==2 {print int($4 / 1048576)}')"
  [[ "$free" -ge 8 ]] || fail "磁盘只剩 ${free} GB，至少要留 8 GB"
}

port_used() { command -v ss >/dev/null 2>&1 && ss -Hltn "sport = :$1" | grep -q .; }

first_settings() {
  say "第一次安装，先回答几个问题"
  ask SD_DOMAIN "网站域名，例如 archive.example.com（没有就直接回车，只能试用）：" ""
  SD_DOMAIN="${SD_DOMAIN#http*://}"
  SD_DOMAIN="${SD_DOMAIN%%/*}"
  [[ "$SD_DOMAIN" =~ ^[A-Za-z0-9.-]*$ ]] || fail "域名格式不对：$SD_DOMAIN"
  ask SD_ADMIN_EMAIL "管理员邮箱（用来登录）：" ""
  [[ "$SD_ADMIN_EMAIL" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]] || fail "邮箱格式不对"
  if [[ -n "$SD_DOMAIN" ]]; then
    ask SD_HTTPS "HTTPS 证书：1 自动申请（推荐） 2 自己用 Nginx 或宝塔配证书（包括 Cloudflare 证书） [1]：" 1
  else
    SD_HTTPS=0
  fi
  ask SD_STORAGE "归档存在哪里：1 这台服务器 2 稍后在后台填写 S3 [1]：" 1
  ask SD_CRAWL "这台服务器也抓取网页吗（建议 4 核 8 GB 以上）[y/N]：" n

  if [[ "$SD_HTTPS" == 1 ]]; then
    local port
    for port in 80 443; do
      ! port_used "$port" || fail "端口 $port 已被占用。先停掉占用它的程序，或重新运行并选 2，用已有的 Nginx 或宝塔"
    done
  fi

  local http=23234
  while port_used "$http"; do http=$((http + 1)); done

  local new=".env.new" profiles=""
  rm -f "$new"
  bash scripts/gen-env.sh --output "$new" >/dev/null
  set_env "$new" COMPOSE_PROJECT_NAME stardream
  set_env "$new" SUPERUSER_EMAIL "$SD_ADMIN_EMAIL"
  if [[ -n "$SD_DOMAIN" ]]; then
    set_env "$new" APP_ORIGIN "https://$SD_DOMAIN"
    # Only the proxy on this server may use the plain HTTP port
    set_env "$new" SD_HTTP_PORT "127.0.0.1:$http"
  else
    set_env "$new" SD_HTTP_PORT "$http"
    set_env "$new" APP_ORIGIN ""
  fi
  if [[ "$SD_HTTPS" == 1 ]]; then
    set_env "$new" SD_DOMAIN "$SD_DOMAIN"
    profiles="caddy"
  fi
  if [[ "$SD_STORAGE" == 1 ]]; then
    set_env "$new" SD_INIT_STORAGE_NAME local-minio
    set_env "$new" SD_INIT_STORAGE_ENDPOINT http://minio:9000/
    set_env "$new" SD_INIT_STORAGE_BUCKET btrix-data
    set_env "$new" SD_INIT_STORAGE_ACCESS_KEY "$(sed -n 's/^MINIO_ROOT_USER=//p' "$new")"
    set_env "$new" SD_INIT_STORAGE_SECRET_KEY "$(sed -n 's/^MINIO_ROOT_PASSWORD=//p' "$new")"
    set_env "$new" SD_INIT_STORAGE_PROVIDER MinIO
    set_env "$new" SD_INIT_STORAGE_ACCESS_ENDPOINT_URL /data/
    set_env "$new" LOCAL_MINIO_HOST minio:9000
    set_env "$new" SD_SSRF_ALLOWLIST minio
    profiles="${profiles:+$profiles,}minio"
  fi
  set_env "$new" COMPOSE_PROFILES "$profiles"
  # Kept until the node works, in case a download fails and this is run again
  [[ "$SD_CRAWL" != [Yy]* ]] || touch .add-node
  mv "$new" .env
}

pull() {
  docker compose pull --ignore-buildable || fail "公共镜像下载失败。检查网络后重新运行，或看教程里的“镜像下载失败”"
}

# unit NAME, contents on stdin
unit() { cat >"/etc/systemd/system/$1"; }

install_log_timer() {
  local script="$root/deploy/docker/scripts/archive-logs.sh"
  if [[ -d /run/systemd/system ]]; then
    unit stardream-logs.service <<UNIT
[Unit]
Description=Save Star Dream Archive logs by day
After=docker.service

[Service]
Type=oneshot
ExecStart=/bin/bash "$script"
UNIT
    unit stardream-logs.timer <<UNIT
[Unit]
Description=Save Star Dream Archive logs every hour

[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
UNIT
    systemctl daemon-reload
    systemctl enable --now stardream-logs.timer >/dev/null 2>&1
  elif [[ -d /etc/cron.hourly ]]; then
    printf '#!/bin/sh\nexec bash "%s"\n' "$script" >/etc/cron.hourly/stardream-logs
    chmod +x /etc/cron.hourly/stardream-logs
  else
    echo "注意：没有找到 systemd 或 cron，请自己安排每小时运行 $script"
  fi
}

install_firewall() {
  local script="$root/agent/scripts/firewall.sh"
  if ! bash "$script" --install; then
    echo "注意：没能限制爬虫访问内网，看教程里的“限制爬虫访问内网”"
    return 0
  fi
  [[ -d /run/systemd/system ]] || return 0
  unit stardream-firewall.service <<UNIT
[Unit]
Description=Keep Star Dream Archive crawlers out of private networks
After=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash "$script" --install

[Install]
WantedBy=docker.service
UNIT
  systemctl daemon-reload
  systemctl enable stardream-firewall.service >/dev/null 2>&1
}

enable_node() {
  if [[ ",$(setting COMPOSE_PROFILES)," == *,local-node,* ]]; then
    rm -f .add-node
    echo "这台服务器已经是抓取节点"
    return 0
  fi
  say "下载爬虫，约 1 GB"
  docker pull docker.io/webrecorder/browsertrix-crawler:latest || fail "爬虫镜像下载失败，稍后运行 bash install.sh node 重试"
  local code profiles
  code="$(docker compose exec -T backend python - <<'PY'
import json, os, urllib.parse, urllib.request

API = "http://127.0.0.1:8000/api"


def call(path, data, headers):
    request = urllib.request.Request(API + path, data, headers)
    with urllib.request.urlopen(request, timeout=20) as reply:
        return json.load(reply)


login = {
    "username": os.environ["SUPERUSER_EMAIL"],
    "password": os.environ["SUPERUSER_PASSWORD"],
    "grant_type": "password",
}
token = call("/auth/jwt/login", urllib.parse.urlencode(login).encode(), {})["access_token"]
headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
print(call("/sd/nodes", json.dumps({"name": "main-server"}).encode(), headers)["registrationCode"])
PY
  )" || fail "没能登记抓取节点，可以稍后运行 bash install.sh node 重试"
  profiles="$(setting COMPOSE_PROFILES)"
  set_env .env SD_LOCAL_NODE_REGISTRATION_CODE "$code"
  set_env .env SD_AGENT_ALLOW_INSECURE 1
  set_env .env COMPOSE_PROFILES "${profiles:+$profiles,}local-node"
  pull
  docker compose up -d --no-build
  install_firewall
  rm -f .add-node
}

check_host
case "${1:-}" in
  node)
    [[ -f .env ]] || fail "还没有安装，先运行 bash install.sh"
    enable_node
    say "完成。在后台的“抓取节点”里可以看到 main-server"
    exit 0
    ;;
  "") ;;
  *) fail "不认识的参数：$1" ;;
esac

if [[ -f .env ]]; then
  say "检测到已有设置，按升级处理"
  bash scripts/archive-logs.sh || true
else
  first_settings
fi
say "载入镜像"
docker load -i "$root/images/stardream-images.tar.gz"
say "下载数据库等公共镜像"
pull
say "启动，第一次约需 1 分钟"
docker compose up -d --no-build || fail "启动失败。运行 cd $PWD && docker compose logs --tail 50 查看原因"
install_log_timer
[[ ! -e .add-node ]] || enable_node

address="$(setting APP_ORIGIN)"
port="$(setting SD_HTTP_PORT)"
port="${port##*:}"
say "装好了"
echo "网址：${address:-http://服务器IP:$port}"
echo "账号：$(setting SUPERUSER_EMAIL)"
echo "密码：运行 grep SUPERUSER_PASSWORD $PWD/.env 查看"
echo "请把 $PWD/.env 另存一份。里面的 SD_SECRETS_KEY 丢了，已存的存储密钥就解不开。"
if [[ -n "$address" && ",$(setting COMPOSE_PROFILES)," != *,caddy,* ]]; then
  echo "Nginx 或宝塔要转发到 http://127.0.0.1:$port，设置方法见教程第 6 节。"
fi

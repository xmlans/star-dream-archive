"""Render and exercise both frontend templates with a loopback backend.

Set SD_TEST_NGINX_IMAGE to the inspected local NGINX image ID. No ports,
mounts, app credentials, Docker networks, image pulls or cluster access.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SMOKE = r"""
mkdir -p /etc/nginx/resolvers /etc/nginx/includes
echo 'resolver 127.0.0.1 ipv6=off;' > /etc/nginx/resolvers/resolvers.conf
echo RAW-INDEX > /usr/share/nginx/html/index.html
echo STATIC-ASSET > /usr/share/nginx/html/smoke.js
echo HASHED > /usr/share/nginx/html/0123456789abcdef.svg
export APP_ORIGIN=https://archive.test BACKEND_HOST=127.0.0.1 ROBOTS_DISALLOW='' DOCS_URL='' CRAWLER_FQDN_SUFFIX='.test'
export RWP_BASE_URL=http://127.0.0.1/replay-assets/
envsubst '$APP_ORIGIN $BACKEND_HOST $ROBOTS_DISALLOW $DOCS_URL $RWP_BASE_URL $CRAWLER_FQDN_SUFFIX' >/etc/nginx/site.conf
cat >/etc/nginx/test.conf <<'NGINX'
worker_processes 1;
events { worker_connections 128; }
http {
    access_log off;
    include mime.types;
    include site.conf;
    server {
        listen 127.0.0.1:8000;
        location = /api/sd/index.html {
            if (-f /tmp/unavailable) { return 503; }
            default_type text/html;
            if ($http_x_sd_page = /missing?a=%2F) { return 404 'BRANDED-404'; }
            if ($http_x_sd_page = '/explore/a%20b') { return 200 'ORG-PAGE'; }
            return 200 'BRANDED-INDEX';
        }
        location = /api/sd/sitemap.xml { return 200 'SITEMAP'; }
        location = /api/sd/public/portal {
            return 200 'peer=$http_x_forwarded_for';
        }
    }
}
NGINX
nginx -t -c /etc/nginx/test.conf
nginx -c /etc/nginx/test.conf
check() {
    actual=$(wget -U 'Star Dream AI support@xmyun.org' -q -O - -T 3 \
      --header='X-Forwarded-For: 192.0.2.12' "http://127.0.0.1$1")
    if [ "$actual" != "$2" ]; then
        printf 'Unexpected result at %s. Got %s, expected %s\n' "$1" "$actual" "$2" >&2
        exit 1
    fi
}
check / BRANDED-INDEX
check /index.html BRANDED-INDEX
check '/search?q=archive' BRANDED-INDEX
check '/collections?sort=name' BRANDED-INDEX
check /_sd_raw_index.html RAW-INDEX
check /smoke.js STATIC-ASSET
check /explore/a%20b ORG-PAGE
check /sitemap.xml SITEMAP
check /0123456789abcdef.svg HASHED
missing=$(curl -s -w ' %{http_code}' 'http://127.0.0.1/missing?a=%2F')
[ "$missing" = 'BRANDED-404 404' ] || { echo "Missing page gave $missing" >&2; exit 1; }
curl -s http://127.0.0.1/robots.txt | grep -x 'Sitemap: https://archive.test/sitemap.xml'
curl -s http://127.0.0.1/robots.txt | grep -x 'Disallow: /api/public/orgs/\*/download'
curl -sI http://127.0.0.1/0123456789abcdef.svg | grep -i 'cache-control: .*immutable'
head -c 5000 /dev/zero | tr '\0' a > /usr/share/nginx/html/big.js
curl -sI -H 'Accept-Encoding: gzip' http://127.0.0.1/big.js | grep -i 'content-encoding: gzip'
touch /tmp/unavailable
check / RAW-INDEX
check '/search?url=https%3A%2F%2Fexample.test' RAW-INDEX
check /collections RAW-INDEX
check /api/sd/public/portal peer=127.0.0.1
nginx -s quit -c /etc/nginx/test.conf
"""


@pytest.mark.parametrize(
    "template", ["frontend.docker.conf.template", "frontend.conf.template"]
)
def test_frontend_proxy(template):
    image = os.environ["SD_TEST_NGINX_IMAGE"]
    assert re.fullmatch("sha256:[0-9a-f]{64}", image)
    result = subprocess.run(
        [
            "docker",
            "--context",
            "desktop-linux",
            "run",
            "--rm",
            "-i",
            "--pull=never",
            "--network",
            "none",
            "--entrypoint",
            "sh",
            image,
            "-ec",
            SMOKE,
        ],
        input=(ROOT / "frontend" / template).read_bytes(),
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode()

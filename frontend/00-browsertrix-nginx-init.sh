#!/usr/bin/env bash

escape_sed_replacement() {
  printf '%s' "$1" | sed -e 's/[\\&#]/\\&/g'
}

# remove old config
rm /etc/nginx/conf.d/default.conf

if [ -z "$LOCAL_MINIO_HOST" ]; then
  echo "no local minio, clearing out minio route"
  echo "" >/etc/nginx/includes/minio.conf
else
  LOCAL_ACCESS_PATH=$(printf '%s\n' "$LOCAL_ACCESS_PATH" | sed -e 's/[\/&]/\\&/g')
  echo "local minio: replacing \$LOCAL_MINIO_HOST with \"$LOCAL_MINIO_HOST\", \$LOCAL_BUCKET with \"$LOCAL_BUCKET\", \$LOCAL_ACCESS_PATH with \"$LOCAL_ACCESS_PATH\""
  sed -i "s/\$LOCAL_ACCESS_PATH/$LOCAL_ACCESS_PATH/g" /etc/nginx/includes/minio.conf
  sed -i "s/\$LOCAL_MINIO_HOST/$LOCAL_MINIO_HOST/g" /etc/nginx/includes/minio.conf
  sed -i "s/\$LOCAL_BUCKET/$LOCAL_BUCKET/g" /etc/nginx/includes/minio.conf
fi

# Take the client address from X-Forwarded-For, but only for listed proxies.
# Per-visitor rate limits would otherwise see every visitor as the proxy.
realip_conf="${SD_REALIP_CONF:-/etc/nginx/includes/sd-realip.conf}"
: >"$realip_conf"
if [ -n "$SD_TRUSTED_PROXIES" ]; then
  IFS=', ' read -ra trusted_proxies <<<"$SD_TRUSTED_PROXIES"
  for cidr in "${trusted_proxies[@]}"; do
    [ -z "$cidr" ] && continue
    if [[ ! "$cidr" =~ ^[0-9A-Fa-f.:]+(/[0-9]{1,3})?$ ]]; then
      echo "ERROR: invalid address in SD_TRUSTED_PROXIES: $cidr" >&2
      exit 1
    fi
    echo "set_real_ip_from $cidr;" >>"$realip_conf"
  done
  echo "real_ip_header X-Forwarded-For;" >>"$realip_conf"
  echo "real_ip_recursive on;" >>"$realip_conf"
fi

# Add analytics script, if provided
if [ -z "$INJECT_EXTRA" ]; then
  echo "analytics disabled, injecting blank script"
  echo "" >/usr/share/nginx/html/extra.js
else
  echo "analytics enabled, injecting script"
  echo "$INJECT_EXTRA" >/usr/share/nginx/html/extra.js
fi

# Replace environment-specific settings in index.html.
registration_enabled_escaped=$(escape_sed_replacement "$REGISTRATION_ENABLED")
billing_enabled_escaped=$(escape_sed_replacement "$BILLING_ENABLED")
docs_url_escaped=$(escape_sed_replacement "$DOCS_URL")
sign_up_url_escaped=$(escape_sed_replacement "$SIGN_UP_URL")

if ! sed -i \
  -e "s#registrationenabled=\"\"#registrationenabled=\"$registration_enabled_escaped\"#g" \
  -e "s#billingenabled=\"\"#billingenabled=\"$billing_enabled_escaped\"#g" \
  -e "s#docsurl=\"\"#docsurl=\"$docs_url_escaped\"#g" \
  -e "s#signupurl=\"\"#signupurl=\"$sign_up_url_escaped\"#g" \
  /usr/share/nginx/html/index.html; then
  echo "ERROR: failed to inject frontend settings into index.html" >&2
  exit 1
fi

# Replace canonical URL in standalone docs site and embedded docs site.
# A canonical URL is required to navigate docs without reloading the entire page.
if [ -z "$APP_ORIGIN" ]; then
  echo "no app origin, skipping replacing canonical URL in docs"
else
  sed -i "s#<loc>/#<loc>$APP_ORIGIN/#g" /usr/share/nginx/html/docs/sitemap.xml
  sed -i "s#rel=\"canonical\" href=\"/#rel=\"canonical\" href=\"$APP_ORIGIN/#g" "$(find /usr/share/nginx/html/docs -name '*.html')"
  sed -i "s#<loc>/#<loc>$APP_ORIGIN/#g" /usr/share/nginx/html/docs-embed/sitemap.xml
  sed -i "s#rel=\"canonical\" href=\"/#rel=\"canonical\" href=\"$APP_ORIGIN/#g" "$(find /usr/share/nginx/html/docs-embed -name '*.html')"
fi

mkdir -p /etc/nginx/resolvers/
echo resolver "$(grep -oP '(?<=nameserver\s)[^\s]+' /etc/resolv.conf | awk '{ if ($1 ~ /:/) { printf "[" $1 "] "; } else { printf $1 " "; } }')" valid=10s ipv6=off";" >/etc/nginx/resolvers/resolvers.conf

cat /etc/nginx/resolvers/resolvers.conf

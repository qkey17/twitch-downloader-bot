#!/usr/bin/env bash
set -euo pipefail
base="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
upstream_pid=''
nginx_pid=''
cleanup() {
    if [[ -n "$nginx_pid" ]]; then kill "$nginx_pid" 2>/dev/null || true; wait "$nginx_pid" || true; fi
    if [[ -n "$upstream_pid" ]]; then kill "$upstream_pid" 2>/dev/null || true; wait "$upstream_pid" || true; fi
    rm -rf -- "$tmp"
}
trap cleanup EXIT
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=seventelegram.duckdns.org \
    -addext 'subjectAltName=DNS:seventelegram.duckdns.org' -keyout "$tmp/key" -out "$tmp/cert" >/dev/null 2>&1
cat > "$tmp/nginx.conf" <<EOF
pid $tmp/nginx.pid;
error_log $tmp/error.log;
events { worker_connections 32; }
http {
  access_log off;
  client_body_temp_path $tmp/body;
  proxy_temp_path $tmp/proxy;
  fastcgi_temp_path $tmp/fastcgi;
  uwsgi_temp_path $tmp/uwsgi;
  scgi_temp_path $tmp/scgi;
  include $base/nginx/zones.conf;
  server {
    listen 127.0.0.1:18080;
    server_name seventelegram.duckdns.org;
    include $base/nginx/http-location.conf;
    include $base/nginx/transport-location.conf;
    location / { return 308 https://seventelegram.duckdns.org\$request_uri; }
  }
  server {
    listen 127.0.0.1:18443 ssl;
    server_name seventelegram.duckdns.org;
    ssl_certificate $tmp/cert;
    ssl_certificate_key $tmp/key;
    include $base/nginx/https-location.conf;
    include $base/nginx/transport-location.conf;
    location / { return 200; }
  }
  server {
    listen 127.0.0.1:18443 ssl;
    server_name daremote.duckdns.org;
    ssl_certificate $tmp/cert;
    ssl_certificate_key $tmp/key;
    include $base/nginx/transport-location.conf;
  }
}
EOF
nginx -t -p "$tmp" -c "$tmp/nginx.conf"
python3 -B - "$base" <<'PY' &
import asyncio, sys
sys.path.insert(0, sys.argv[1])
from diagnostics import Endpoint
async def synthetic():
    return {'version': 1, 'synthetic': True}
async def main():
    endpoint = Endpoint(b'A' * 43, synthetic)
    server = await asyncio.start_server(endpoint.handle, '127.0.0.1', 18961)
    async with server:
        await server.serve_forever()
asyncio.run(main())
PY
upstream_pid=$!
nginx -p "$tmp" -c "$tmp/nginx.conf" -g 'daemon off;' &
nginx_pid=$!
sleep 1
url='https://seventelegram.duckdns.org:18443/internal/otinel/v1/diagnostics'
opts=(--noproxy '*' --resolve 'seventelegram.duckdns.org:18443:127.0.0.1' --max-time 4 --silent --show-error)
if curl "${opts[@]}" "$url" >/dev/null 2>&1; then echo 'untrusted TLS accepted'; exit 1; fi
opts+=(--cacert "$tmp/cert" -D "$tmp/response-headers" -o "$tmp/response-body" --write-out '%{http_code}')
status=$(curl "${opts[@]}" "$url")
test "$status" = 401
grep -qi '^Cache-Control: no-store' "$tmp/response-headers"
status=$(curl "${opts[@]}" -H 'Authorization: Bearer wrong-synthetic' "$url")
test "$status" = 401
status=$(curl "${opts[@]}" -H "Authorization: Bearer $(printf 'A%.0s' {1..43})" "$url")
test "$status" = 200
grep -q '"synthetic":true' "$tmp/response-body"
grep -qi '^Content-Type: application/json' "$tmp/response-headers"
status=$(curl --noproxy '*' --resolve 'seventelegram.duckdns.org:18080:127.0.0.1' --max-time 3 --silent --output /dev/null --write-out '%{http_code}' 'http://seventelegram.duckdns.org:18080/internal/otinel/v1/diagnostics')
test "$status" = 404
echo 'Synthetic Nginx/TLS/authorization checks passed'

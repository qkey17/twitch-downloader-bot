#!/usr/bin/env bash
set -euo pipefail
base="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
upstream_pid=''
fixture_pid=''
nginx_pid=''
cleanup() {
    if [[ -n "$nginx_pid" ]]; then kill "$nginx_pid" 2>/dev/null || true; wait "$nginx_pid" || true; fi
    if [[ -n "$upstream_pid" ]]; then kill "$upstream_pid" 2>/dev/null || true; wait "$upstream_pid" || true; fi
    if [[ -n "$fixture_pid" ]]; then kill "$fixture_pid" 2>/dev/null || true; wait "$fixture_pid" || true; fi
    rm -rf -- "$tmp"
}
trap cleanup EXIT
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=seventelegram.duckdns.org \
    -addext 'subjectAltName=DNS:seventelegram.duckdns.org,DNS:daremote.duckdns.org' -keyout "$tmp/key" -out "$tmp/cert" >/dev/null 2>&1
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=seventelegram.duckdns.org \
    -addext 'subjectAltName=DNS:seventelegram.duckdns.org' -keyout "$tmp/untrusted-key" -out "$tmp/untrusted-cert" >/dev/null 2>&1
# Preserve production maps, rate limits and log format. Only substitute the
# disposable listener ports and filesystem paths in the isolated runner.
sed -e 's/:443" /:18443" /' -e 's/:80" /:18080" /' -e 's/:9443" /:19443" /' \
    "$base/nginx/transport-edge.conf" > "$tmp/transport-edge.conf"
sed "s|/var/log/nginx/otinel-transport-edge.jsonl|$tmp/edge.jsonl|" \
    "$base/nginx/transport-access-log.conf" > "$tmp/transport-access-log.conf"
sed "s|/etc/nginx/otinel/transport-access-log.conf|$tmp/transport-access-log.conf|" \
    "$base/nginx/transport-location.conf" > "$tmp/transport-location.conf"
sed -e 's/listen 9443 ssl;/listen 127.0.0.1:19443 ssl;/' \
    -e "s|/etc/letsencrypt/live/7tg-editor/fullchain.pem|$tmp/cert|" \
    -e "s|/etc/letsencrypt/live/7tg-editor/privkey.pem|$tmp/key|" \
    -e "s|/etc/nginx/otinel/transport-|$tmp/transport-|" \
    "$base/nginx/invalid-tls-server.conf.example" > "$tmp/tls-valid.conf"
sed -e "s|ssl_certificate $tmp/cert;|ssl_certificate $tmp/untrusted-cert;|" \
    -e "s|ssl_certificate_key $tmp/key;|ssl_certificate_key $tmp/untrusted-key;|" \
    "$tmp/tls-valid.conf" > "$tmp/tls-invalid.conf"
cp "$tmp/tls-valid.conf" "$tmp/tls-active.conf"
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
  include $tmp/transport-edge.conf;
  server {
    listen 127.0.0.1:18080;
    server_name seventelegram.duckdns.org;
    include $base/nginx/http-location.conf;
    include $tmp/transport-access-log.conf;
    include $tmp/transport-location.conf;
    location / { return 308 https://seventelegram.duckdns.org\$request_uri; }
  }
  server {
    listen 127.0.0.1:18443 ssl;
    server_name seventelegram.duckdns.org;
    ssl_certificate $tmp/cert;
    ssl_certificate_key $tmp/key;
    include $base/nginx/https-location.conf;
    include $tmp/transport-access-log.conf;
    include $tmp/transport-location.conf;
    location / { return 200; }
  }
  server {
    listen 127.0.0.1:18443 ssl;
    server_name daremote.duckdns.org;
    ssl_certificate $tmp/cert;
    ssl_certificate_key $tmp/key;
    include $tmp/transport-access-log.conf;
    include $tmp/transport-location.conf;
  }
  include $tmp/tls-active.conf;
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
python3 -B "$base/transport_fixture.py" > "$tmp/upstream.jsonl" &
fixture_pid=$!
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

# Actual edge logging, including rejections that never reach the fixture.
prefix='/internal/otinel-test/v1/'
primary='https://seventelegram.duckdns.org:18443'
secondary='https://daremote.duckdns.org:18443'
plain='http://seventelegram.duckdns.org:18080'
tls='https://seventelegram.duckdns.org:19443'
synthetic='Bearer otinel-synthetic-transport-v1'
transport=(--noproxy '*' --resolve 'seventelegram.duckdns.org:18443:127.0.0.1'
    --resolve 'daremote.duckdns.org:18443:127.0.0.1'
    --resolve 'seventelegram.duckdns.org:18080:127.0.0.1'
    --resolve 'seventelegram.duckdns.org:19443:127.0.0.1'
    --max-time 4 --silent --show-error --output /dev/null --write-out '%{http_code}')
expect_status() {
    local expected=$1
    shift
    local actual
    actual=$(curl "${transport[@]}" "$@")
    test "$actual" = "$expected"
}
expect_status 302 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$primary$prefix"same
expect_status 200 --cacert "$tmp/cert" "$primary$prefix"same-target
expect_status 302 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$primary$prefix"cross
expect_status 302 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$primary$prefix"downgrade
expect_status 429 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$primary$prefix"same-target
expect_status 200 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$secondary$prefix"cross-target
expect_status 200 -H 'Authorization: bearer otinel-synthetic-transport-v1' "$plain$prefix"http-target

# Same TLS address, port, path and upstream through valid-invalid-valid phases.
# The CI client explicitly trusts the first disposable certificate; the actual
# Serverless acceptance requires publicly valid TLS instead.
tls_url="$tls$prefix"invalid-tls-target
expect_status 200 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$tls_url"
switch_tls() {
    local variant=$1 certificate=$2
    cp "$tmp/tls-$variant.conf" "$tmp/tls-active.conf"
    nginx -t -p "$tmp" -c "$tmp/nginx.conf"
    kill -HUP "$nginx_pid"
    local expected seen
    expected=$(openssl x509 -in "$certificate" -noout -fingerprint -sha256)
    for _ in {1..30}; do
        seen=$(timeout 2 openssl s_client -connect 127.0.0.1:19443 -servername seventelegram.duckdns.org </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256 2>/dev/null || true)
        if [[ "$seen" == "$expected" ]]; then return 0; fi
        sleep .1
    done
    return 1
}
switch_tls invalid "$tmp/untrusted-cert"
expect_status 200 --cacert "$tmp/untrusted-cert" -H "Authorization: $synthetic" "$tls_url"
rc=0
curl "${transport[@]}" --cacert "$tmp/cert" -H "Authorization: $synthetic" "$tls_url" >/dev/null 2>&1 || rc=$?
test "$rc" = 60 # certificate validation failure, not connection failure
switch_tls valid "$tmp/cert"
expect_status 200 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$tls_url"

# The upstream rejects queries and later becomes unreachable. Both requests
# must nevertheless be visible in the edge log, without the query or token.
expect_status 502 --cacert "$tmp/cert" -H 'Authorization: Bearer private-synthetic-value' \
    "$secondary$prefix"'cross-target?private-query-value=example'
kill "$fixture_pid"
wait "$fixture_pid" || true
fixture_pid=''
expect_status 502 --cacert "$tmp/cert" -H "Authorization: $synthetic" "$secondary$prefix"cross-target

python3 -B - "$tmp" <<'PY'
import json, sys, time
from pathlib import Path
p = Path(sys.argv[1])
main = 'https://seventelegram.duckdns.org'
cross = 'https://daremote.duckdns.org'
plain = 'http://seventelegram.duckdns.org'
tls = 'https://seventelegram.duckdns.org:9443'
def row(route, origin, result, present=True, matches=True):
    return dict(route=route, origin=origin, result=result,
                authorization_present=present, authorization_matches=matches)
expected = [
    row('same', main, 'upstream_302'),
    row('same-target', main, 'upstream_200', False, False),
    row('cross', main, 'upstream_302'),
    row('downgrade', main, 'upstream_302'),
    row('same-target', main, 'rate_limited'),
    row('cross-target', cross, 'upstream_200'),
    row('http-target', plain, 'upstream_200', True, False),
    row('invalid-tls-target', tls, 'upstream_200'),
    row('invalid-tls-target', tls, 'upstream_200'),
    row('invalid-tls-target', tls, 'upstream_200'),
    row('cross-target', cross, 'upstream_failed', True, False),
    row('cross-target', cross, 'upstream_failed'),
]
for _ in range(20):
    raw = (p/'edge.jsonl').read_text()
    if len(raw.splitlines()) >= len(expected):
        break
    time.sleep(.1)
assert [json.loads(line) for line in raw.splitlines()] == expected, 'edge result mismatch'
upstream_raw = (p/'upstream.jsonl').read_text()
upstream = [json.loads(line) for line in upstream_raw.splitlines()]
assert [event['route'] for event in upstream] == [x['route'] for x in expected if x['result'].startswith('upstream_') and x['result'] != 'upstream_failed']
assert all(set(x) == {'route', 'received', 'authorization_present', 'authorization_matches'} for x in upstream)
assert not any(value in raw + upstream_raw for value in ('private-synthetic-value', 'private-query-value', 'otinel-synthetic-transport-v1', 'Authorization:', '127.0.0.1'))
print('Edge privacy, rate-limit and upstream-failure evidence; same-address TLS controls passed')
PY

# Reverse Proxy & HTTPS Guide (`deploy/proxy/`)

`google-lm` binds `127.0.0.1:8000` by default (`GLM_HOST=127.0.0.1`, `GLM_PORT=8000`). Put a reverse proxy or tunnel in front of it when exposing the workspace over HTTPS.

## Application Environment (`~/.config/google-lm/service.env`)

Set the external URL and trusted proxy addresses in `~/.config/google-lm/service.env`:

```ini
GLM_HOST="127.0.0.1"
GLM_PORT="8000"
GLM_PUBLIC_URL="https://notebooks.example.com"
GLM_TRUSTED_PROXIES="127.0.0.1,::1"
```

- `GLM_TRUSTED_PROXIES` accepts comma-separated IPv4/IPv6 addresses or CIDR blocks (for example `127.0.0.1,::1,172.16.0.0/12`).
- `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host` are honoured **only** when the TCP connection comes from a peer in `GLM_TRUSTED_PROXIES`. Untrusted peers cannot spoof client IPs in `audit_log` or alter connection URLs.
- Every `text/event-stream` response automatically carries `X-Accel-Buffering: no` and `Cache-Control: no-cache`.

---

## 1. Caddy (`deploy/proxy/Caddyfile`)

[Caddyfile](./Caddyfile) configures:
- Automatic HTTPS certificate provisioning and renewal.
- `flush_interval -1` so SSE token streams (`/api/v1/*`, `/mcp`, `/v1/chat/completions`) are flushed immediately.
- `request_body { max_size 100MB }` to match `GLM_MAX_UPLOAD_MB`.
- `read_timeout 600s` and `write_timeout 600s` so slow CLI-model answers and large Joplin WebDAV uploads complete without timeout.
- Transparent forwarding of all WebDAV methods (`PROPFIND`, `MKCOL`, `PUT`, `GET`, `DELETE`, `MOVE`, `LOCK`, `UNLOCK`) on `/dav/<notebook>`.

```bash
GLM_SITE_ADDRESS=notebooks.example.com GLM_UPSTREAM=127.0.0.1:8000 \
  caddy run --config deploy/proxy/Caddyfile
```

---

## 2. nginx (`deploy/proxy/nginx.conf`)

[nginx.conf](./nginx.conf) configures:
- TLS 1.2/1.3 and HTTP-to-HTTPS redirect.
- `proxy_http_version 1.1`, `proxy_buffering off`, `proxy_request_buffering off`, and `chunked_transfer_encoding on` for unbuffered SSE streaming.
- `proxy_read_timeout 600s` and `proxy_send_timeout 600s` for long-running model answers.
- `client_max_body_size 100m` for document uploads and Joplin attachment sync.
- `Host`, `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host` headers.

```bash
sudo cp deploy/proxy/nginx.conf /etc/nginx/conf.d/google-lm.conf
sudo nginx -t && sudo systemctl reload nginx
```

---

## 3. Cloudflare Tunnel (`deploy/proxy/cloudflared.yml`)

[cloudflared.yml](./cloudflared.yml) connects `http://127.0.0.1:8000` to Cloudflare without opening inbound firewall ports:
- `connectTimeout: 30s` and `noHappyEyeballs: true` for reliable local loopback connections.
- `disableChunkedEncoding: false` so chunked SSE streams flow continuously.

### Required Cloudflare Dashboard Settings

1. **Unbuffered SSE Streaming (`/api/v1/*`, `/mcp*`, `/v1/*`)**:
   - In **Caching → Configuration**, set **Caching Level** to **Standard** (or create a Cache Rule for `notebooks.example.com` with **Bypass cache**). `google-lm` sends `Cache-Control: no-cache` and `X-Accel-Buffering: no` on all SSE streams.
   - Ensure **Speed → Optimization → Content Optimization → Rocket Loader** and **Auto Minify** are **Off** for the hostname so event streams are never rewritten or buffered.
2. **Joplin WebDAV Methods (`/dav/*`)**:
   - In **Security → WAF → Managed Rules**, if **Cloudflare OWASP Core Ruleset** blocks WebDAV methods (`PROPFIND`, `MKCOL`, `MOVE`, `LOCK`, `UNLOCK`), add a **WAF Custom Rule / Exception** for URI path starting with `/dav/` to allow WebDAV methods and `application/xml` / `application/octet-stream` payloads.
   - Note that Cloudflare Free plan limits single HTTP request bodies to 100 MB, which matches the default `GLM_MAX_UPLOAD_MB=100`.

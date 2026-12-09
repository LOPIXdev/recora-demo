# RECORA Demo

RECORA prepares lecture audio and optional photos for transcription, analysis and
study. This public showcase uses the original LOPIX processing engine and interface
from [RECORA SP1](https://github.com/LOPIXdev/recora/commit/3f67e250478b96db69b2cdeaa05487eed2d58858).
The Wave Basics sample generates an 18-second recording of synthesized tones and a
fictional, timestamped slide. It goes through the same processing and export engine
as visitor uploads. The 41-minute example on the home page illustrates multi-part timing.

## Run locally

Use Python 3.12 and an updated native FFmpeg distribution that includes ffprobe on
PATH. Install `requirements.txt` into a virtual environment and start the public app
on loopback. For PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:RECORA_DEMO_SECURE_COOKIE = "0"
.\.venv\Scripts\python.exe -m uvicorn app.demo:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers --limit-concurrency 32
```

Open [the local demo](http://localhost:8000). `/health` reports that the HTTP process
is alive. `/ready` checks tool availability and whether the service can use its
temporary storage. Failed startup checks or failed cleanup keep readiness red.

### Simulate the production prefix locally

`tests/prefix_proxy.py` stands in for the Cloudflare route: it strips the public
prefix, removes client-supplied forwarding headers, adds the shared secret and
streams bodies. Run the backend with the production-style settings (plain HTTP,
so secure cookies are off) and put the proxy in front of it:

```powershell
$env:RECORA_DEMO_SECURE_COOKIE = "0"
$env:RECORA_DEMO_BASE_PATH = "/live/recora-demo"
$env:RECORA_DEMO_ORIGIN = "http://127.0.0.1:8100"
$env:RECORA_DEMO_PROXY_SECRET = "local-only-secret-0123456789abcdef0123456789"
.\.venv\Scripts\python.exe -m uvicorn app.demo:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
# In a second terminal, with the same RECORA_DEMO_PROXY_SECRET:
.\.venv\Scripts\python.exe tests/prefix_proxy.py --listen 8100 --upstream 127.0.0.1:8000 --prefix /live/recora-demo
```

Open `http://127.0.0.1:8100/live/recora-demo/`. Requests straight to port 8000 are
refused with 403 (except `/health`). Unset the three `RECORA_DEMO_*` variables
above to return to root-path localhost operation.

## Deploy behind HTTPS

Build the Debian-based image from a fresh pull and package index so the FFmpeg
build includes distribution security fixes. Assign a dedicated disk-backed,
quota-limited temporary volume writable by UID/GID 10001. Exclude it from backups
and keep public ingress on an HTTPS reverse proxy. Start one worker and one replica
per deployment. The app takes an exclusive lock on its storage root and its
session, rate and concurrency counters are process-local.

```sh
docker build --pull --no-cache -t recora-demo .
docker run --rm --name recora-demo \
  --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --cpus=1 --memory=512m --memory-swap=512m --pids-limit=64 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=32m \
  --mount type=volume,source=recora-demo-temp,target=/var/lib/recora \
  -e RECORA_DEMO_ORIGIN=https://projects.lopix.dev \
  -e RECORA_DEMO_BASE_PATH=/live/recora-demo \
  -e RECORA_DEMO_PROXY_SECRET \
  -p 127.0.0.1:8000:8000 recora-demo
```

Provision the volume's actual quota separately. Allow at least 3 GiB plus
filesystem overhead for the defaults. The container's default command serves
`app.demo:app` with one Uvicorn worker, an HTTP concurrency cap and access logging
disabled. It listens on `$PORT` when the host assigns one (Render does) and on 8000
otherwise. On a managed platform, apply equivalent CPU, memory, process, and disk
limits and restrict outbound networking when available. Keep the service
identity and its writable volume free of production credentials and other data.
The imported `app.main:app` is the private application used by the original tests.

## Public URL, base path and reverse proxy

The public entry point is `https://projects.lopix.dev/live/recora-demo/`. A
Cloudflare Worker route removes `/live/recora-demo` and forwards the rest to this
backend, so **backend routes stay rooted at `/`** and there are no duplicate
prefixed routes. The browser origin and the base path are separate settings.

| Variable | Production value | Meaning |
| --- | --- | --- |
| `RECORA_DEMO_ORIGIN` | `https://projects.lopix.dev` | Exact browser origin (scheme, host, optional port; no path). Mutating requests whose `Origin` differs are rejected. |
| `RECORA_DEMO_BASE_PATH` | `/live/recora-demo` | Public path prefix. Empty (default) serves from the site root for localhost. |
| `RECORA_DEMO_PROXY_SECRET` | random secret, 32-256 printable ASCII characters | Shared secret the Worker sends as `X-Recora-Proxy-Secret`. Set it as a hosting secret; never commit it. |
| `RECORA_DEMO_SECURE_COOKIE` | `1` (default) | Keep enabled in production. |
| `PORT` | provided by the host | Listening port; 8000 when unset. |

Generate a secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
With the secret set, the backend rejects (403, no hint) every request that does not
carry exactly one matching `X-Recora-Proxy-Secret` header, compared in constant time.
The only exception is `GET`/`HEAD /health`, which returns `{"status":"ok"}`. With
`RECORA_DEMO_BASE_PATH` set and secure cookies enabled, startup fails unless the
secret is set, so a prefixed production deployment cannot run without the proxy gate.
Without a secret (local use) no header is required.

**Worker forwarding contract.** For every request under `/live/recora-demo/` the
Worker must:

1. Strip the `/live/recora-demo` prefix and keep the query string untouched. Redirect
   `/live/recora-demo` to `/live/recora-demo/`.
2. Overwrite (`headers.set`, never append) `X-Recora-Proxy-Secret` from a Worker secret.
3. Delete client-supplied `X-Forwarded-*`, `Forwarded`, `X-Real-IP` and
   `X-Recora-*` headers, then set `X-Recora-Client-IP` from `CF-Connecting-IP`. The
   backend reads that header only on requests that already passed the secret check;
   otherwise it uses the TCP peer. Without it every visitor shares one rate-limit bucket.
4. Pass method, `Origin`, `Sec-Fetch-Site`, `Cookie`, `Content-Range` and
   `X-Chunk-SHA256` headers and stream request and response bodies (pass the original
   `Request` through; do not read it into memory or transform responses).
5. Use `redirect: "manual"` and bypass the Cloudflare cache for this route.

Add this to `lopix-projects-router` (the other routes stay as they are). Store the
two values with `wrangler secret put RECORA_PROXY_SECRET` and
`wrangler secret put RECORA_BACKEND_ORIGIN` (for example `https://recora-demo.onrender.com`):

```js
const RECORA_PREFIX = "/live/recora-demo";

async function recoraDemo(request, env) {
  const url = new URL(request.url);
  if (url.pathname === RECORA_PREFIX) {
    return Response.redirect(`${url.origin}${RECORA_PREFIX}/${url.search}`, 308);
  }
  const target = new URL(env.RECORA_BACKEND_ORIGIN);
  target.pathname = url.pathname.slice(RECORA_PREFIX.length); // keeps the leading "/"
  target.search = url.search;
  const upstream = new Request(target, request);              // streams the body
  for (const name of [...upstream.headers.keys()]) {
    if (/^(x-forwarded-|x-recora-|forwarded$|x-real-ip$|cf-connecting-ip$)/i.test(name)) upstream.headers.delete(name);
  }
  upstream.headers.set("X-Recora-Proxy-Secret", env.RECORA_PROXY_SECRET);
  const client = request.headers.get("CF-Connecting-IP");
  if (client) upstream.headers.set("X-Recora-Client-IP", client);
  return fetch(upstream, { redirect: "manual", cf: { cacheTtl: 0, cacheEverything: false } });
}

// In the router's fetch(): if (url.pathname === RECORA_PREFIX || url.pathname.startsWith(RECORA_PREFIX + "/")) return recoraDemo(request, env);
```

Set the hosting health check to `/health`. The container's own `HEALTHCHECK` calls
`/ready` with the secret read from its environment. `/ready` stays behind the proxy
secret because it reports internal check names.

**Cookies and shared origin.** The session cookie is `__Host-recora` (Secure,
HttpOnly, SameSite=Strict, `Path=/`, no `Domain`). The `__Host-` rules require
`Path=/`, so the browser also sends it to the other portfolio demos on
`projects.lopix.dev`, and a sibling app at the same origin can make same-origin
requests to this one and replace or clear the cookie. Paths are not a browser
security boundary: all applications at the origin must be trusted, and none should
host user-supplied script. Origin validation stops requests from other sites, not
from a sibling path. The Worker can strip `__Host-recora` from requests it forwards
to other apps. Browser `localStorage` is also shared by origin; the saved-upload key
is namespaced by base path and holds only an upload ID and a file fingerprint.
Authorization always depends on the cookie, never on a URL or stored ID.

Set `RECORA_DEMO_ORIGIN` to the exact HTTPS browser origin. Leave secure cookies
enabled. The proxy should preserve the browser's `Origin` and `Sec-Fetch-Site`
headers, cap request bodies at the configured chunk size, enforce connection and
upload timeouts, and allow at least 120 seconds for a processing response. Disable
request-body and cookie logging. Responses carry `Cache-Control: no-store`; do not
override it at the edge. Uvicorn runs with proxy headers disabled so a visitor
cannot choose its address with `X-Forwarded-For`.

Before opening the demo publicly, verify tool versions from the built container,
resource limits under parallel load, readiness through the proxy, Secure cookie
handling, two-visitor download isolation, cleanup after termination and restart,
and, through the real public URL: the page and assets load under the prefix,
the sample processes, a chunked upload completes, Part ZIP and full-archive
downloads work, **Clear demo session** returns to the prefixed home page, direct
requests to the backend URL (without the secret) are refused, and the backend host
never appears in redirects. See [Debian's maintained FFmpeg package](https://packages.debian.org/trixie/ffmpeg)
and the [FFmpeg release page](https://ffmpeg.org/download.html) for update tracking.

## Limits and storage

Integer settings use the units specified below. The upload page displays the
effective media limits and retention period. The default contract is one lecture
or staged upload per browser session.

| Setting | Default |
| --- | --- |
| `RECORA_DEMO_DATA_DIR` | Local `data`, or `/var/lib/recora` in Docker |
| `RECORA_DEMO_AUDIO_BYTES` / `RECORA_DEMO_AUDIO_SECONDS` | 50,331,648 bytes (48 MiB) / 1,800 seconds |
| `RECORA_DEMO_PHOTO_COUNT` / `RECORA_DEMO_PHOTO_BYTES` / `RECORA_DEMO_PHOTOS_BYTES` | 6 / 4,194,304 bytes each / 12,582,912 bytes total |
| `RECORA_DEMO_CHUNK_BYTES` | 2,097,152 bytes (2 MiB) |
| `RECORA_DEMO_MAX_SESSIONS` / `RECORA_DEMO_PROCESSING` | 6 open sessions / 1 processing operation |
| `RECORA_DEMO_PROCESSING_SECONDS` | 90-second shared FFmpeg/ffprobe budget per processing request |
| `RECORA_DEMO_RETENTION_SECONDS` / `RECORA_DEMO_SWEEP_SECONDS` | 3,600 / 30 seconds |
| `RECORA_DEMO_SESSION_BYTES` / `RECORA_DEMO_STORAGE_BYTES` | 536,870,912 bytes per session / 3,221,225,472 bytes reserved globally |
| `RECORA_DEMO_REQUESTS_PER_MINUTE` / `RECORA_DEMO_SESSIONS_PER_MINUTE` | 180 protected requests per address and session / 3 new sessions per address |
| `RECORA_DEMO_SECURE_COOKIE` / `RECORA_DEMO_ORIGIN` | 1 / configure the HTTPS origin (no path) |
| `RECORA_DEMO_BASE_PATH` / `RECORA_DEMO_PROXY_SECRET` | empty (site root) / unset (no proxy gate); see the public URL section |
| `RECORA_DEMO_FFMPEG` / `RECORA_DEMO_FFPROBE` | `ffmpeg` / `ffprobe` on PATH |

The public upload accepts single-stream mono or stereo M4A (AAC/ALAC), MP3,
PCM WAV or AAC at 8–48 kHz. It accepts single-frame JPG and PNG photos up to
16 megapixels. Chunk size, digests, file type, decoded duration and audio
properties are checked before assets are published. The server also caps
tool output and diagnostics, reserves storage for copies and archives, and
limits attempts to 16 processing requests per session. A full session or
storage budget can require a smaller upload or a fresh session.

The server stores originals and exports in an isolated directory while the
session is active. Ownership uses a separate random HttpOnly, SameSite=Strict
cookie. Paths and lecture IDs alone confer no access. Completed processing
steps are reused for duplicate requests. Upload chunks can resume with the same
file selections and browser session. Failed processing can be retried within that
session when the engine marks the step retryable.

Expiry is measured from session creation. New access stops at expiry, and
the next sweep deletes expired media once active requests release their
storage. **Clear demo session** deletes its server-side directory and removes
the browser's upload-resume reference. At startup the service removes any
owned directories left by an earlier process, including interrupted uploads.
Uploads are processed on the hosted server. Share only permitted media and
keep confidential data outside the demo.

## Verify

```sh
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -q
```

The tests synthesize media locally. [Manifest schemas](docs/MANIFEST_SCHEMA.md)
and [archive layout](docs/ARCHIVE_FORMAT.md) describe the export format carried
over from RECORA.

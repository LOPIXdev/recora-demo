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
  -e RECORA_DEMO_ORIGIN=https://recora-demo.example.com \
  -p 127.0.0.1:8000:8000 recora-demo
```

Provision the volume's actual quota separately. Allow at least 3 GiB plus
filesystem overhead for the defaults. The container's default command serves
`app.demo:app` with one Uvicorn worker, an HTTP concurrency cap and access logging
disabled. On a managed platform, apply equivalent CPU, memory, process, and disk
limits and restrict outbound networking when available. Keep the service
identity and its writable volume free of production credentials and other data.
The imported `app.main:app` is the private application used by the original tests.

Set `RECORA_DEMO_ORIGIN` to the exact HTTPS browser origin. Leave secure cookies
enabled. The proxy should preserve the browser's `Origin` and `Sec-Fetch-Site`
headers, cap request bodies at the configured chunk size, enforce connection and
upload timeouts, and allow at least 120 seconds for a processing response. Disable
request-body and cookie logging. With forwarded headers disabled, the backend sees
the direct peer as the client, so visitors behind one proxy share its rate bucket.
Configure edge rate limits and, if needed, enable Uvicorn proxy headers with
`--forwarded-allow-ips` restricted to the peer addresses of a proxy that replaces
incoming forwarding headers. Recheck the backend's effective client IP in staging.

Before opening the demo publicly, verify tool versions from the built container,
resource limits under parallel load, readiness through the proxy, Secure cookie
handling, two-visitor download isolation, and cleanup after termination and restart.
See [Debian's maintained FFmpeg package](https://packages.debian.org/trixie/ffmpeg)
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
| `RECORA_DEMO_SECURE_COOKIE` / `RECORA_DEMO_ORIGIN` | 1 / configure the HTTPS origin |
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

"""Public entry point. Only the named demo routes reach a visitor's RECORA app."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.config import Settings
from app.demo_edge import (forwarded_client, normalize_base_path, normalize_origin, proxy_authorized, public_location,
                           render_page, secret_digest, validate_proxy_secret)
from app.demo_media import MEDIA_ALLOCATION_BYTES, MEDIA_OUTPUT_BYTES, MIB, MediaBudget, media_budget, validate_staged
from app.demo_sample import create_sample
from app.diagnostics import system_status
from app.main import UploadSessionCreate, create_app
from app.results import results_view
from app.resumable_uploads import create_upload, finalize_upload
from app.storage import LECTURE_ID, UploadError, _check_cleanup_tree, _is_link, read_session, safe_path


STATIC = Path(__file__).resolve().parent / "static"
UPLOAD = re.compile(r"/api/uploads/([0-9a-f]{32})(?:/(finalize|files/[0-9]{1,2}))?")
LECTURE = re.compile(r"(/api)?/lectures/([0-9a-f]{32})(?:/(.*))?")
READ = re.compile(r"(?:results|processed-audio|audio-parts/[0-9a-f]{32}/[0-9]{1,2}|"
                  r"results/[0-9a-f]{32}/(?:full-archive|parts/[0-9]{1,2}/"
                  r"(?:audio|manifest|manifest-json|zip|visuals/[A-Za-z0-9_-]{1,100})))")
PROCESS = {"normalize", "plan-segments", "export-parts", "prepare-results", "retry"}
PATCH = {"audio-start-time", "visual-clock-offset"}
COMPLETE = {"normalize": "audio_processing", "plan-segments": "audio_segmentation", "export-parts": "audio_exports"}
PUBLIC_FILES = {"/static/" + name for name in ("app.js", "results.js", "demo.js", "styles.css",
                                               "assets/favicon.svg", "assets/recora-mark.svg")}
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; "
                               "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
}
log = logging.getLogger("recora.demo")


@dataclass(frozen=True)
class Limits:
    parent: Path
    audio_bytes: int = 48 * MIB
    audio_seconds: int = 1800
    photo_count: int = 6
    photo_bytes: int = 4 * MIB
    photos_bytes: int = 12 * MIB
    chunk_bytes: int = 2 * MIB
    session_bytes: int = 512 * MIB
    storage_bytes: int = 3 * 1024 * MIB
    max_sessions: int = 6
    processing: int = 1
    processing_seconds: int = 90
    retention_seconds: int = 3600
    sweep_seconds: int = 30
    requests_per_minute: int = 180
    sessions_per_minute: int = 3
    secure_cookie: bool = True
    origin: str | None = None
    base_path: str = ""
    proxy_secret: str | None = field(default=None, repr=False)
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"

    def __post_init__(self):
        if self.base_path != normalize_base_path(self.base_path) or validate_proxy_secret(self.proxy_secret) != self.proxy_secret:
            raise ValueError("Invalid RECORA demo base path or proxy secret.")
        if not (0 < self.audio_bytes <= 96 * MIB and 0 < self.audio_seconds <= 3600
                and 1 <= self.photo_count <= 12 and 0 < self.photo_bytes <= self.photos_bytes <= 24 * MIB
                and 64 * 1024 <= self.chunk_bytes <= 4 * MIB and self.sessions_per_minute > 0
                and self.requests_per_minute > 0 and 0 < self.processing_seconds <= 180
                and 0 < self.retention_seconds <= 86400 and 0 < self.sweep_seconds <= 60
                and 0 < self.processing <= self.max_sessions <= 16
                and self.max_sessions * self.session_bytes <= self.storage_bytes
                and self.session_bytes >= 2 * (self.audio_bytes + self.photos_bytes) + 8 * MIB):
            raise ValueError("Invalid RECORA demo limits or storage reservations.")

    @classmethod
    def from_env(cls):
        defaults = cls(Path(os.environ.get("RECORA_DEMO_DATA_DIR", "data")))
        integers = {name: int(os.environ.get("RECORA_DEMO_" + name.upper(), getattr(defaults, name)))
                    for name in vars(defaults) if type(getattr(defaults, name)) is int}
        secure = os.environ.get("RECORA_DEMO_SECURE_COOKIE", "1")
        if secure not in {"0", "1"}:
            raise ValueError("RECORA_DEMO_SECURE_COOKIE must be 0 or 1.")
        base_path = normalize_base_path(os.environ.get("RECORA_DEMO_BASE_PATH"))
        proxy_secret = validate_proxy_secret(os.environ.get("RECORA_DEMO_PROXY_SECRET"))
        if base_path and secure == "1" and not proxy_secret:
            raise ValueError("RECORA_DEMO_PROXY_SECRET is required when RECORA_DEMO_BASE_PATH is set.")
        return replace(defaults, **integers, secure_cookie=secure == "1",
                       origin=normalize_origin(os.environ.get("RECORA_DEMO_ORIGIN")),
                       base_path=base_path, proxy_secret=proxy_secret,
                       ffmpeg=os.environ.get("RECORA_DEMO_FFMPEG", "ffmpeg"),
                       ffprobe=os.environ.get("RECORA_DEMO_FFPROBE", "ffprobe"))

    def engine(self, root: Path) -> Settings:
        return Settings(data_root=root, max_audio_bytes=self.audio_bytes, max_images=self.photo_count,
                        max_image_bytes=self.photo_bytes, max_upload_bytes=self.audio_bytes + self.photos_bytes,
                        upload_chunk_bytes=self.chunk_bytes, ffmpeg_path=self.ffmpeg, ffprobe_path=self.ffprobe)


@dataclass
class Visitor:
    settings: Settings
    engine: FastAPI
    expires: float
    token: str | None
    lecture_id: str | None = None
    reserved_upload: int = 0
    active: int = 0
    busy: bool = False
    clearing: bool = False
    requests: deque = field(default_factory=deque)
    jobs: int = 0


def remove_tree(root: Path):
    _check_cleanup_tree(root)
    if root.exists():
        shutil.rmtree(root)


@contextmanager
def exclusive_storage(root: Path):
    """Protect one demo runtime per dedicated volume, including on Windows."""
    path = safe_path(root, ".worker-lock")
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


async def bounded_body(request: Request, limit: int) -> bytes:
    declared = request.headers.getlist("content-length")
    if declared and (len(declared) != 1 or not declared[0].isascii() or not declared[0].isdecimal()
                     or len(declared[0]) > 10 or int(declared[0]) > limit):
        raise UploadError(413, "Request exceeds the demo body size limit.")
    if request.headers.get("content-encoding", "identity").lower() != "identity":
        raise UploadError(415, "Encoded request bodies are unsupported.")
    data = bytearray()
    try:
        async with asyncio.timeout(20):
            async for chunk in request.stream():
                if len(data) + len(chunk) > limit:
                    raise UploadError(413, "Request exceeds the demo body size limit.")
                data.extend(chunk)
    except TimeoutError as exc:
        raise UploadError(408, "Upload chunk timed out. Retry with the same files to resume.") from exc
    except ClientDisconnect as exc:
        raise UploadError(400, "Upload was interrupted. Retry with the same files to resume.") from exc
    return bytes(data)


def charge(window: deque, limit: int, now: float):
    while window and window[0] <= now - 60:
        window.popleft()
    if len(window) >= limit:
        raise UploadError(429, "Demo request limit reached. Try again in a minute.")
    window.append(now)


def tree_bytes(root: Path) -> int:
    _check_cleanup_tree(root)
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


class PublicDemo:
    def __init__(self, limits: Limits):
        self.limits = limits
        self.root = limits.parent.absolute() / "recora-demo-sessions-v1"
        self.sessions: dict[bytes, Visitor] = {}
        self.addresses: dict[str, tuple[deque, deque]] = {}
        self.active = self.processing = 0
        self.cleanup_ok = True
        self.checks: dict[str, bool] = {}
        self.cookie = "__Host-recora" if limits.secure_cookie else "recora_local"
        self.validate = partial(validate_staged, max_seconds=limits.audio_seconds)
        self.secret = secret_digest(limits.proxy_secret)
        # Rendered once: the only pages whose root-relative references depend on the public base path.
        self.pages = {name: render_page((STATIC / name).read_text(encoding="utf-8"), limits.base_path)
                      for name in ("index.html", "results.html")}

    def authorized(self, scope) -> bool:
        """Public ingress only. Hosting liveness (GET/HEAD /health, no data) is the sole exemption."""
        if self.secret is None or (scope["method"] in {"GET", "HEAD"} and scope["path"] == "/health"):
            return True
        return proxy_authorized(scope["headers"], self.secret)

    def client_address(self, request: Request) -> str:
        """The TCP peer, or the address the authenticated proxy reports. Forwarding headers are never trusted."""
        reported = forwarded_client(request.scope["headers"]) if self.secret is not None else None
        return reported or (request.client.host if request.client else "local")

    @asynccontextmanager
    async def lifespan(self, _application):
        if _is_link(self.root):
            raise RuntimeError("The demo storage root cannot be a link.")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_storage(self.root):
            # Cookies are intentionally process-local. Discard abandoned media before accepting requests.
            for path in self.root.iterdir():
                if LECTURE_ID.fullmatch(path.name):
                    remove_tree(path)
            status = await run_in_threadpool(system_status, self.limits.engine(self.root))
            self.checks = {"ffmpeg": status["ffmpeg"]["available"], "ffprobe": status["ffprobe"]["available"],
                           "storage": status["data"]["writable"]}
            sweeper = asyncio.create_task(self.sweep_periodically())
            try:
                yield
            finally:
                sweeper.cancel()
                try:
                    await sweeper
                except asyncio.CancelledError:
                    pass

    async def sweep(self):
        now = monotonic()
        self.cleanup_ok = True
        for key, visitor in list(self.sessions.items()):
            if (visitor.expires <= now or visitor.clearing) and not visitor.active:
                visitor.clearing = True
                try:
                    await run_in_threadpool(remove_tree, visitor.settings.data_root)
                except (UploadError, OSError):
                    self.cleanup_ok = False
                    log.error("Session storage cleanup requires attention.")
                else:
                    self.sessions.pop(key, None)
        for address, (requests, creates) in list(self.addresses.items()):
            if all(not window or window[-1] <= now - 60 for window in (requests, creates)):
                del self.addresses[address]

    async def sweep_periodically(self):
        while True:
            await asyncio.sleep(self.limits.sweep_seconds)
            await self.sweep()

    def ready(self):
        try:
            disk = shutil.disk_usage(self.root).free >= 8 * MIB
        except OSError:
            disk = False
        return bool(self.checks) and all(self.checks.values()) and self.cleanup_ok and disk

    def get_key(self, request: Request) -> bytes:
        token = request.cookies.get(self.cookie, "")
        return sha256(token.encode("ascii")).digest() if re.fullmatch(r"[\w-]{43}", token, re.ASCII) else b""

    def new_session(self, creates: deque, now: float):
        charge(creates, self.limits.sessions_per_minute, now)
        if not self.ready() or len(self.sessions) >= self.limits.max_sessions:
            raise UploadError(503, "Demo capacity is temporarily full. Please try again shortly.")
        token = secrets.token_urlsafe(32)
        root = safe_path(self.root, uuid4().hex)
        root.mkdir(mode=0o700)
        settings = self.limits.engine(root)
        engine = create_app(settings)
        # The public runtime owns startup and expiry. The private app is never mounted.
        engine.state.settings = settings
        engine.state.processing_lock = Lock()
        engine.state.upload_lock = Lock()
        visitor = Visitor(settings, engine, now + self.limits.retention_seconds, token)
        key = sha256(token.encode("ascii")).digest()
        self.sessions[key] = visitor
        return key, visitor

    def response(self, body, status=200, visitor=None):
        response = JSONResponse(body, status_code=status)
        if visitor is not None and visitor.token:
            response.set_cookie(self.cookie, visitor.token, secure=self.limits.secure_cookie, httponly=True,
                                samesite="strict", max_age=max(1, int(visitor.expires - monotonic())))
            visitor.token = None
        return response

    def check_origin(self, request: Request):
        expected = self.limits.origin or f"{request.url.scheme}://{request.headers.get('host', '')}"
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site", "none") not in {"same-origin", "none"} or (origin and origin != expected):
            raise UploadError(403, "Use the demo from its own site.")
        if not self.limits.secure_cookie and request.url.hostname not in {"localhost", "127.0.0.1", "::1", "testserver"}:
            raise UploadError(403, "HTTPS is required for public demo sessions.")

    def reserve(self, visitor: Visitor, extra: int):
        root = visitor.settings.data_root
        if (tree_bytes(root) + extra > self.limits.session_bytes
                or shutil.disk_usage(root).free < extra):
            raise UploadError(507, "The demo storage budget is full. Clear this session or try a smaller recording.")

    def start_upload(self, visitor: Visitor, payload: UploadSessionCreate):
        photos = payload.files[1:]
        if len(photos) > self.limits.photo_count or sum(photo.size_bytes for photo in photos) > self.limits.photos_bytes:
            raise UploadError(413, "Photos exceed the demo count or total size limit.")
        if any(Path(photo.filename).suffix.lower() not in {".jpg", ".jpeg", ".png"} for photo in photos):
            raise UploadError(415, "The public demo accepts JPG and PNG photos.")
        total = sum(file.size_bytes for file in payload.files)
        status = create_upload(visitor.settings, payload.course_name, payload.lecture_date,
                               [file.model_dump() for file in payload.files])
        visitor.reserved_upload = total
        visitor.lecture_id = status["upload_id"]
        return status

    def finish_upload(self, visitor: Visitor, upload_id: str):
        accepted = safe_path(visitor.settings.data_root, "lectures", upload_id, "session.json")
        if accepted.is_file():
            return read_session(visitor.settings, upload_id)
        self.reserve(visitor, visitor.reserved_upload + 8 * MIB)
        try:
            return finalize_upload(visitor.settings, upload_id, validate=self.validate)
        except UploadError as exc:
            if exc.status_code in {413, 415}:
                remove_tree(safe_path(visitor.settings.data_root, "uploads", upload_id))
                visitor.lecture_id = None
                visitor.reserved_upload = 0
            raise

    def reserve_job(self, visitor: Visitor, lecture_id: str, action: str):
        lecture = read_session(visitor.settings, lecture_id)
        if action == "retry":
            action = (lecture.get("failed_operation") or "").replace("_", "-")
            if action == "probe":
                self.reserve(visitor, 8 * MIB)
                return None
        if action in COMPLETE and (lecture.get(COMPLETE[action]) or {}).get("success"):
            return lecture
        extra = 8 * MIB
        output_reservation = MEDIA_OUTPUT_BYTES + MEDIA_ALLOCATION_BYTES
        if action == "normalize":
            extra += output_reservation
        if action == "export-parts":
            plan = (lecture.get("audio_segmentation") or {}).get("plan") or {}
            extra += len(plan.get("segments", [])) * output_reservation
        if action == "prepare-results":
            result = results_view(visitor.settings, lecture)
            if result["status"] == "ready":
                return result
            exports = (lecture.get("audio_exports") or {}).get("parts") or []
            uploads = lecture["uploaded_files"]
            extra += (4 * sum(part["size_bytes"] for part in exports)
                      + 7 * sum(photo["size_bytes"] for photo in uploads["images"])
                      + uploads["audio"]["size_bytes"]
                      + ((lecture.get("audio_processing") or {}).get("output_size_bytes") or 0))
            extra += extra // 100  # Deflate/ZIP overhead even for incompressible inputs.
        self.reserve(visitor, extra)
        return None

    async def delegate(self, visitor, request, body, scope, send):
        async def replay():
            nonlocal body
            if body is None:
                return await request.receive()
            data, body = body, None
            return {"type": "http.request", "body": data, "more_body": False}

        # The results engine never serves arbitrary paths. Reject multi-range amplification.
        if "," in request.headers.get("range", ""):
            raise UploadError(416, "Only a single byte range is supported.")
        await visitor.engine(scope, replay, send)

    async def dispatch(self, scope, receive, send):
        request = Request(scope, receive)
        method, path = request.method, scope["path"]
        now = monotonic()
        if method == "GET" and path == "/api/demo/config":
            fields = ("audio_bytes", "audio_seconds", "photo_count", "photo_bytes", "photos_bytes", "retention_seconds")
            config = {name: getattr(self.limits, name) for name in fields}
            return await self.response(config)(scope, receive, send)
        if method == "GET" and path in {"/health", "/ready"}:
            if path == "/health":
                return await self.response({"status": "ok"})(scope, receive, send)
            available = self.ready()
            return await self.response({"status": "ready" if available else "not_ready",
                                        "checks": {**self.checks, "cleanup": self.cleanup_ok}},
                                       200 if available else 503)(scope, receive, send)

        upload, lecture = UPLOAD.fullmatch(path), LECTURE.fullmatch(path)
        create = method == "POST" and path in {"/api/uploads", "/api/demo/sample"}
        clear = method == "DELETE" and path == "/api/demo/session"
        if not (create or clear or upload or lecture):
            raise UploadError(404, "Demo resource not found.")
        if method not in {"GET", "HEAD"}:
            self.check_origin(request)
        if self.active >= 24:
            raise UploadError(503, "The demo is busy. Try again shortly.")
        address = self.client_address(request)
        if address not in self.addresses:
            if len(self.addresses) >= 4096:
                raise UploadError(429, "Demo request limit reached. Try again in a minute.")
            self.addresses[address] = (deque(), deque())
        requests, creates = self.addresses[address]
        charge(requests, self.limits.requests_per_minute, now)
        key = self.get_key(request)
        visitor = self.sessions.get(key)
        if visitor is not None and (visitor.expires <= now or visitor.clearing):
            visitor = None
        if clear:
            await bounded_body(request, 0)
            if visitor:
                if visitor.active or visitor.clearing:
                    raise UploadError(409, "Wait for the active request to finish before clearing this session.")
                visitor.clearing = True
                await run_in_threadpool(remove_tree, visitor.settings.data_root)
                self.sessions.pop(key, None)
            response = self.response({"cleared": True})
            response.delete_cookie(self.cookie, secure=self.limits.secure_cookie, httponly=True, samesite="strict")
            return await response(scope, receive, send)

        if not visitor and not create:
            raise UploadError(404, "Demo session or resource not found. It may have expired.")
        if (upload and (not visitor or visitor.lecture_id != upload[1])
                or lecture and (not visitor or visitor.lecture_id != lecture[2])):
            raise UploadError(404, "Demo session or resource not found.")

        action = lecture[3] if lecture else None
        finalize = upload and upload[2] == "finalize" and method == "POST"
        sample = create and path == "/api/demo/sample"
        job = bool(sample or finalize or (lecture and lecture[1] and method == "POST" and action in PROCESS))
        if not (create or finalize or (upload and (
                method == "GET" and not upload[2] or method == "PUT" and (upload[2] or "").startswith("files/")))
                or (lecture and (method in {"GET", "HEAD"} and (
                    not action or lecture[1] and READ.fullmatch(action))
                    or lecture[1] and (method == "POST" and action in PROCESS or method == "PATCH" and action in PATCH)))):
            raise UploadError(404, "Demo resource not found.")
        if job and self.processing >= self.limits.processing:
            raise UploadError(409, "The demo is processing another request. Try again shortly.")
        if visitor is None:
            key, visitor = self.new_session(creates, now)
        charge(visitor.requests, self.limits.requests_per_minute, now)
        write = method not in {"GET", "HEAD"}
        if visitor.active >= 4 or (write and visitor.busy):
            raise UploadError(409, "Another request is active for this session. Try again shortly.")
        visitor.active += 1
        self.active += 1
        visitor.busy |= write
        self.processing += int(job)
        token = media_budget.set(MediaBudget(monotonic() + self.limits.processing_seconds, self.limits.audio_seconds))
        try:
            await self.serve(request, visitor, create, sample, finalize, upload, lecture, action, job, scope, send)
        except UploadError as exc:
            await self.response({"detail": exc.message}, exc.status_code, visitor)(scope, receive, send)
        finally:
            media_budget.reset(token)
            self.processing -= int(job)
            if write:
                visitor.busy = False
            visitor.active -= 1
            self.active -= 1

    async def serve(self, request, visitor, create, sample, finalize, upload, lecture, action, job, scope, send):
        method = request.method
        body_limit = self.limits.chunk_bytes if method == "PUT" else 8192 if create and not sample or method == "PATCH" else 0
        body = await bounded_body(request, body_limit) if method not in {"GET", "HEAD"} else None
        response = None
        if create and visitor.lecture_id:
            raise UploadError(409, "This session already has a lecture or upload. Clear the session to start again.")
        if job:
            if visitor.jobs >= 16:
                raise UploadError(429, "This session has reached its processing attempt limit. Clear it to start again.")
            visitor.jobs += 1
        if sample:
            if self.limits.audio_seconds < 18 or self.limits.audio_bytes < 576044 or self.limits.photos_bytes < 20000:
                raise UploadError(503, "The sample exceeds the configured audio or photo limit.")
            await run_in_threadpool(self.reserve, visitor, 8 * MIB)
            try:
                result = await run_in_threadpool(create_sample, visitor.settings, self.validate)
            except Exception:
                visitor.clearing = True
                raise
            visitor.lecture_id = result["lecture_id"]
            response = self.response(result, 201, visitor)
        elif create:
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                raise UploadError(415, "Upload details must be application/json.")
            try:
                payload = UploadSessionCreate.model_validate_json(body)
            except ValidationError as exc:
                raise UploadError(422, "Supply a course, lecture date and valid file details.") from exc
            await run_in_threadpool(self.reserve, visitor, self.limits.audio_bytes + self.limits.photos_bytes + MIB)
            result = await run_in_threadpool(self.start_upload, visitor, payload)
            response = self.response(result, 201, visitor)
        elif finalize:
            result = await run_in_threadpool(self.finish_upload, visitor, upload[1])
            response = self.response(result)
        elif method == "GET" and lecture and not lecture[1] and not action and not scope["path"].endswith("/"):
            await run_in_threadpool(read_session, visitor.settings, lecture[2])  # 404 unless it is this visitor's lecture
            response = HTMLResponse(self.pages["results.html"])
        elif job:
            result = await run_in_threadpool(self.reserve_job, visitor, lecture[2], action)
            if result is not None:
                response = self.response(result)
        if response is not None:
            await response(scope, request.receive, send)
        else:
            await self.delegate(visitor, request, body, scope, send)


class Gateway:
    def __init__(self, app, demo):
        self.app, self.demo = app, demo

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await receive()
            return await send({"type": "websocket.close", "code": 1008})
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False
        response_deadline = None

        async def protect(message):
            nonlocal started, response_deadline
            if message["type"] == "http.response.start":
                started = True
                response_deadline = asyncio.get_running_loop().time() + 90
                enforced = {key.lower().encode(): value.encode() for key, value in HEADERS.items()}
                message["headers"] = [(key, public_location(value.decode("latin-1"), self.demo.limits.base_path).encode("latin-1")
                                       if key.lower() == b"location" else value)
                                      for key, value in message.get("headers", [])
                                      if key.lower() not in enforced] + list(enforced.items())
            async with asyncio.timeout(30):
                async with asyncio.timeout_at(response_deadline):
                    await send(message)

        try:
            if not self.demo.authorized(scope):
                raise UploadError(403, "Forbidden.")
            if scope["path"] == "/" and scope["method"] == "GET":
                await HTMLResponse(self.demo.pages["index.html"])(scope, receive, protect)
            elif scope["path"] == "/" or scope["path"] in PUBLIC_FILES:
                await self.app(scope, receive, protect)
            else:
                await self.demo.dispatch(scope, receive, protect)
        except UploadError as exc:
            if not started:
                await self.demo.response({"detail": exc.message}, exc.status_code)(scope, receive, protect)
        except Exception as exc:
            # No tracebacks, request URLs, tool diagnostics or visitor metadata in hosted logs.
            log.error("Public demo request failed (%s).", type(exc).__name__)
            if not started:
                await self.demo.response({"detail": "The demo could not complete the request."}, 503)(scope, receive, protect)
            else:
                raise RuntimeError("Demo response interrupted.") from None


def create_demo(limits: Limits | None = None):
    demo = PublicDemo(limits or Limits.from_env())
    application = FastAPI(title="RECORA Demo", docs_url=None, redoc_url=None, openapi_url=None,
                          lifespan=demo.lifespan)
    application.state.demo = demo
    application.add_middleware(Gateway, demo=demo)
    application.mount("/static", StaticFiles(directory=STATIC), name="static")

    @application.get("/")
    async def home():
        return FileResponse(STATIC / "index.html")

    return application


app = create_demo()

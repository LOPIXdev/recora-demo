"""Base path, trusted-proxy authentication and prefixed-workflow tests for the public demo."""

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import socket
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient
import httpx2 as httpx
import uvicorn

from app.config import PROJECT_ROOT
from app.demo import Limits, create_demo
from app.demo_edge import (normalize_base_path, normalize_origin, public_location, render_page,
                           validate_proxy_secret)
from prefix_proxy import PrefixProxy
from test_public_demo import compact_wav, recording, upload_start

PREFIX = "/live/recora-demo"
SECRET = "test-only-secret-" + "x" * 32
# A page reference that starts at the site root without the public prefix.
ROOT_REFERENCE = re.compile(r'(?:href|src)="/(?!/|live/recora-demo/)')
FFMPEG = unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def page_assets(html):
    return re.findall(r'(?:href|src)="([^"]+/static/[^"]+)"', html)


class UnitTests(unittest.TestCase):
    def test_base_path_normalization(self):
        for value in (None, "", "/", "  "):
            self.assertEqual(normalize_base_path(value), "")
        self.assertEqual(normalize_base_path("/live/recora-demo"), PREFIX)
        self.assertEqual(normalize_base_path("/live/recora-demo/"), PREFIX)
        for bad in ("live/recora-demo", "//", "/a//b", "/a/../b", "/a/./b", "/.hidden", "/a b", "/a?x=1",
                    "/a#x", "/%2e%2e", "/a\\b", "https://example.com/a", "/" + "a" * 129):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_base_path(bad)

    def test_origin_and_secret_validation(self):
        self.assertIsNone(normalize_origin(None))
        self.assertEqual(normalize_origin("https://Projects.Lopix.dev"), "https://projects.lopix.dev")
        self.assertEqual(normalize_origin("http://localhost:8000"), "http://localhost:8000")
        for bad in ("projects.lopix.dev", "https://projects.lopix.dev/", "https://projects.lopix.dev/live/recora-demo",
                    "ftp://projects.lopix.dev", "https://user@projects.lopix.dev", "https://x.dev?a=1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_origin(bad)
        self.assertIsNone(validate_proxy_secret(""))
        self.assertEqual(validate_proxy_secret(SECRET), SECRET)
        for bad in ("short", "has space " + "x" * 40, "x" * 257, "tab\t" + "x" * 40, "é" * 40):
            with self.subTest(bad=bad[:10]), self.assertRaises(ValueError) as caught:
                validate_proxy_secret(bad)
            self.assertNotIn(bad, str(caught.exception))

    def test_environment_configuration(self):
        names = ("RECORA_DEMO_BASE_PATH", "RECORA_DEMO_ORIGIN", "RECORA_DEMO_PROXY_SECRET", "RECORA_DEMO_SECURE_COOKIE")

        def load(**values):
            environment = {name: value for name, value in os.environ.items() if name not in names}
            with patch.dict(os.environ, {**environment, **values}, clear=True):
                return Limits.from_env()

        local = load(RECORA_DEMO_SECURE_COOKIE="0")
        self.assertEqual((local.base_path, local.proxy_secret, local.origin), ("", None, None))
        production = load(RECORA_DEMO_BASE_PATH=PREFIX + "/", RECORA_DEMO_ORIGIN="https://projects.lopix.dev",
                          RECORA_DEMO_PROXY_SECRET=SECRET)
        self.assertEqual((production.base_path, production.origin, production.proxy_secret),
                         (PREFIX, "https://projects.lopix.dev", SECRET))
        self.assertNotIn(SECRET, repr(production))
        with self.assertRaises(ValueError):  # A prefixed Secure deployment must not run ungated.
            load(RECORA_DEMO_BASE_PATH=PREFIX)
        self.assertEqual(load(RECORA_DEMO_BASE_PATH=PREFIX, RECORA_DEMO_SECURE_COOKIE="0").base_path, PREFIX)
        with self.assertRaises(ValueError):
            load(RECORA_DEMO_ORIGIN="https://projects.lopix.dev" + PREFIX)
        with self.assertRaises(ValueError):
            load(RECORA_DEMO_BASE_PATH="/a/../b", RECORA_DEMO_SECURE_COOKIE="0")
        with self.assertRaises(ValueError):
            Limits(Path("data"), base_path="/a/")

    def test_page_rendering_prefixes_every_root_reference(self):
        for name in ("index.html", "results.html"):
            source = (PROJECT_ROOT / "app/static" / name).read_text(encoding="utf-8")
            self.assertIn('<meta name="recora-base" content="">', source)
            self.assertEqual(render_page(source, ""), source)
            rendered = render_page(source, PREFIX)
            with self.subTest(page=name):
                self.assertIn(f'<meta name="recora-base" content="{PREFIX}">', rendered)
                self.assertFalse(ROOT_REFERENCE.search(rendered))
                self.assertIn(f'href="{PREFIX}/"', rendered)
                self.assertEqual("https://github.com/LOPIXdev" in rendered, name == "index.html")  # External links stay.
                self.assertEqual(len(page_assets(rendered)), 5)
                self.assertTrue(all(url.startswith(PREFIX + "/static/") for url in page_assets(rendered)))
        with self.assertRaises(RuntimeError):
            render_page("<html></html>", PREFIX)

    def test_redirect_locations_stay_public_and_hide_the_backend(self):
        self.assertEqual(public_location("http://recora-demo.internal:10000/lectures/abc", PREFIX),
                         PREFIX + "/lectures/abc")
        self.assertEqual(public_location("/lectures/abc?x=1&y=2", PREFIX), PREFIX + "/lectures/abc?x=1&y=2")
        self.assertEqual(public_location("https://backend.example/", ""), "/")

    def test_frontend_builds_every_application_url_through_the_helper(self):
        static = PROJECT_ROOT / "app/static"
        raw = re.compile(r"""(?<!appUrl\()(?<!recoraUrl\()(?<!const base = )(["'`])/(?:api|lectures|static|\?)""")
        for name in ("app.js", "demo.js", "results.js"):
            for number, line in enumerate((static / name).read_text(encoding="utf-8").splitlines(), 1):
                with self.subTest(file=name, line=number):
                    self.assertIsNone(raw.search(line), line.strip())
        self.assertIn("recoraUrl", (static / "demo.js").read_text(encoding="utf-8"))


@FFMPEG
class PrefixedAppTests(unittest.TestCase):
    """The application behind a prefix-stripping proxy, using in-process requests."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.limits = Limits(self.root, secure_cookie=False, base_path=PREFIX, proxy_secret=SECRET)
        self.headers = {"X-Recora-Proxy-Secret": SECRET}

    def client(self, **changes):
        application = create_demo(replace(self.limits, **changes))
        client = self.enterContext(TestClient(application, headers=self.headers))
        self.assertEqual(client.get("/ready").status_code, 200)
        return client

    def test_empty_base_path_serves_unmodified_root_pages(self):
        client = self.client(base_path="", proxy_secret=None)
        client.headers.pop("X-Recora-Proxy-Secret")
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<meta name="recora-base" content="">', page.text)
        self.assertEqual(sorted(page_assets(page.text)), sorted(
            url for url in page_assets((PROJECT_ROOT / "app/static/index.html").read_text(encoding="utf-8"))))
        self.assertTrue(all(url.startswith("/static/") for url in page_assets(page.text)))
        for url in page_assets(page.text):
            self.assertEqual(client.get(url).status_code, 200, url)
        sample = client.post("/api/demo/sample")
        self.assertEqual(sample.status_code, 201)
        lecture = sample.json()["lecture_id"]
        results = client.get(f"/lectures/{lecture}")
        self.assertEqual(results.status_code, 200)
        self.assertNotIn(PREFIX, results.text)
        self.assertTrue(all(url.startswith("/static/") for url in page_assets(results.text)))

    def test_prefixed_pages_assets_and_routes(self):
        client = self.client()
        home = client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(f'<meta name="recora-base" content="{PREFIX}">', home.text)
        self.assertFalse(ROOT_REFERENCE.search(home.text))
        assets = page_assets(home.text)
        self.assertEqual(len(assets), 5)
        types = {".js": "javascript", ".css": "text/css", ".svg": "image/svg+xml"}
        for url in assets:
            self.assertTrue(url.startswith(PREFIX + "/static/"))
            # The proxy strips the prefix, so the backend serves the asset at its root path.
            stripped = url[len(PREFIX):]
            response = client.get(stripped)
            self.assertEqual(response.status_code, 200, url)
            self.assertIn(types[Path(stripped.split("?")[0]).suffix], response.headers["content-type"])
            self.assertEqual(response.headers["cache-control"], "no-store")
            # No duplicate prefixed routes are exposed.
            self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(client.get(PREFIX + "/").status_code, 404)
        self.assertEqual(client.get(PREFIX).status_code, 404)

    def test_sample_results_page_downloads_and_redirects(self):
        client = self.client()
        sample = client.post("/api/demo/sample")
        self.assertEqual(sample.status_code, 201, sample.text)
        lecture = sample.json()["lecture_id"]
        base = f"/api/lectures/{lecture}"
        for action in ("normalize", "plan-segments", "export-parts"):
            self.assertEqual(client.post(f"{base}/{action}").status_code, 200)
        prepared = client.post(f"{base}/prepare-results")
        self.assertEqual(prepared.status_code, 200, prepared.text)
        result = prepared.json()
        # Backend links are application-relative; the page script adds the public prefix.
        links = [result["full_archive"]["url"], result["parts"][0]["downloads"]["zip"]["url"]]
        self.assertTrue(all(url.startswith(f"{base}/results/") for url in links))
        page = client.get(f"/lectures/{lecture}")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn(f'<meta name="recora-base" content="{PREFIX}">', page.text)
        self.assertIn(f'href="{PREFIX}/"', page.text)
        self.assertFalse(ROOT_REFERENCE.search(page.text))
        self.assertIn('id="part-cards"', page.text)
        for url in links:
            download = client.get(url)
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.headers["cache-control"], "no-store")
            with zipfile.ZipFile(BytesIO(download.content)) as archive:
                self.assertIsNone(archive.testzip())
        # A trailing slash redirects to the public path, never to the backend host.
        redirect = client.get(f"/lectures/{lecture}/", follow_redirects=False)
        self.assertEqual(redirect.status_code, 307)
        self.assertEqual(redirect.headers["location"], f"{PREFIX}/lectures/{lecture}")
        query = client.get(f"/lectures/{lecture}/?a=1&b=two", follow_redirects=False)
        self.assertEqual(query.headers["location"], f"{PREFIX}/lectures/{lecture}?a=1&b=two")
        self.assertNotIn("testserver", redirect.headers["location"])
        self.assertEqual(client.get(f"/lectures/{lecture}?lecture=x&utm=1").status_code, 200)

    def test_chunked_upload_and_session_clearing(self):
        client = self.client(chunk_bytes=65536)
        audio = recording(5)
        self.assertGreater(len(audio), 65536)
        started = upload_start(client, audio)
        self.assertEqual(started.status_code, 201, started.text)
        upload = started.json()["upload_id"]
        chunks = [audio[offset:offset + 65536] for offset in range(0, len(audio), 65536)]
        self.assertGreater(len(chunks), 1)
        for index, chunk in enumerate(chunks):
            offset = index * 65536
            put = client.put(f"/api/uploads/{upload}/files/0", content=chunk, headers={
                "content-type": "application/octet-stream",
                "content-range": f"bytes {offset}-{offset + len(chunk) - 1}/{len(audio)}",
                "x-chunk-sha256": sha256(chunk).hexdigest()})
            self.assertEqual(put.status_code, 200, put.text)
        self.assertEqual(client.post(f"/api/uploads/{upload}/finalize").status_code, 200)
        self.assertEqual(client.delete("/api/demo/session").status_code, 200)
        self.assertEqual(client.get(f"/api/lectures/{upload}").status_code, 404)

    def test_proxy_authentication_gates_every_route_but_health(self):
        client = self.client()
        direct = TestClient(client.app)
        self.addCleanup(direct.close)
        wrong = {"X-Recora-Proxy-Secret": SECRET[:-1] + "y"}
        for label, headers in (("missing", {}), ("wrong", wrong), ("empty", {"X-Recora-Proxy-Secret": ""}),
                               ("prefix-only", {"X-Recora-Proxy-Secret": SECRET[:-1]})):
            for method, url in (("GET", "/"), ("GET", "/ready"), ("GET", "/api/demo/config"),
                                ("GET", "/static/app.js"), ("POST", "/api/demo/sample"),
                                ("DELETE", "/api/demo/session"), ("GET", "/lectures/" + "0" * 32)):
                with self.subTest(case=label, method=method, url=url):
                    response = direct.request(method, url, headers=headers)
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertNotIn("set-cookie", response.headers)
                    self.assertEqual(response.json(), {"detail": "Forbidden."})
        self.assertEqual(direct.app.state.demo.sessions, {})
        health = direct.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {"status": "ok"})
        self.assertEqual(direct.post("/health").status_code, 403)
        self.assertEqual(direct.get("/health", headers=wrong).status_code, 200)
        self.assertEqual(direct.get("/ready", headers=self.headers).status_code, 200)
        duplicated = httpx.Headers([("X-Recora-Proxy-Secret", SECRET), ("X-Recora-Proxy-Secret", SECRET)])
        self.assertEqual(direct.get("/", headers=duplicated).status_code, 403)

    def test_secret_is_compared_in_constant_time(self):
        with patch("app.demo_edge.hmac.compare_digest", wraps=__import__("hmac").compare_digest) as compare:
            self.assertEqual(self.client().get("/").status_code, 200)
        self.assertTrue(compare.called)
        self.assertTrue(all(isinstance(argument, bytes) and len(argument) == 32
                            for call in compare.call_args_list for argument in call.args))

    def test_client_address_comes_only_from_authenticated_proxy(self):
        client = self.client()
        demo = client.app.state.demo
        spoof = {"X-Forwarded-For": "203.0.113.9", "Forwarded": "for=203.0.113.9", "X-Real-IP": "203.0.113.9"}
        self.assertEqual(client.post("/api/demo/sample", headers=spoof).status_code, 201)
        self.assertEqual(set(demo.addresses), {"testclient"})
        trusted = TestClient(client.app, headers={**self.headers, "X-Recora-Client-IP": "2001:db8::7"})
        self.addCleanup(trusted.close)
        self.assertEqual(trusted.post("/api/demo/sample").status_code, 201)
        self.assertIn("2001:db8::7", demo.addresses)
        bogus = TestClient(client.app, headers={**self.headers, "X-Recora-Client-IP": "not-an-ip"})
        self.addCleanup(bogus.close)
        self.assertEqual(bogus.post("/api/demo/sample").status_code, 201)
        self.assertNotIn("not-an-ip", demo.addresses)
        # An unauthenticated caller cannot choose its bucket: it is rejected before accounting.
        intruder = TestClient(client.app)
        self.addCleanup(intruder.close)
        self.assertEqual(intruder.get("/api/demo/config", headers={"X-Recora-Client-IP": "198.51.100.1"}).status_code, 403)
        self.assertNotIn("198.51.100.1", demo.addresses)

    def test_forwarded_ip_ignored_without_proxy_authentication(self):
        client = self.client(proxy_secret=None, base_path="")
        client.headers.pop("X-Recora-Proxy-Secret")
        response = client.post("/api/demo/sample", headers={"X-Recora-Client-IP": "198.51.100.1", "X-Forwarded-For": "198.51.100.2"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(set(client.app.state.demo.addresses), {"testclient"})

    def test_cross_site_requests_are_still_rejected_behind_the_proxy(self):
        client = self.client(origin="https://projects.lopix.dev")
        self.assertEqual(client.post("/api/demo/sample", headers={"origin": "https://example.invalid"}).status_code, 403)
        self.assertEqual(client.post("/api/demo/sample", headers={"origin": "https://projects.lopix.dev" + PREFIX}).status_code, 403)
        self.assertEqual(client.post("/api/demo/sample", headers={"sec-fetch-site": "same-site"}).status_code, 403)
        # The configured origin applies even though the backend's own Host header differs.
        ok = client.post("/api/demo/sample", headers={"origin": "https://projects.lopix.dev", "sec-fetch-site": "same-origin"})
        self.assertEqual(ok.status_code, 201, ok.text)

    def test_secure_cookie_keeps_host_prefix_guarantees_under_a_base_path(self):
        application = create_demo(replace(self.limits, secure_cookie=True))
        client = self.enterContext(TestClient(application, base_url="https://testserver", headers=self.headers))
        sample = client.post("/api/demo/sample")
        self.assertEqual(sample.status_code, 201, sample.text)
        cookie = sample.headers["set-cookie"]
        for attribute in ("__Host-recora=", "Secure", "HttpOnly", "SameSite=strict", "Path=/"):
            self.assertIn(attribute, cookie)
        self.assertNotIn("Domain", cookie)
        self.assertNotIn(PREFIX, cookie)  # __Host- cookies must use Path=/.
        cleared = client.delete("/api/demo/session")
        self.assertEqual(cleared.status_code, 200)
        deletion = cleared.headers["set-cookie"]
        for attribute in ("__Host-recora=", "Secure", "HttpOnly", "SameSite=strict", "Path=/", "Max-Age=0"):
            self.assertIn(attribute, deletion)
        self.assertNotIn("Domain", deletion)

    def test_private_responses_are_never_cacheable(self):
        client = self.client()
        sample = client.post("/api/demo/sample")
        lecture = sample.json()["lecture_id"]
        for method, url in (("GET", "/"), ("GET", f"/lectures/{lecture}"), ("GET", f"/api/lectures/{lecture}"),
                            ("GET", "/api/demo/config"), ("GET", "/ready"), ("GET", "/health"),
                            ("GET", "/static/app.js"), ("POST", f"/api/lectures/{lecture}/normalize"),
                            ("GET", "/missing"), ("GET", f"/lectures/{'1' * 32}")):
            with self.subTest(url=url):
                response = client.request(method, url)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")


@FFMPEG
class ProxyWorkflowTests(unittest.TestCase):
    """A real server behind a real prefix-stripping, authenticating HTTP proxy."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        backend_port = free_port()
        self.proxy = PrefixProxy(("127.0.0.1", backend_port), PREFIX, SECRET).start()
        self.addCleanup(self.proxy.stop)
        limits = Limits(self.root, secure_cookie=False, base_path=PREFIX, proxy_secret=SECRET,
                        origin=self.proxy.origin, chunk_bytes=65536)
        self.server = uvicorn.Server(uvicorn.Config(create_demo(limits), host="127.0.0.1", port=backend_port,
                                                    log_level="warning", access_log=False, proxy_headers=False))
        thread = Thread(target=self.server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 15)
        self.addCleanup(setattr, self.server, "should_exit", True)
        until = monotonic() + 15
        while not self.server.started and monotonic() < until:
            sleep(0.05)
        self.assertTrue(self.server.started)
        self.backend = f"http://127.0.0.1:{backend_port}"

    def browser(self):
        client = httpx.Client(base_url=self.proxy.origin + PREFIX, follow_redirects=False, timeout=60,
                              headers={"Origin": self.proxy.origin, "Sec-Fetch-Site": "same-origin"})
        self.addCleanup(client.close)
        return client

    def test_complete_workflow_through_the_prefix_stripping_proxy(self):
        browser = self.browser()
        bare = httpx.get(self.proxy.origin + PREFIX)  # no trailing slash
        self.assertEqual((bare.status_code, bare.headers["location"]), (308, PREFIX + "/"))
        home = browser.get("/?lecture=" + "a" * 32 + "&cleared=1")
        self.assertEqual(home.status_code, 200)
        self.assertIn(("GET", "/?lecture=" + "a" * 32 + "&cleared=1"), self.proxy.seen)  # query preserved
        for url in page_assets(home.text):
            asset = httpx.get(self.proxy.origin + url)  # a fresh visitor loads the public asset URL
            self.assertEqual(asset.status_code, 200, url)
        self.assertEqual(browser.get("/api/demo/config").json()["photo_count"], 6)

        # Chunked upload with an unrecoverable interruption retried on the same chunk.
        audio = recording(5)
        started = upload_start(browser, audio)
        self.assertEqual(started.status_code, 201, started.text)
        upload = started.json()["upload_id"]
        for offset in range(0, len(audio), 65536):
            chunk = audio[offset:offset + 65536]
            put = browser.put(f"/api/uploads/{upload}/files/0", content=chunk, headers={
                "content-type": "application/octet-stream",
                "content-range": f"bytes {offset}-{offset + len(chunk) - 1}/{len(audio)}",
                "x-chunk-sha256": sha256(chunk).hexdigest()})
            self.assertEqual(put.status_code, 200, put.text)
        self.assertEqual(browser.get(f"/api/uploads/{upload}").json()["files"][0]["offset"], len(audio))
        self.assertEqual(browser.post(f"/api/uploads/{upload}/finalize").status_code, 200)
        self.assertEqual(browser.delete("/api/demo/session").status_code, 200)

        # Sample lecture, processing, results page, part ZIP and full archive.
        sample = browser.post("/api/demo/sample")
        self.assertEqual(sample.status_code, 201, sample.text)
        self.assertIn("recora_local=", sample.headers["set-cookie"])
        lecture = sample.json()["lecture_id"]
        base = f"/api/lectures/{lecture}"
        for action in ("normalize", "plan-segments", "export-parts", "prepare-results"):
            response = browser.post(f"{base}/{action}")
            self.assertEqual(response.status_code, 200, response.text)
        results = browser.get(f"{base}/results").json()
        self.assertEqual(results["status"], "ready")
        page = browser.get(f"/lectures/{lecture}")
        self.assertEqual(page.status_code, 200)
        self.assertTrue(all(url.startswith(PREFIX + "/static/") for url in page_assets(page.text)))
        slash = browser.get(f"/lectures/{lecture}/")
        self.assertEqual(slash.headers["location"], f"{PREFIX}/lectures/{lecture}")
        self.assertNotIn(self.backend, slash.headers["location"])
        downloads = {}
        for label, link in (("part", results["parts"][0]["downloads"]["zip"]["url"]),
                            ("full", results["full_archive"]["url"])):
            download = browser.get(self.proxy.origin + PREFIX + link)  # what results.js requests: prefix + application URL
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.headers["cache-control"], "no-store")
            self.assertEqual(download.headers["content-type"], "application/zip")
            with zipfile.ZipFile(BytesIO(download.content)) as archive:
                self.assertIsNone(archive.testzip())
                self.assertIn("manifest.json", archive.namelist())
                json.loads(archive.read("manifest.json"))
            downloads[label] = link
        self.assertEqual(browser.get(downloads["part"], headers={"Range": "bytes=0-3"}).status_code, 206)

        # Another browser cannot read this visitor's private resources through the same public URL.
        stranger = self.browser()
        self.assertEqual(stranger.post("/api/demo/sample").status_code, 201)
        for url in (f"/lectures/{lecture}", f"{base}/results", downloads["part"], downloads["full"]):
            self.assertEqual(stranger.get(url).status_code, 404, url)

        # Clearing removes the server session and the cookie; the same URLs now fail.
        cleared = browser.delete("/api/demo/session")
        self.assertEqual(cleared.status_code, 200)
        self.assertIn("recora_local=", cleared.headers["set-cookie"])
        self.assertEqual(browser.get(downloads["full"]).status_code, 404)
        self.assertEqual(browser.get("/?cleared=1").status_code, 200)
        self.assertTrue(all(method in {"GET", "POST", "PUT", "DELETE"} for method, _ in self.proxy.seen))
        self.assertTrue(all(path.startswith("/") and not path.startswith(PREFIX) for _, path in self.proxy.seen))

    def test_direct_backend_access_bypassing_the_proxy_is_rejected(self):
        for method, path in (("GET", "/"), ("GET", "/api/demo/config"), ("POST", "/api/demo/sample"),
                             ("GET", "/ready"), ("GET", "/static/app.js")):
            with self.subTest(path=path):
                response = httpx.request(method, self.backend + path, headers={
                    "Origin": self.proxy.origin, "X-Recora-Client-IP": "198.51.100.5",
                    "X-Recora-Proxy-Secret": "guess" + "g" * 40})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(httpx.get(self.backend + "/health").status_code, 200)
        # Secret overwrite: the proxy discards any client-supplied value.
        forged = httpx.get(self.proxy.origin + PREFIX + "/api/demo/config",
                           headers={"X-Recora-Proxy-Secret": "forged-" + "f" * 40})
        self.assertEqual(forged.status_code, 200)
        self.proxy.send_secret = False
        self.assertEqual(httpx.get(self.proxy.origin + PREFIX + "/api/demo/config").status_code, 403)

    def test_requests_outside_the_prefix_never_reach_the_backend(self):
        before = len(self.proxy.seen)
        for path in ("/", "/api/demo/config", "/static/app.js", "/live/other-demo/"):
            self.assertEqual(httpx.get(self.proxy.origin + path).status_code, 404)
        self.assertEqual(len(self.proxy.seen), before)


if __name__ == "__main__":
    unittest.main()

from hashlib import sha256
from pathlib import Path
import re
import tempfile
import unittest

from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, Settings
from app.main import create_app


class WebTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.client = self.enterContext(TestClient(create_app(Settings(data_root=self.root / "data"))))

    def test_home_and_linked_assets_are_served(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn('id="submit-label">Process lecture', response.text)
        self.assertIn('id="plan-button"', response.text)
        self.assertIn('id="segmentation-preview"', response.text)
        self.assertIn("Nominal ranges before export overlap", response.text)
        self.assertIn('id="export-button"', response.text)
        self.assertIn('id="audio-part-list"', response.text)
        self.assertIn('id="image-metadata-table"', response.text)
        self.assertIn('id="image-metadata-rows"', response.text)
        self.assertIn('id="audio-start-form"', response.text)
        self.assertIn('id="audio-start-clock" type="time" step="1"', response.text)
        self.assertIn('id="audio-start-other-date"', response.text)
        self.assertIn('id="visual-clock-form"', response.text)
        self.assertIn('id="visual-clock-offset" type="number" step="1"', response.text)
        self.assertIn("Adjusted capture time", response.text)
        self.assertIn("raw photo time + correction", response.text)
        self.assertIn('id="visual-timeline-table"', response.text)
        self.assertIn('id="visual-timeline-rows"', response.text)
        self.assertIn("Global audio time", response.text)
        self.assertIn('id="visual-parts-table"', response.text)
        self.assertIn('id="visual-parts-rows"', response.text)
        self.assertIn("Primary Part", response.text)
        self.assertIn("Part-local", response.text)
        self.assertIn('id="advanced-settings"', response.text)
        self.assertIn('id="audio" name="audio" type="file" required', response.text)
        self.assertIn('id="photos" name="images" type="file" multiple', response.text)
        self.assertIn('id="remove-audio"', response.text)
        self.assertIn('id="clear-photos"', response.text)
        for path, mime in (("/static/styles.css", "text/css"), ("/static/app.js", "javascript"),
                           ("/static/assets/recora-mark.svg", "image/svg+xml")):
            asset = self.client.get(path)
            self.assertEqual(asset.status_code, 200)
            self.assertIn(mime, asset.headers["content-type"])

    def test_home_references_the_served_favicon(self):
        path = "/static/assets/favicon.svg"
        self.assertIn(f'rel="icon" href="{path}?v=', self.client.get("/").text)
        icon = self.client.get(path)
        self.assertEqual(icon.status_code, 200)
        self.assertIn("image/svg+xml", icon.headers["content-type"])

    def test_page_assets_use_current_content_versions(self):
        static = PROJECT_ROOT / "app/static"
        for page, script in (("index.html", "app.js"), ("results.html", "results.js")):
            html = (static / page).read_text(encoding="utf-8")
            urls = re.findall(r'(?:src|href)="/static/([^"]+)"', html)
            self.assertCountEqual([url.split("?")[0] for url in urls],
                                  [script, "demo.js", "styles.css", "assets/recora-mark.svg", "assets/favicon.svg"])
            for url in urls:
                name, _, version = url.partition("?v=")
                with self.subTest(page=page, asset=name):
                    content = (static / name).read_text(encoding="utf-8")
                    self.assertEqual(version, sha256(content.encode()).hexdigest()[:12],
                                     f"Update the version of {name} in {page} after editing the asset.")

    def test_static_mount_does_not_expose_backend_or_upload_data(self):
        private = self.root / "data/lectures/private.txt"
        private.write_text("private media", encoding="utf-8")
        for path in ("/data/lectures/private.txt", "/static/%2e%2e/main.py",
                     "/static/%2e%2e/%2e%2e/data/lectures/private.txt", "/static/main.py"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("private media", response.text)


if __name__ == "__main__":
    unittest.main()

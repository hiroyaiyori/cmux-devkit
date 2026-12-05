import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import unquote, urlsplit

PUBLISH = str(Path(__file__).resolve().parents[1] / "scripts/cmux-link")


class ContainerLink(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = dict(os.environ, HOME=str(self.home))
        self.state = self.home / ".cache/cmux-devkit/container-links"
        self.state.mkdir(mode=0o700, parents=True)
        (self.state / "port").write_text("4500")
        self.path = self.home / "日本 #1.md"
        self.path.write_bytes(b"0123456789")
        self.url = self.link()
        parts = urlsplit(self.url)
        _, self.token, name = parts.path.split("/")
        self.name = unquote(name)

    def link(self):
        return subprocess.check_output([sys.executable, PUBLISH, self.path.name], env=self.env,
                                       cwd=self.home, text=True).strip()

    def read(self, **overrides):
        req = dict(token=self.token, name=self.name, method="GET")
        req.update(overrides)
        response = subprocess.check_output([sys.executable, PUBLISH, "--read-request"],
                                           env=self.env, input=json.dumps(req).encode())
        meta, body = response.split(b"\n", 1)
        return json.loads(meta), body

    def test_registration_and_expiry(self):
        self.assertEqual(self.link(), self.url)
        self.assertEqual(self.read(name="else.md")[0]["status"], 404)
        self.assertEqual(self.read(token="a"*48)[0]["status"], 404)
        with sqlite3.connect(self.state / "links.sqlite") as db:
            db.execute("UPDATE link SET expires=0")
        self.assertEqual(self.read()[0]["status"], 404)
        self.assertNotEqual(self.link(), self.url)

    def test_byte_ranges_and_revalidation(self):
        full, body = self.read()
        self.assertEqual(body, b"0123456789")
        self.assertEqual(self.read(method="HEAD")[1], b"")
        for requested, expected in [("bytes=2-4", b"234"), ("bytes=-4", b"6789"), ("bytes=7-", b"789")]:
            meta, body = self.read(range=requested)
            self.assertEqual((meta["status"], body), (206, expected))
        self.assertEqual(self.read(range="bytes=10-")[0]["status"], 416)
        self.assertEqual(self.read(etag=full["etag"])[0]["status"], 304)
        self.path.write_bytes(b"new bytes")
        self.assertEqual(self.read(if_range=full["etag"], range="bytes=0-2")[0]["status"], 200)

    def test_folder_link_scope_and_children(self):
        folder = self.home / "reports"
        folder.mkdir()
        nested = folder / "sub"
        nested.mkdir()
        (nested / "video.mp4").write_bytes(b"abcd")
        (folder / ".secret.md").write_text("hidden")
        (folder / "escaped").symlink_to(self.home, target_is_directory=True)
        (folder / "outside.md").symlink_to(self.path)
        url = subprocess.check_output([sys.executable, PUBLISH, str(folder)], env=self.env, text=True).strip()
        _, _, token, name, _ = urlsplit(url).path.split("/")
        def child(*parts, **args):
            return self.read(token=token, name=name, parts=list(parts), **args)
        self.assertEqual(child()[0]["listing"], [["folder", "sub"]])
        self.assertEqual(child("sub")[0]["listing"], [["file", "video.mp4"]])
        self.assertEqual(child("sub", "video.mp4", range="bytes=1-2")[1], b"bc")
        for path in [("..",), (".secret.md",), ("escaped", self.path.name), ("outside.md",)]:
            self.assertEqual(child(*path)[0]["status"], 404)
        self.assertEqual(self.read(token=token, name=name)[0]["status"], 404)
        self.assertEqual(self.read(parts=[])[0]["status"], 404)
        folder.rename(self.home/"old-reports")
        folder.mkdir()
        self.assertEqual(child()[0]["status"], 404)

    def test_directory_url_and_listing_escape(self):
        from urllib.parse import urlsplit
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "devkit"))
        from container_bridge import listing_page, parse_target
        root = "/d/" + "c"*48 + "/reports/"
        for path in ["%2e%2e", "a%2Fb", ".env", "%00", "sub//a", "?page=0"]:
            self.assertIsNone(parse_target(urlsplit(root + path)))
        req = parse_target(urlsplit(root + "sub/?page=2"))
        html = listing_page(req, {"listing": [["file", "<b>.md"]], "total": 250}).decode()
        self.assertIn("&lt;b&gt;.md", html)
        self.assertIn("%3Cb%3E.md", html)
        self.assertIn("?page=3", html)
        self.assertNotIn("<b>.md", html)

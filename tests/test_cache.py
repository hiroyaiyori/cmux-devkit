import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "devkit"))
from cache import Cache
from transport import Transfer


class File:
    def __init__(self, body=b"1234"):
        self.version, self.body, self.downloads = 1, body, 0

    def stat(self):
        return {"name": "test.mp4", "size": len(self.body), "version": self.version}

    def download(self, meta, path, _):
        self.downloads += 1
        path.write_bytes(self.body)


class Tabs:
    def __init__(self):
        self.paths = {}

    def open(self, path, pins):
        for t in pins:
            if t in self.paths:
                return t
        ident = str(len(self.paths)) + str(time.monotonic_ns())
        self.paths[ident] = path
        return ident


class Policy(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.t = 10000
        self.cache = Cache(self.temp.name, limit=10, goal=6, ttl=100, clock=lambda: self.t)
        self.addCleanup(self.cache.close)
        self.file, self.viewer = File(), Tabs()

    def show(self, key="a", force=False):
        return self.cache.preview(key, self.file, self.viewer, lambda _: None, force)

    def clean(self):
        return self.cache.clean(lambda: set(self.viewer.paths))

    def test_hit_update_and_force(self):
        self.assertEqual(self.show(), "download")
        self.assertEqual(self.show(), "hit")
        self.file.body = b"new!"
        self.file.version += 1
        self.show()
        self.assertEqual(sorted(p.read_bytes() for p in self.viewer.paths.values()), [b"1234", b"new!"])
        self.show(force=True)
        self.assertEqual(self.file.downloads, 3)

    def test_failed_transfer_never_becomes_hit(self):
        def interrupted(meta, dest, progress):
            dest.write_bytes(b"partial")
            raise OSError("connection lost")
        self.file.download = interrupted
        with self.assertRaises(OSError):
            self.show()
        self.assertEqual(list(self.cache.objects.iterdir()), [])

    def test_protect_in_use_and_oversized(self):
        self.file.body = b"x"*21
        self.show()
        self.t += 150
        self.assertEqual(self.clean(), 21)
        self.assertEqual(self.cache.clean(lambda: None), 21)
        self.viewer.paths.clear()
        self.assertEqual(self.clean(), 0)

    def test_ttl_and_lru(self):
        for k in "abc":
            self.show(k)
            self.t += 1
        self.viewer.paths.clear()
        self.assertEqual(self.clean(), 4)
        self.assertEqual(self.show("c"), "hit")
        self.viewer.paths.clear()
        self.t += 101
        self.assertEqual(self.clean(), 0)

    def test_parallel_transfer_and_cleanup(self):
        started, release = threading.Event(), threading.Event()
        source = self.file
        orig = source.download
        def slow(*a):
            started.set()
            self.assertTrue(release.wait(5))
            orig(*a)
        source.download = slow
        def show():
            cache = Cache(self.temp.name)
            try:
                return cache.preview("a", source, self.viewer, lambda _: None)
            finally:
                cache.close()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(show)
            self.assertTrue(started.wait(5))
            second = pool.submit(show)
            self.clean()
            release.set()
            self.assertEqual([first.result(), second.result()], ["download", "hit"])
        self.assertEqual(source.downloads, 1)

    def test_remote_transport_special_name_and_changed_file(self):
        path = Path(self.temp.name) / "it's a [file];$.mp4"
        path.write_bytes(b"hello")
        transfer = Transfer("example", str(path))
        transfer.command = [sys.executable, str(ROOT / "devkit/remote_file.py")]
        meta = transfer.stat()
        out = Path(self.temp.name) / "out"
        transfer.download(meta, out, lambda _: None)
        self.assertEqual(out.read_bytes(), b"hello")
        out.unlink()
        path.write_bytes(b"changed")
        with self.assertRaises(RuntimeError):
            transfer.download(meta, out, lambda _: None)

    def test_preserve_unrelated_files(self):
        path = self.cache.objects / "user-file"
        path.write_text("keep")
        self.clean()
        self.assertTrue(path.is_file())


class Config(unittest.TestCase):
    def test_jsonc_idempotence(self):
        loader = importlib.machinery.SourceFileLoader("actions", str(ROOT / "scripts/configure-actions.py"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        for text in ('{// comment\n "hi": "{,}",}', '{"actions": {/* hi */ "mine": 5,},}', '{}',
                     '{"nested": {"actions": {}},"actions":{}}'):
            result = module.insert_actions(text)
            self.assertEqual(module.insert_actions(result), result)
            self.assertIn("cmux-devkit.graph", result)
            self.assertIn("newTabInCurrentPane", result)


if __name__ == "__main__":
    unittest.main()

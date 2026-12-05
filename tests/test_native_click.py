import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'devkit'))
from container_bridge import Handler
from container_click import bind


class HTTPStream:
    def __init__(self, request):
        self.request = io.BytesIO(request)
        self.response = bytearray()

    def makefile(self, *args):
        return self.request

    def sendall(self, data):
        self.response.extend(data)


class NativeClick(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.key = secrets.token_bytes(32)
        self.workspace = uuid.uuid4()
        (self.home / self.workspace.hex).write_bytes(self.key)
        state = self.home / '.cache/cmux-devkit/container-links'
        state.mkdir(mode=0o700, parents=True)
        (state / 'port').write_text('4567')
        self.report = self.home / '日本のレポート.md'
        self.report.write_text('report')
        self.video = self.home / 'full_vid.mp4'
        self.video.write_bytes(bytes(range(64)))
        worker = [sys.executable, str(ROOT / 'scripts/cmux-link')]
        self.server = SimpleNamespace(click_keys=self.home, slots=threading.BoundedSemaphore(1),
                                      publisher=[*worker, '--publish-candidates'],
                                      reader=[*worker, '--read-request'], server_port=4567)

    def ticket(self, paths, expiry=None):
        exp = int(time.time()) + 120 if expiry is None else expiry
        data = json.dumps(dict(paths=list(map(str, paths)), expires=exp)).encode()
        payload = base64.urlsafe_b64encode(data).decode().rstrip('=')
        signature = hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()
        return f'/open/v1/{self.workspace.hex}/{payload}/{signature}'

    def request(self, path, host='localhost:55555', extra=''):
        wire = HTTPStream(f'GET {path} HTTP/1.0\r\nHost: {host}\r\n{extra}\r\n'.encode())
        with patch.dict(os.environ, HOME=str(self.home)):
            Handler(wire, ('127.0.0.1', 12345), self.server)
        header, body = bytes(wire.response).split(b'\r\n\r\n', 1)
        lines = header.decode().split('\r\n')
        return int(lines[0].split()[1]), dict(line.split(': ', 1) for line in lines[1:]), body

    def test_markdown_folder_media_and_missing(self):
        for path, expected in ((self.report, b'report'), (self.home, b'full_vid.mp4'), (self.video, bytes(range(64)))):
            status, headers, _ = self.request(self.ticket([self.home / 'missing', path]))
            self.assertEqual(status, 303)
            self.assertTrue(headers['Location'].startswith('/'))
            status, _, body = self.request(headers['Location'])
            self.assertEqual(status, 200)
            self.assertIn(expected, body)
            if path == self.video:
                status, _, body = self.request(headers['Location'], extra='Range: bytes=3-8\r\n')
                self.assertEqual((status, body), (206, bytes(range(3, 9))))
        self.assertEqual(self.request(self.ticket([self.home / 'missing']))[0], 404)

    def test_only_valid_registered_clicks_can_publish(self):
        url = self.ticket([self.report])
        tampered = url[:-1] + ('1' if url.endswith('0') else '0')
        with patch('container_bridge.subprocess.run') as run:
            for path in (tampered, url.replace(self.workspace.hex, uuid.uuid4().hex),
                         self.ticket([self.report], int(time.time()) - 10), self.ticket(['relative'])):
                self.assertEqual(self.request(path)[0], 403)
            self.assertEqual(self.request(url, host='example.org')[0], 403)
            run.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS CryptoKit')
    def test_native_swift_url_opens_at_the_bridge(self):
        main = self.home / 'main.swift'
        main.write_text('''import Foundation
let args = CommandLine.arguments
let home = URL(fileURLWithPath: args[1])
let workspace = UUID(uuidString: args[2])!
precondition(WorkspacePathPreview.load(workspace: UUID(), destination: "test", home: home) == nil)
precondition(WorkspacePathPreview.load(workspace: workspace, destination: "other", home: home) == nil)
let config = WorkspacePathPreview.load(workspace: workspace, destination: "test", home: home)!
precondition(config.url(workspace: workspace, paths: ["/project/code.swift"]) == nil)
print(config.url(workspace: workspace, paths: [config.root + "/" + args[3]])!.absoluteString)
''')
        bind(self.home / 'Library/Application Support/cmux-devkit', str(self.workspace),
             'test', 'a' * 64, str(self.home), 4567, self.key.hex())
        binary = self.home / 'click'
        subprocess.run(['xcrun', 'swiftc', '-module-cache-path', str(self.home / 'modules'),
                        str(ROOT / 'native-click/WorkspacePathPreview.swift'), str(main), '-o', str(binary)], check=True)
        url = subprocess.check_output([str(binary), str(self.home), str(self.workspace), self.report.name], text=True)
        parts = urlsplit(url.strip())
        self.assertEqual(parts.netloc, 'localhost:4567')
        self.assertEqual(self.request(parts.path)[0], 303)

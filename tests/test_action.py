import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1] / "scripts/action"


class Mailbox(unittest.TestCase):
    def test_round_trip_and_unlink_on_ssh_exit(self):
        client = uuid.uuid4().hex
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            env = dict(os.environ, TMPDIR=tmp, CMUX_WORKSPACE_ID="test-workspace")
            with subprocess.Popen([sys.executable, str(ACTION), "--client", client, "listen"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env) as proc:
                try:
                    self.assertEqual(json.loads(proc.stdout.readline()), {"ready": True})
                    subprocess.run([sys.executable, str(ACTION), "--client", client, "preview", "a b.png"],
                                   cwd=tmp, env=env, check=True, timeout=5)
                    request = json.loads(proc.stdout.readline())
                    self.assertEqual(request["workspace"], "test-workspace")
                    self.assertEqual(Path(request["path"]).resolve(), (Path(tmp) / "a b.png").resolve())
                finally:
                    proc.stdin.close()
                    proc.wait(5)
            self.assertFalse(list(Path(tmp).rglob("*.sock")))

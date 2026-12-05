import json
import re
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def ssh(host):
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._@:%+\[\]-]*", host):
        raise ValueError("SSH の接続先名が不正です")
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes",
            "-o", "ConnectTimeout=10", "--", host]


def amount(n):
    if n < 1000:
        return f"{n} B"
    if n < 1_000_000:
        return f"{n / 1000:.1f} KB"
    return f"{n / 1_000_000:.1f} MB"


class Transfer:
    def __init__(self, host, path):
        self.path = path
        self.command = ssh(host) + ["python3 -c " + shlex.quote((HERE / "remote_file.py").read_text())]

    def stat(self):
        request = json.dumps({"path": self.path, "op": "stat"}).encode()
        result = subprocess.run(self.command, input=request, capture_output=True, timeout=25)
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace").strip() or "SSH 先を確認できません")
        return json.loads(result.stdout)

    def download(self, meta, dest, progress):
        request = json.dumps({"path": self.path, "op": "get", "version": meta["version"]}).encode()
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors) as proc:
            try:
                proc.stdin.write(request)
                proc.stdin.close()
                received, last = 0, 0.0
                with open(dest, "xb") as out:
                    while True:
                        data = proc.stdout.read(256 * 1024)
                        if not data:
                            break
                        out.write(data)
                        received += len(data)
                        now = time.monotonic()
                        if now - last >= 0.25 or received == meta["size"]:
                            progress(f"受信中  {amount(received)} / {amount(meta['size'])}")
                            last = now
                if proc.wait():
                    errors.seek(0)
                    raise RuntimeError(errors.read(3000).decode(errors="replace") or "転送が中断されました")
            finally:
                if proc.poll() is None:
                    proc.kill()

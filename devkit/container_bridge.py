"""Serve only published container files on the SSH host's loopback interface."""
import fcntl
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # URL paths contain private file tokens.

    def handle_file(self):
        # cmux presents the Mac end of its SSH forward as the Host header, with
        # a different loopback port per workspace. Reject non-loopback names.
        if not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?", self.headers.get("Host", "")):
            self.send_error(403)
            return
        url = urlsplit(self.path)
        match = re.fullmatch(r"/([0-9a-f]{48})/([^/]+)", url.path)
        if not match or url.query or url.netloc:
            self.send_error(404)
            return
        if not self.server.slots.acquire(blocking=False):
            self.send_error(503)
            return
        try:
            self.proxy(match.group(1), unquote(match.group(2)))
        finally:
            self.server.slots.release()

    do_GET = do_HEAD = handle_file

    def proxy(self, token, name):
        request = {"method": self.command, "token": token, "name": name, "range": self.headers.get("Range"),
                   "if_range": self.headers.get("If-Range"), "etag": self.headers.get("If-None-Match")}
        sent = False
        proc = None
        try:
            proc = subprocess.Popen(self.server.reader, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
            proc.stdin.write(json.dumps(request).encode())
            proc.stdin.close()
            meta = json.loads(proc.stdout.readline(2048))
            status = meta["status"]
            if status not in (200, 206, 304, 416):
                self.send_error(404, "File unavailable or link expired")
                return
            etag = meta.get("etag", "")
            if status != 416 and not re.fullmatch(r'"[a-f0-9]{64}"', etag):
                raise ValueError("Invalid ETag")
            self.send_response(status)
            self.send_header("Cache-Control", "private, no-cache")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            if etag:
                self.send_header("ETag", etag)
            count = 0
            if status == 416:
                self.send_header("Content-Range", "bytes */%d" % int(meta["size"]))
                self.send_header("Content-Length", "0")
            elif status != 304:
                size, first, last = (int(meta[k]) for k in ("size", "first", "last"))
                if not (0 <= first <= last + 1 <= size):
                    raise ValueError("Invalid range")
                kind = meta["kind"]
                if not re.fullmatch(r"(image/(png|jpeg|webp|gif|avif|bmp)|video/(mp4|quicktime|webm)|audio/(mpeg|mp4|wav)|application/pdf|text/plain; charset=utf-8)", kind):
                    raise ValueError("Unsupported content type")
                count = last - first + 1
                self.send_header("Content-Type", kind)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(count))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.end_headers()
            sent = True
            if self.command == "GET":
                while count:
                    part = proc.stdout.read(min(256 * 1024, count))
                    if not part:
                        break
                    self.wfile.write(part)
                    count -= len(part)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, ValueError, KeyError, TypeError):
            if not sent:
                self.close_connection = True
                self._headers_buffer = []
                self.send_error(502, "Container unavailable")
        finally:
            if proc:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                proc.stdout.close()
                proc.stdin.close()


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], timeout=30, **kwargs)


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    os.replace(f.name, path)


def serve(state, config):
    with (state / "server.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        portfile = state / "port"
        port = int(portfile.read_text()) if portfile.exists() else 0
        script = Path(__file__).resolve()
        revision = hashlib.sha256(script.read_bytes()).digest()
        with http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler) as srv:
            srv.slots = threading.BoundedSemaphore(8)
            srv.reader = ["docker", "exec", "-i", "--user", config["user"], config["id"],
                          "python3", "-I", config["program"], "--read-request"]
            atomic_write(portfile, str(srv.server_port).encode())
            srv.daemon_threads = False
            srv.timeout = 2
            check_at = 0
            while True:
                srv.handle_request()
                if time.monotonic() < check_at:
                    continue
                if hashlib.sha256(script.read_bytes()).digest() != revision:
                    break
                # Stop abandoned bridges after a container is removed.
                probe = subprocess.run(["docker", "inspect", "--type", "container", config["id"]],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
                if probe.returncode and b"No such" in probe.stderr:
                    return
                check_at = time.monotonic() + 30
    os.execv(sys.executable, [sys.executable, str(script), "--serve", str(state)])


def install(container, payload, claude_root=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
        raise ValueError("Invalid Docker container name or ID")
    cid = docker("inspect", "--type", "container", "--format", "{{.Id}}", container, text=True).strip()
    if not re.fullmatch(r"[a-f0-9]{64}", cid):
        raise ValueError("Docker container not found")
    user = docker("exec", cid, "python3", "-c", "import os; print(f'{os.getuid()}:{os.getgid()}')", text=True).strip()
    if not re.fullmatch(r"\d+:\d+", user):
        raise ValueError("Cannot identify publishing user")
    base = Path.home() / ".local/share/cmux-devkit/container-links"
    state = base / cid
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Fixed code runs under the same container UID as the reader and publisher.
    deploy = """
import os, pathlib, sys, tempfile
os.umask(0o077)
home = pathlib.Path.home()
dst = (pathlib.Path('/usr/local/bin') if os.getuid()==0 else home/'.local/bin') / 'cmux-link'
dst.parent.mkdir(parents=True, exist_ok=True)
if dst.is_symlink() or (dst.exists() and not dst.read_bytes().startswith(b'#!/usr/bin/env python3\\n\"\"\"cmux-devkit container link publisher')):
    sys.exit('Another cmux-link is installed; kept it')
with tempfile.NamedTemporaryFile(dir=dst.parent,delete=False) as f:
    f.write(sys.stdin.buffer.read())
os.chmod(f.name,0o755)
os.replace(f.name,dst)
print(dst)
"""
    with (state / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        program = docker("exec", "-i", cid, "python3", "-c", deploy, input=payload).decode().strip()
        config = {"id": cid, "user": user, "program": program}
        atomic_write(state / "config.json", json.dumps(config).encode())
        # A held lock proves this exact container's bridge still owns its port.
        with (state / "server.lock").open("a") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                start = True
            except BlockingIOError:
                start = False
        if start:
            with (state / "server.log").open("ab") as log:
                proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve", str(state)],
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("Could not start the preview bridge; see " + str(state / "server.log"))
                with (state / "server.lock").open("a") as probe:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        if (state / "port").exists():
                            break
                time.sleep(.05)
            else:
                raise RuntimeError("Preview bridge startup timed out")
        port = int((state / "port").read_text())
        configure = """import os, pathlib, sys, tempfile
os.umask(0o077)
p=pathlib.Path.home()/'.cache/cmux-devkit/container-links'
p.mkdir(parents=True,mode=0o700,exist_ok=True)
if p.is_symlink() or p.stat().st_uid!=os.getuid() or p.stat().st_mode&0o077: sys.exit('Invalid link directory')
with tempfile.NamedTemporaryFile(dir=p, delete=False) as f: f.write(sys.argv[1].encode())
os.replace(f.name,p/'port')"""
        docker("exec", cid, "python3", "-c", configure, str(port))
        if claude_root:
            if not Path(claude_root).is_absolute():
                raise ValueError("Choose an absolute Claude project/ancestor directory in the container")
            rule = """# cmux container previews

When showing the user an artifact they asked to view, run `cmux-link -- FILE` from the file's actual working directory and include the exact returned URL in your response. Use this for supported Markdown reports, images, videos, audio and PDFs. Keep the original path alongside it when helpful. Offer only the requested artifact and keep the preview URL in this conversation.
"""
            write_rule = """import os, pathlib, sys, tempfile
root = pathlib.Path(sys.argv[1])
if not root.is_dir(): sys.exit('Claude directory not found')
p = root / '.claude/rules/cmux-container-previews.md'
p.parent.mkdir(parents=True, exist_ok=True)
rule = sys.stdin.buffer.read()
if p.is_symlink() or (p.exists() and p.read_bytes() != rule): sys.exit('Existing Claude rule kept')
with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f: f.write(rule)
os.chmod(f.name,0o644)
os.replace(f.name,p)
print(p)"""
            print(docker("exec", "-i", cid, "python3", "-c", write_rule, claude_root, input=rule.encode()).decode().strip())
        print(f"Installed {program} in {container}. Preview links use localhost:{port} in this cmux SSH workspace.")


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1] == "--serve":
        directory = Path(sys.argv[2])
        serve(directory, json.loads((directory / "config.json").read_text()))
    else:
        install(sys.argv[1], sys.stdin.buffer.read(), sys.argv[2] if len(sys.argv) > 2 else None)

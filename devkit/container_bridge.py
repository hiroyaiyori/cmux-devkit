"""Serve only published container files on the SSH host's loopback interface."""
import base64
import fcntl
import hashlib
import hmac
import http.server
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, unquote, urlsplit


def component(value):
    name = unquote(value, errors="strict")
    if not name or "/" in name or name in (".", "..") or not name.isprintable():
        raise ValueError("Invalid path component")
    return name


def parse_target(url):
    if url.netloc or len(url.path) > 8192:
        return None
    try:
        simple = re.fullmatch(r"/([0-9a-f]{48})/([^/]+)", url.path)
        if simple and not url.query:
            return {"token": simple[1], "name": component(simple[2])}
        path = url.path.rstrip("/").split("/")
        if (len(path) < 4 or path[:2] != ["", "d"] or not re.fullmatch(r"[0-9a-f]{48}", path[2])
                or (url.query and not re.fullmatch(r"page=[1-9][0-9]{0,7}", url.query))):
            return None
        parts = [component(x) for x in path[4:]]
        if any(x.startswith(".") for x in parts):
            return None
        return {"token": path[2], "name": component(path[3]), "parts": parts,
                "page": int(url.query[5:]) if url.query else 1, "trailing": url.path.endswith("/")}
    except (ValueError, UnicodeError):
        return None


def listing_page(req, meta):
    segments = [req["name"], *req["parts"]]
    prefix = "/d/" + req["token"]
    crumbs = []
    for segment in segments:
        prefix += "/" + quote(segment, safe="")
        crumbs.append(f'<a href="{prefix}/">{escape(segment)}</a>')
    rows = []
    for kind, name in meta["listing"]:
        if kind not in ("folder", "file", "other") or not name or name.startswith(".") or "/" in name:
            continue
        label = escape(name)
        if kind == "other":
            rows.append(f'<li class="other">{label}</li>')
        else:
            suffix = "/" if kind == "folder" else ""
            href = prefix + "/" + quote(name, safe="") + suffix
            rows.append(f'<li><a href="{href}">{label}{suffix}</a></li>')
    page = req["page"]
    pages = []
    if page > 1:
        pages.append(f'<a href="{prefix}/?page={page-1}">前の100件</a>')
    if page * 100 < int(meta["total"]):
        pages.append(f'<a href="{prefix}/?page={page+1}">次の100件</a>')
    css = """html{color-scheme:light dark;font:16px system-ui}body{max-width:60rem;margin:3rem auto;padding:0 1.5rem}
nav,footer{display:flex;gap:.6rem;flex-wrap:wrap}h1{font-size:1.5rem;overflow-wrap:anywhere}ul{padding:0;list-style:none}
li{border-bottom:1px solid color-mix(in srgb,currentColor 16%,transparent);padding:.48rem .1rem;overflow-wrap:anywhere}
a{color:LinkText;text-underline-offset:.18em}.other{opacity:.65}"""
    title = escape(segments[-1])
    html = (f'<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title><style>{css}</style><nav>{" / ".join(crumbs)}</nav><h1>{title}</h1>'
            + ("<ul>" + "".join(rows) + "</ul>" if rows else "<p>表示できる項目はありません。</p>")
            + "<footer>" + " ".join(pages) + "</footer></html>")
    return html.encode()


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
        if url.path.startswith("/open/v1/"):
            self.open_clicked_path(url)
            return
        req = parse_target(url)
        if req is None:
            self.send_error(404)
            return
        if not self.server.slots.acquire(blocking=False):
            self.send_error(503)
            return
        try:
            self.proxy(req)
        finally:
            self.server.slots.release()

    do_GET = do_HEAD = handle_file

    def open_clicked_path(self, url):
        match = re.fullmatch(r"/open/v1/([0-9a-f]{32})/([A-Za-z0-9_-]{1,32768})/([0-9a-f]{64})", url.path)
        if not match or url.query or url.netloc or self.command != "GET":
            self.send_error(404)
            return
        workspace, ticket, signature = match.groups()
        try:
            key = (self.server.click_keys / workspace).read_bytes()
        except FileNotFoundError:
            self.send_error(403, "Register this container workspace again")
            return
        paths = verify_click(key, ticket, signature)
        if paths is None:
            self.send_error(403, "Click expired or invalid; click the path again")
            return
        if not self.server.slots.acquire(blocking=False):
            self.send_error(503, "Preview bridge is busy")
            return
        try:
            result = subprocess.run(self.server.publisher, input=json.dumps(paths), capture_output=True,
                                    text=True, timeout=18)
            if result.returncode == 3:
                self.send_error(404, "No supported file or directory at the clicked container path")
                return
            if result.returncode:
                self.send_error(502, "Container unavailable")
                return
            target = urlsplit(result.stdout.strip())
            if (target.scheme != "http" or target.netloc != f"localhost:{self.server.server_port}"
                    or target.fragment or target.query or not parse_target(target._replace(netloc=""))):
                self.send_error(502, "Invalid container preview response")
                return
            # Relative redirect preserves cmux's proxied origin, including its local port.
            self.send_response(303)
            self.send_header("Location", target.path)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.send_error(502, "Container preview unavailable")
        finally:
            self.server.slots.release()


    def proxy(self, request):
        request.update(method=self.command, range=self.headers.get("Range"),
                       if_range=self.headers.get("If-Range"), etag=self.headers.get("If-None-Match"))
        sent = False
        proc = None
        try:
            proc = subprocess.Popen(self.server.reader, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
            proc.stdin.write(json.dumps(request).encode())
            proc.stdin.close()
            meta = json.loads(proc.stdout.readline(220_000))
            status = meta["status"]
            if status not in (200, 206, 304, 416):
                self.send_error(404, "File unavailable or link expired")
                return
            if "parts" in request and "listing" in meta:
                body = listing_page(request, meta)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
                self.end_headers()
                sent = True
                if self.command == "GET":
                    self.wfile.write(body)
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


def verify_click(key, ticket, signature):
    if len(key) != 32 or not hmac.compare_digest(hmac.new(key, ticket.encode("ascii"), "sha256").hexdigest(), signature):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4)))
        now = int(time.time())
        if not isinstance(data, dict) or not isinstance(data.get("expires"), int) or not now <= data["expires"] <= now + 300:
            return None
        paths = data.get("paths")
        if (isinstance(paths, list) and 1 <= len(paths) <= 12
                and all(isinstance(p, str) and p.startswith("/") and p.isprintable()
                        and len(p.encode()) <= 4096 for p in paths)):
            return paths
    except (ValueError, UnicodeError, TypeError):
        pass
    return None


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
            srv.publisher = [*srv.reader[:-1], "--publish-candidates"]
            srv.click_keys = state / "click-keys"
            atomic_write(portfile, str(srv.server_port).encode())
            atomic_write(state / "revision", revision.hex().encode())
            srv.daemon_threads = False
            srv.timeout = 2
            check_at = 0
            while True:
                srv.handle_request()
                if hashlib.sha256(script.read_bytes()).digest() != revision:
                    break
                if time.monotonic() < check_at:
                    continue
                # Stop abandoned bridges after a container is removed.
                probe = subprocess.run(["docker", "inspect", "--type", "container", "--format", "{{.Id}}", config["id"]],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
                if probe.returncode and b"No such" in probe.stderr:
                    return
                check_at = time.monotonic() + 120
    os.execv(sys.executable, [sys.executable, str(script), "--serve", str(state)])


def publish_on_click(request):
    cid = request["container"]
    if not re.fullmatch(r"[0-9a-f]{64}", cid) or not Path(request["root"]).is_absolute():
        raise ValueError("Invalid container binding")
    config = json.loads((Path.home() / ".local/share/cmux-devkit/container-links" / cid / "config.json").read_text())
    if config["id"] != cid:
        raise ValueError("The container registration has changed")
    # Keep terminal text in one argv entry. docker exec uses neither the host nor the guest shell.
    result = subprocess.run(["docker", "exec", "--user", config["user"], "--workdir", request["root"],
                             cid, "python3", "-I", config["program"], "--", request["path"]],
                            stdout=subprocess.PIPE, text=True, timeout=18)
    if result.returncode:
        raise SystemExit(result.returncode)
    print(result.stdout.strip())


def install(container, payload, claude_root=None, click_root=None, disable_claude_root=None, workspace=None):
    if workspace is not None and (not click_root or not re.fullmatch(r"[0-9a-f]{32}", workspace)):
        raise ValueError("Invalid workspace for native clicks")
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
        version = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        for _ in range(225):
            try:
                if (state / "revision").read_text() == version:
                    break
            except FileNotFoundError:
                pass
            time.sleep(.2)
        else:
            raise RuntimeError("Preview bridge has not finished reloading; run the installer again")
        port = int((state / "port").read_text())
        configure = """import os, pathlib, sys, tempfile
os.umask(0o077)
p=pathlib.Path.home()/'.cache/cmux-devkit/container-links'
p.mkdir(parents=True,mode=0o700,exist_ok=True)
if p.is_symlink() or p.stat().st_uid!=os.getuid() or p.stat().st_mode&0o077: sys.exit('Invalid link directory')
with tempfile.NamedTemporaryFile(dir=p, delete=False) as f: f.write(sys.argv[1].encode())
os.replace(f.name,p/'port')"""
        docker("exec", cid, "python3", "-c", configure, str(port))
        if click_root:
            if not Path(click_root).is_absolute():
                raise ValueError("Click root must be an absolute path inside the container")
            docker("exec", "--user", user, cid, "python3", "-c",
                   "import os,sys; sys.exit(0 if os.path.isdir(sys.argv[1]) else 'Click root does not exist')", click_root)
        if claude_root or disable_claude_root:
            claude_root = claude_root or disable_claude_root
            if not Path(claude_root).is_absolute():
                raise ValueError("Choose an absolute Claude project/ancestor directory in the container")
            rule = """# cmux container previews

When showing the user a file or directory they specifically asked to view, run `cmux-link -- PATH` from its actual working directory and include the exact returned URL in your response. Use this for supported Markdown reports, images, videos, audio and PDFs. Keep the original path alongside it when helpful. Only link a directory when the user asks to browse that directory. Offer only the requested artifact and keep the preview URL in this conversation.
"""
            write_rule = """import hashlib, os, pathlib, sys, tempfile
root = pathlib.Path(sys.argv[1])
if not root.is_dir(): sys.exit('Claude directory not found')
p = root / '.claude/rules/cmux-container-previews.md'
rule = sys.stdin.buffer.read()
if p.is_symlink(): sys.exit('Existing Claude rule kept')
if p.exists():
    current = p.read_bytes()
    if current != rule and hashlib.sha256(current).hexdigest() != '4ebc0daabde2d4beec37d11cab68355e1d6854c21345fbf13b15d6cec866a951':
        sys.exit('Existing Claude rule kept')
if sys.argv[2] == 'disable':
    if p.exists():
        backup = root / '.claude/cmux-container-previews.md.disabled'
        if backup.exists() or backup.is_symlink(): sys.exit('Backup exists; existing Claude rule kept')
        p.rename(backup)
        print('Disabled managed Claude rule:', p)
    sys.exit(0)
p.parent.mkdir(parents=True, exist_ok=True)
with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f: f.write(rule)
os.chmod(f.name,0o644)
os.replace(f.name,p)
print(p)"""
            print(docker("exec", "-i", cid, "python3", "-c", write_rule, claude_root,
                         "disable" if disable_claude_root else "install", input=rule.encode()).decode().strip())
        print(f"Installed {program} in {container}. Preview links use localhost:{port} in this cmux SSH workspace.")
        if click_root:
            details = {"container": cid, "port": port}
            if workspace:
                keydir = state / "click-keys"
                keydir.mkdir(mode=0o700, exist_ok=True)
                keyfile = keydir / workspace
                if not keyfile.exists():
                    atomic_write(keyfile, secrets.token_bytes(32))
                details["key"] = keyfile.read_bytes().hex()
            print(json.dumps(details))


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1] == "--serve":
        directory = Path(sys.argv[2])
        serve(directory, json.loads((directory / "config.json").read_text()))
    elif sys.argv[1] == "--click-publish":
        publish_on_click(json.load(sys.stdin))
    elif sys.argv[1] == "--install":
        install(payload=sys.stdin.buffer.read(), **json.loads(sys.argv[2]))
    else:
        install(sys.argv[1], sys.stdin.buffer.read(), sys.argv[2] if len(sys.argv) > 2 else None)

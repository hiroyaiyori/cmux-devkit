"""Start or reuse a loopback-only gg belonging to this workspace and worktree."""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


def healthy(url, root):
    if not re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}", url):
        return False
    try:
        with urllib.request.urlopen(url + "/api/status", timeout=1) as response:
            return json.load(response).get("root") == root
    except (OSError, ValueError):
        return False


def main():
    request = json.load(sys.stdin)
    cwd = os.path.expanduser(request["cwd"])
    root = subprocess.check_output(["git", "-C", cwd, "rev-parse", "--show-toplevel"], text=True).rstrip("\n")
    key = hashlib.sha256(json.dumps([request["workspace"], root]).encode()).hexdigest()
    state = Path.home() / ".cache/cmux-devkit/graphs" / key
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state / "lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = state / "url"
        url = saved.read_text() if saved.exists() else ""
        if not healthy(url, root):
            candidates = [Path.home() / ".local/share/cmux-devkit/gg/bin/gg",
                          Path.home() / ".local/share/gg-cmux/package/bin/gg"]
            exe = next((str(p) for p in candidates if os.access(p, os.X_OK)), None)
            if not exe:
                raise RuntimeError("Run ./setup SSH_HOST to install gg on this host")
            with open(state / "server.log", "w") as log:
                env = dict(os.environ, HOST="127.0.0.1")
                env.pop("GIT_GRAPH_REPOSITORIES_FILE", None)
                proc = subprocess.Popen([exe, "--no-open", root], cwd=root, env=env,
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            deadline = time.monotonic() + 15
            try:
                while time.monotonic() < deadline:
                    line = (state / "server.log").read_text(errors="replace")
                    candidates = re.findall(r" on (http://127\.0\.0\.1:\d+)\s", line)
                    if candidates and healthy(candidates[-1], root):
                        url = candidates[-1]
                        saved.write_text(url)
                        break
                    if proc.poll() is not None:
                        raise RuntimeError("gg startup failed: " + line[-500:])
                    time.sleep(.1)
                else:
                    raise RuntimeError("gg が 15 秒以内に起動しませんでした")
            except BaseException:
                if proc.poll() is None:
                    import signal
                    os.killpg(proc.pid, signal.SIGTERM)
                raise
        print(json.dumps({"url": url, "root": root}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))

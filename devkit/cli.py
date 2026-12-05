#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import posixpath
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from cache import Cache
from cmux_api import Cmux, Viewer
from transport import HERE, Transfer, ssh

STATE = Path(os.environ.get("CMUX_DEVKIT_STATE", Path.home() / "Library/Application Support/cmux-devkit"))
CACHE = Path(os.environ.get("CMUX_DEVKIT_CACHE", Path.home() / "Library/Caches/cmux-devkit"))


def report(message):
    print(message, flush=True)


def run(args):
    os.umask(0o077)
    api = Cmux()
    if args.command == "client":
        import uuid
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        from cache import locked
        with locked(STATE / "client.lock"):
            ident = STATE / "client"
            if not ident.exists():
                ident.write_text(uuid.uuid4().hex)
            print(uuid.UUID(ident.read_text().strip()).hex)
        return
    if args.command == "allow":
        ssh(args.host)  # validates the alias before saving
        hosts = STATE / "hosts"
        hosts.mkdir(parents=True, exist_ok=True)
        (hosts / hashlib.sha256(args.host.encode()).hexdigest()).write_text(args.host)
        return
    cache = Cache(CACHE)
    try:
        if args.command == "clean":
            used = cache.clean(api.tabs)
            if not args.quiet:
                report(f"キャッシュ {used/1e9:.2f} GB")
            return
        ws, host, cwd = api.context(args.workspace)
        approved = STATE / "hosts" / hashlib.sha256(host.encode()).hexdigest()
        if not approved.is_file() or approved.read_text() != host:
            raise RuntimeError("この SSH 接続先を先に ./setup 接続名 で登録してください")
        if args.command == "context":
            print(json.dumps({"workspace": ws["id"], "host": host, "cwd": cwd}))
            return
        target = args.path or (cwd if args.command == "graph" else None)
        if not target:
            raise ValueError("対象の SSH パスを指定してください")
        if not target.startswith(("/", "~/")) and target != "~":
            if not cwd or not cwd.startswith("/"):
                raise ValueError("作業ディレクトリが取得できません。絶対パスを指定してください")
            target = posixpath.join(cwd, target)
        if args.command == "preview":
            allowed = {".mp4", ".mov", ".m4v", ".webm", ".mp3", ".m4a", ".wav", ".ogg",
                       ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".avif", ".tif", ".tiff", ".bmp", ".pdf"}
            if Path(target).suffix.lower() not in allowed:
                raise ValueError("画像・動画・音声・PDF のパスを指定してください")
            cache.preview([host, target], Transfer(host, target), Viewer(api, ws["id"]), report, args.refresh)
            cache.clean(api.tabs)
            return
        report("Git Graph を確認中…")
        cache.db.execute("""CREATE TABLE IF NOT EXISTS graph_surface(
            ws TEXT, tab TEXT, url TEXT, origin TEXT, PRIMARY KEY(ws,tab))""")
        focused = api.tree().get("active") or {}
        origin = focused.get("surface_id") if focused.get("workspace_id") == ws["id"] else None
        if origin and not args.path:
            old = cache.db.execute("SELECT origin FROM graph_surface WHERE ws=? AND tab=?",
                                   (ws["id"], origin)).fetchone()
            if old and old[0] in (api.tabs() or set()):
                api.call("focus-panel", "--workspace", ws["id"], "--panel", old[0], raw=True)
                report("元のターミナルを表示")
                return
        result = subprocess.run(ssh(host) + ["python3 -c " + shlex.quote((HERE / "remote_graph.py").read_text())],
                                input=json.dumps({"workspace": ws["id"], "cwd": target}), text=True,
                                capture_output=True, timeout=35)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Git Graph を起動できません")
        url = json.loads(result.stdout)["url"]
        with cache.global_lock():
            ws, _, _ = api.context(ws["id"])
            remembered = {r[0] for r in cache.db.execute("SELECT tab FROM graph_surface WHERE ws=? AND url=?",
                                                         (ws["id"], url))}
            for pane in ws["panes"]:
                for surface in pane["surfaces"]:
                    shown = (surface.get("url") or "").split("#")[0].split("?")[0].rstrip("/")
                    location, expected = urlsplit(shown), urlsplit(url)
                    same_server = (location.scheme == "http" and location.hostname in ("localhost", "127.0.0.1")
                                   and location.port == expected.port)
                    if surface["type"] == "browser" and (same_server or (not shown and surface["id"] in remembered)):
                        api.call("focus-panel", "--workspace", ws["id"], "--panel", surface["id"], raw=True)
                        if origin and origin != surface["id"]:
                            with cache.db:
                                cache.db.execute("INSERT OR REPLACE INTO graph_surface VALUES (?,?,?,?)",
                                                 (ws["id"], surface["id"], url, origin))
                        report("Git Graph を表示")
                        return
            created = api.call("new-surface", "--type", "browser", "--workspace", ws["id"], "--url", url, "--focus", "true")
            if created.get("surface_id"):
                with cache.db:
                    cache.db.execute("INSERT OR REPLACE INTO graph_surface VALUES (?,?,?,?)",
                                     (ws["id"], created["surface_id"], url, origin))
        report("Git Graph を表示")
    finally:
        cache.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", help="cmux workspace UUID (default: active remote workspace)")
    subs = parser.add_subparsers(dest="command", required=True)
    preview = subs.add_parser("preview")
    preview.add_argument("path")
    preview.add_argument("--refresh", action="store_true")
    graph = subs.add_parser("graph")
    graph.add_argument("path", nargs="?")
    subs.add_parser("context")
    subs.add_parser("client")
    subs.add_parser("clean").add_argument("--quiet", action="store_true")
    subs.add_parser("allow").add_argument("host")
    try:
        run(parser.parse_args())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()

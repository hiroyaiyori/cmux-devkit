"""One idle SSH channel per enrolled host; remote mailboxes can request only two actions."""
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid

from cli import STATE
from cmux_api import Cmux
from transport import ssh


def workspace_for(api, host, request):
    tree = api.tree()
    current = tree.get("active") or {}
    choices = []
    hints = {request.get(k) for k in ("workspace", "tui_workspace")} - {None, ""}
    for window in tree["windows"]:
        for ws in api.call("list-workspaces", "--window", window["id"])["workspaces"]:
            remote = ws.get("remote") or {}
            if not remote.get("enabled") or remote.get("destination") != host:
                continue
            if ws["id"] in hints or remote.get("remote_workspace_id") in hints:
                return ws
            choices.append(ws)
    for ws in choices:
        if ws["id"] == current.get("workspace_id"):
            return ws
    return choices[0] if len(choices) == 1 else None


def watch(host, client, messages, stop):
    delay = 1
    while not stop.is_set():
        proc = None
        try:
            proc = subprocess.Popen(ssh(host) + [
                'exec "$HOME/.local/share/cmux-devkit/action" --client ' + client + ' listen'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            messages.put(("process", proc))
            for line in proc.stdout:
                request = json.loads(line)
                if request.get("ready"):
                    delay = 1
                elif request.get("action") in ("preview", "graph"):
                    messages.put(("request", (host, request)))
        except (OSError, ValueError):
            pass
        finally:
            if proc is not None:
                proc.stdin.close()
                proc.stdout.close()
                if proc.poll() is None:
                    proc.terminate()
                proc.wait()
                messages.put(("finished", proc))
        stop.wait(delay)
        delay = min(60, delay * 2)


def main():
    owner = os.getppid()
    client = uuid.UUID((STATE / "client").read_text().strip()).hex
    api = Cmux()
    messages, stop = queue.Queue(), threading.Event()
    hosts, children = set(), set()
    next_scan = 0
    try:
        while os.getppid() == owner:
            if time.monotonic() >= next_scan:
                for entry in (STATE / "hosts").glob("*"):
                    host = entry.read_text().strip()
                    if hashlib.sha256(host.encode()).hexdigest() == entry.name and host not in hosts:
                        hosts.add(host)
                        threading.Thread(target=watch, args=(host, client, messages, stop), daemon=True).start()
                next_scan = time.monotonic() + 15
            try:
                kind, item = messages.get(timeout=1)
            except queue.Empty:
                continue
            if kind == "process":
                children.add(item)
            elif kind == "finished":
                children.discard(item)
            else:
                host, request = item
                try:
                    ws = workspace_for(api, host, request)
                    if not ws:
                        raise RuntimeError("対象の SSH ワークスペースを選んでください")
                    result = {"action": request["action"], "workspace": ws["id"]}
                    if request.get("path"):
                        result["path"] = request["path"]
                    elif ws.get("current_directory"):
                        result["cwd"] = ws["current_directory"]
                    print(json.dumps(result), flush=True)
                except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
                    print(json.dumps({"error": str(exc)}), flush=True)
    finally:
        stop.set()
        for proc in children:
            if proc.poll() is None:
                proc.terminate()


if __name__ == "__main__":
    main()

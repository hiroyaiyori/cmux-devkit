import json
import os
import shutil
import subprocess
from pathlib import Path


class Cmux:
    def __init__(self):
        self.binary = os.environ.get("CMUX_DEVKIT_CLI") or shutil.which("cmux")
        if not self.binary:
            for base in [Path("/Applications"), Path.home() / "Applications"]:
                cli = base / "cmux.app/Contents/Resources/bin/cmux"
                if cli.exists():
                    self.binary = str(cli)
                    break

    def call(self, *args, raw=False, plain=False):
        if not self.binary:
            raise RuntimeError("cmux CLI が見つかりません")
        flags = [] if plain else ["--json", "--id-format", "uuids"]
        proc = subprocess.run([self.binary, *flags, *args],
                              capture_output=True, text=True, timeout=12, env=dict(os.environ, CMUX_QUIET="1"))
        if proc.returncode:
            raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "cmux CLI failed")
        if plain:
            return proc.stdout
        return proc.stdout.strip() if raw else json.loads(proc.stdout)

    def tree(self):
        tree = self.call("tree", "--all")
        if not isinstance(tree.get("windows"), list):
            raise RuntimeError("cmux タブ一覧を確認できません")
        return tree

    def tabs(self):
        try:
            return {s["id"] for w in self.tree()["windows"] for ws in w["workspaces"]
                    for p in ws["panes"] for s in p["surfaces"]}
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired):
            return None

    def workspace_for_host(self, host):
        # Pin both discovery and creation to the caller's window.
        initial = self.call("list-workspaces")
        window = initial["window_id"]

        def matches(result):
            return [ws["id"] for ws in result["workspaces"]
                    if (ws.get("remote") or {}).get("enabled") and ws["remote"].get("destination") == host]

        ids = matches(initial)
        if not ids:
            self.call("ssh", host, "--window", window, "--no-focus", plain=True)
            ids = matches(self.call("list-workspaces", "--window", window))
        if len(ids) != 1:
            raise RuntimeError("対象を特定できません。list-workspaces で確認し、--workspace で UUID を指定してください")
        return ids[0]

    def context(self, requested=None):
        tree = self.tree()
        wanted = requested or tree["active"]["workspace_id"]
        for window in tree["windows"]:
            for ws in window["workspaces"]:
                if ws["id"] != wanted:
                    continue
                workspaces = self.call("list-workspaces", "--window", window["id"])["workspaces"]
                facts = next(w for w in workspaces if w["id"] == wanted)
                remote = facts.get("remote") or {}
                if not remote.get("enabled") or not remote.get("destination"):
                    raise RuntimeError("対象の cmux SSH ワークスペースで実行してください")
                if remote.get("port") not in (None, 22) or remote.get("has_identity_file"):
                    raise RuntimeError("ポート・鍵を ~/.ssh/config の接続名に設定し、cmux ssh 接続名で開いてください")
                return ws, remote["destination"], facts.get("current_directory")
        raise RuntimeError("対象ワークスペースが閉じています")


class Viewer:
    def __init__(self, api, workspace):
        self.api, self.workspace = api, workspace

    def open(self, path, pins):
        if pins:
            ws, _, _ = self.api.context(self.workspace)
            for pane in ws["panes"]:
                for surface in pane["surfaces"]:
                    if surface["id"] in pins:
                        self.api.call("focus-panel", "--panel", surface["id"], "--workspace", self.workspace, raw=True)
                        return surface["id"]
        # A menu-bar/Services process has no caller pane. Always choose a pane
        # inside the requested workspace, including when another window is key.
        ws, _, _ = self.api.context(self.workspace)
        panes = ws["panes"]
        pane = next((p for p in panes if p.get("focused")), None) or next(iter(panes), None)
        if pane is None:
            raise RuntimeError("表示先のペインが見つかりません")
        result = self.api.call("open", str(path), "--workspace", self.workspace,
                               "--pane", pane["id"], "--focus", "true")
        return result["opened"][0]["payload"]["surface_id"]

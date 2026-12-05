"""Insert our two actions into JSONC while leaving existing settings and comments intact."""
import fcntl
import json
import os
import re
import sys
import tempfile
from pathlib import Path

TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/|\s+|[{}\[\],:]|[^\s{}\[\],:/"]+|.', re.S)


def tokens(text):
    return [m for m in TOKEN.finditer(text) if not (m[0].isspace() or m[0].startswith(("//", "/*")))]


def parse(items):
    return json.loads(" ".join(t[0] for i, t in enumerate(items)
                               if not (t[0] == "," and i+1 < len(items) and items[i+1][0] in ("}", "]"))))


def insert_actions(text, client="0"*32):
    ts = tokens(text)
    config = parse(ts)
    if not isinstance(config, dict):
        raise ValueError("cmux.json must contain an object")
    actions = config.get("actions", {})
    if not isinstance(actions, dict):
        raise ValueError("cmux.json actions must contain an object")
    new = {}
    for key, title in (("preview", "キャッシュでプレビュー"), ("graph", "Git Graph")):
        name = "cmux-devkit." + key
        if name in actions:
            continue
        # Run in a separate, short-lived terminal even if the source runs an agent.
        command = ('"$HOME/.local/share/cmux-devkit/action" --client ' + client + ' --palette ' + key
                   + ' && exit')
        new[name] = {"type": "command", "title": title, "target": "newTabInCurrentPane", "command": command}
    if not new:
        return text
    if "actions" not in config:
        opening, members = ts[0], {"actions": new}
        nonempty = bool(config)
    else:
        level = 0
        for i, t in enumerate(ts):
            if (level == 1 and t[0].startswith('"') and json.loads(t[0]) == "actions"
                    and ts[i+1][0] == ":"):
                opening = ts[i+2]
                break
            level += int(t[0] in ("{", "[")) - int(t[0] in ("}", "]"))
        members, nonempty = new, bool(actions)
    content = json.dumps(members, ensure_ascii=False, indent=2)[1:-1]
    out = text[:opening.end()] + content.rstrip() + ("," if nonempty else "") + "\n" + text[opening.end():]
    final = parse(tokens(out))
    assert final == dict(config, actions=dict(actions, **new))
    return out


def main(path, client):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path = path.resolve(strict=True)
    with open(str(path) + ".cmux-write.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = path.read_text() if path.exists() else "{}\n"
        # Migrate exactly the signal commands from the initial local build.
        for key in ("graph", "preview"):
            obsolete = 'cmux set-status cmux-devkit-' + key + ' request && cmux clear-status cmux-devkit-' + key + '; exit'
            replacement = '"$HOME/.local/share/cmux-devkit/action" --client ' + client + ' --palette ' + key + ' && exit'
            old_config = parse(tokens(old))
            if old_config.get("actions", {}).get("cmux-devkit." + key, {}).get("command") == obsolete:
                old = old.replace(json.dumps(obsolete), json.dumps(replacement), 1)
        result = insert_actions(old, client)
        if path.exists() and result == path.read_text():
            return
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            tmp.write(result)
        os.chmod(tmp.name, path.stat().st_mode & 0o777 if path.exists() else 0o600)
        os.replace(tmp.name, path)


if __name__ == "__main__":
    main(Path(sys.argv[1]), __import__("uuid").UUID(sys.argv[2]).hex)

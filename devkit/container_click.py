"""Open terminal paths in the container bound to their source workspace."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid
from urllib.parse import urlsplit

from transport import ssh


def binding_file(state, workspace):
    return state / 'container-clicks' / (uuid.UUID(workspace).hex + '.json')


def bind(state, workspace, host, container, root, port, key=None):
    path = binding_file(state, workspace)
    binding = dict(host=host, container=container, root=root, port=port)
    if key is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("Invalid preview signing key")
        binding["key"] = key
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as tmp:
        json.dump(binding, tmp)
    os.replace(tmp.name, path)


def open_selection(api, state, report):
    active = api.tree().get('active') or {}
    if active.get('surface_type') != 'terminal':
        return
    ws, surface = active['workspace_id'], active['surface_id']
    path = binding_file(state, ws)
    if not path.is_file():
        return
    selected = api.call('read-selection', '--workspace', ws, '--surface', surface)
    if (selected.get('kind') != 'terminal' or not selected.get('has_selection')
            or selected.get('workspace_id') != ws or selected.get('surface_id') != surface):
        return
    text = selected['text'].strip()
    if not valid_path_text(text):
        return
    publish_and_open(api, json.loads(path.read_text()), ws, surface, text, report)


def valid_path_text(text):
    return bool(text and text.isprintable() and '://' not in text and len(os.fsencode(text)) <= 4096)


# Keep quoted filenames together. Box-drawing characters separate adjacent TUI panes.
WORDS = re.compile(r"""(?:"([^"\n]+)"|'([^'\n]+)'|\x60([^\x60\n]+)\x60|((?:\\ |[^\s"'()\[\]<>\x60│┃┆┊|])+))""")
BARE_FILE = re.compile(r'.+\.(?:md|markdown|txt|log|png|jpe?g|webp|gif|avif|bmp|mp4|mov|m4v|webm|mp3|m4a|wav|pdf)$', re.I)


def path_spans(line):
    for match in WORDS.finditer(line):
        word = match.group(match.lastindex)
        start = match.start(match.lastindex)
        if match.lastindex == 4:
            prefix = re.match(r'^[A-Za-z_]\w*=', word)
            if prefix:
                start += prefix.end()
                word = word[prefix.end():]
            word = re.sub(r'(?::\d+){1,2}$', '', word.rstrip('.,;:。、'))
        end = start + len(word)
        if match.lastindex == 4:
            word = word.replace('\\ ', ' ')
        if (valid_path_text(word) and not word.startswith(('//', '--'))
                and (('/' in word and word != '/') or BARE_FILE.fullmatch(word))):
            yield start, end, word


def visible_paths(screen):
    return list(dict.fromkeys(path for line in reversed(screen.splitlines()) for _, _, path in path_spans(line)))


def path_menu(api, state, click_window=None):
    active = api.tree().get('active') or {}
    if click_window and (active.get('window_id', '').lower() != click_window.lower()
                         or active.get('surface_type') != 'terminal'):
        return None
    if active.get('surface_type') != 'terminal':
        raise ValueError('herdr を表示している cmux ターミナルを選んでください')
    ws, surface = active['workspace_id'], active['surface_id']
    binding = binding_file(state, ws)
    if not binding.is_file():
        if click_window:
            return None
        raise ValueError('コンテナを登録した cmux ワークスペースを選んでください')
    binding_bytes = binding.read_bytes()
    screen = api.call('read-screen', '--workspace', ws, '--surface', surface, plain=True)
    result = dict(workspace=ws, surface=surface, binding=hashlib.sha256(binding_bytes).hexdigest(),
                  paths=visible_paths(screen))
    if click_window:
        result['screen'] = screen
    return result


def open_picked(api, state, ws, surface, binding, text, report):
    active = api.tree().get('active') or {}
    if (active.get('workspace_id'), active.get('surface_id'), active.get('surface_type')) != (ws, surface, 'terminal'):
        raise ValueError('表示元のターミナルが切り替わりました。パスを選び直してください')
    data = binding_file(state, ws).read_bytes()
    if hashlib.sha256(data).hexdigest() != binding:
        raise ValueError('登録先のコンテナが変わりました。パスを選び直してください')
    if not valid_path_text(text):
        raise ValueError('コンテナ内のパスを1件指定してください')
    publish_and_open(api, json.loads(data), ws, surface, text, report)


def publish_and_open(api, config, ws, surface, text, report):
    _, host, _ = api.context(ws)
    if host != config['host']:
        raise ValueError('ワークスペースの SSH 接続先が登録時から変わりました')
    report('コンテナ内のパスを確認中…')
    request = dict(container=config['container'], root=config['root'], path=text)
    result = subprocess.run(ssh(host) + ['exec python3 "$HOME/.local/share/cmux-devkit/container-links/bridge.py" --click-publish'],
                            input=json.dumps(request), capture_output=True, text=True, timeout=25)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'コンテナ内でパスを開けませんでした')
    url = result.stdout.strip()
    parts = urlsplit(url)
    if (not url.isascii() or not url.isprintable() or parts.scheme != 'http'
            or parts.netloc != f"localhost:{config['port']}" or parts.query or parts.fragment
            or not re.fullmatch(r'/(?:[a-f0-9]{48}/[^/]+|d/[a-f0-9]{48}/[^/]+/)', parts.path)):
        raise ValueError('登録したコンテナのプレビュー URL を取得できませんでした')
    active = api.tree()['active']
    if active.get('workspace_id') != ws or active.get('surface_id') != surface:
        report('表示先のターミナルが切り替わりました')
        return
    api.call('new-surface', '--type', 'browser', '--workspace', ws, '--pane', active['pane_id'], '--url', url, '--focus', 'true')
    report('コンテナのプレビューを開きました')

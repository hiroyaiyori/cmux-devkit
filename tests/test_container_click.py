import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'devkit'))
import container_bridge
from cmux_api import Cmux
from container_click import bind, open_picked, open_selection, path_menu, visible_paths

WS = 'cd13505b-ab9b-4653-ab69-4e396107bc67'
CID = 'a' * 64


class ConnectWorkspace(unittest.TestCase):
    def test_reuse_create_or_report_ambiguity(self):
        api = Cmux()
        remote = {"id": WS, "remote": {"enabled": True, "destination": "dev"}}
        existing = {"window_id": "win", "workspaces": [remote]}
        with patch.object(api, "call", return_value=existing) as run:
            self.assertEqual(api.workspace_for_host("dev"), WS)
            run.assert_called_once_with("list-workspaces")
        with patch.object(api, "call", side_effect=[{"window_id": "win", "workspaces": []}, "", existing]) as run:
            self.assertEqual(api.workspace_for_host("dev"), WS)
            run.assert_any_call("ssh", "dev", "--window", "win", "--no-focus", plain=True)
        with patch.object(api, "call", return_value=dict(existing, workspaces=[remote, dict(remote, id="another")])) as run:
            with self.assertRaisesRegex(RuntimeError, "--workspace"):
                api.workspace_for_host("dev")
            run.assert_called_once()


class ClickPreview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / 'project'
        self.root.mkdir()
        self.video = self.root / 'sample 日本.mp4'
        self.video.write_bytes(b'01234567')
        self.api = Mock()
        self.selected = dict(kind='terminal', has_selection=True, workspace_id=WS, surface_id='terminal', text=self.video.name)
        self.api.call.return_value = self.selected
        self.api.context.return_value = ({}, 'host', None)
        self.api.tree.return_value = {'active': dict(workspace_id=WS, surface_id='terminal', pane_id='pane',
                                                     surface_type='terminal')}
        self.state = self.home / 'mac'
        bind(self.state, WS, 'host', CID, str(self.root), 4500)
        registry = self.home / '.local/share/cmux-devkit/container-links' / CID
        registry.mkdir(parents=True)
        self.publisher = str(ROOT / 'scripts/cmux-link')
        (registry / 'config.json').write_text(json.dumps(dict(id=CID, user='42:42', program=self.publisher)))
        links = self.home / '.cache/cmux-devkit/container-links'
        links.mkdir(mode=0o700, parents=True)
        (links / 'port').write_text('4500')

    def dispatch(self, args, **kwargs):
        if args[0] == 'ssh':
            self.assertEqual(args[-1], 'exec python3 "$HOME/.local/share/cmux-devkit/container-links/bridge.py" --click-publish')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                container_bridge.publish_on_click(json.loads(kwargs['input']))
            return subprocess.CompletedProcess(args, 0, out.getvalue(), '')
        self.assertEqual(args[:10], ['docker', 'exec', '--user', '42:42', '--workdir', str(self.root), CID, 'python3', '-I', self.publisher])
        self.assertEqual(args[10:], ['--', self.selected['text']])
        return self.real_run([sys.executable, *args[8:]], cwd=self.root, **kwargs)

    def test_open_actual_file_and_directory_from_selection(self):
        self.real_run = subprocess.run
        with patch.dict(os.environ, HOME=str(self.home)), patch('subprocess.run', side_effect=self.dispatch):
            for path, is_dir in [(self.video.name, False), (str(self.video), False), ('./', True)]:
                self.selected['text'] = path
                open_selection(self.api, self.state, lambda _: None)
                call = self.api.call.call_args.args
                self.assertEqual(call[:7], ('new-surface', '--type', 'browser', '--workspace', WS, '--pane', 'pane'))
                url = call[8]
                self.assertTrue(url.startswith('http://localhost:4500/'))
                self.assertEqual('/d/' in url, is_dir)
                self.assertTrue(url.endswith('/') if is_dir else url.endswith('.mp4'))

    def test_unbound_selection_and_host_mismatch(self):
        with patch('subprocess.run') as run:
            open_selection(self.api, self.home / 'empty', lambda _: None)
            self.api.context.return_value = ({}, 'different-host', None)
            with self.assertRaises(ValueError):
                open_selection(self.api, self.state, lambda _: None)
            run.assert_not_called()

    def test_paths_in_agent_output(self):
        md = 'tmp/investigate/261203-marks-review/AB_RESULT.md'
        video = '/usr/src/app/nolang-backend/static/video_generate/generated_video_component-1101871-894fcd6f-cded-4a70-be4c-a79cb4115efd/full_vid.mp4'
        screen = f'│ ⎿  {video} │\n • [{md}]({md}:12)\n log="./結果 動画.mp4"\n out=./output/  https://localhost:4500/private.mp4'
        self.assertEqual(set(visible_paths(screen)), {md, video, './結果 動画.mp4', './output/'})

    def test_pick_from_viewport_without_selection(self):
        self.real_run = subprocess.run
        self.api.call.return_value = f'⎿  "{self.video.name}"\n./'
        snapshot = path_menu(self.api, self.state)
        self.api.call.assert_called_once_with('read-screen', '--workspace', WS, '--surface', 'terminal', plain=True)
        self.assertEqual(set(snapshot['paths']), {self.video.name, './'})
        with patch.dict(os.environ, HOME=str(self.home)), patch('subprocess.run', side_effect=self.dispatch):
            for target in snapshot['paths']:
                self.selected['text'] = target
                open_picked(self.api, self.state, WS, 'terminal', snapshot['binding'], target, lambda _: None)
                args = self.api.call.call_args.args
                self.assertEqual(args[:7], ('new-surface', '--type', 'browser', '--workspace', WS, '--pane', 'pane'))
                self.assertEqual('/d/' in args[8], target == './')

    def test_stale_picker_never_contacts_ssh(self):
        self.api.call.return_value = 'output/video.mp4'
        snap = path_menu(self.api, self.state)
        def pick():
            open_picked(self.api, self.state, WS, 'terminal', snap['binding'], snap['paths'][0], lambda _: None)
        with patch('subprocess.run') as ssh:
            bind(self.state, WS, 'other', CID, str(self.root), 4500)
            with self.assertRaisesRegex(ValueError, '登録先'):
                pick()
            self.api.tree.return_value['active']['surface_id'] = 'other'
            with self.assertRaisesRegex(ValueError, '表示元'):
                pick()
            ssh.assert_not_called()

    def test_unbound_window_or_browser_cannot_capture_click(self):
        window = '17B2832A-1D04-4B9D-A398-796639221021'
        active = self.api.tree.return_value['active']
        active['window_id'] = window
        self.assertIsNone(path_menu(self.api, self.home / 'empty', window))
        self.assertIsNone(path_menu(self.api, self.state, 'different'))
        active['surface_type'] = 'browser'
        self.assertIsNone(path_menu(self.api, self.state, window))
        self.api.call.assert_not_called()

    def test_browser_url_and_focus_checks(self):
        with patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, 'http://example.com/video.mp4', '')
            with self.assertRaises(ValueError):
                open_selection(self.api, self.state, lambda _: None)
            run.return_value.stdout = 'http://localhost:4500/' + 'a' * 48 + '/video.mp4'
            before = self.api.tree.return_value
            self.api.tree.side_effect = [before, {'active': dict(before['active'], surface_id='other')}]
            open_selection(self.api, self.state, lambda _: None)
            self.assertTrue(all(call.args[0] == 'read-selection' for call in self.api.call.call_args_list))

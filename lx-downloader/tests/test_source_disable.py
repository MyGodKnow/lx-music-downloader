import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import lx_music_downloader as eng


@unittest.skipUnless(shutil.which('node'), '需要本地 Node.js')
class SourceDisableBridgeTests(unittest.TestCase):
    def setUp(self):
        self.node = shutil.which('node')
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sources = self.work / 'managed'
        self.sources.mkdir()
        self.state = self.work / 'source-state' / 'disabled.json'
        self.state.parent.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.work)
        self.addCleanup(setattr, eng, 'USER_SOURCES_DIR', eng.USER_SOURCES_DIR)
        eng.USER_SOURCES_DIR = str(self.sources)
        self.names = ['third.js', 'first.js', 'second.js']
        for name in self.names:
            (self.sources / name).write_text("lx.on('request', () => null);", encoding='utf-8')
        (self.sources / '.order.json').write_text(json.dumps(self.names), encoding='utf-8')

    def save(self, names):
        data = {'version': 1, 'directory': str(self.sources), 'disabled': {
            name: hashlib.sha256((self.sources / name).read_bytes()).hexdigest() for name in names
        }}
        self.state.write_text(json.dumps(data), encoding='utf-8')
        return data

    def loaded(self, directory=None, single=None):
        server = eng.UrlServer(self.node, api_file=single, api_dir=str(directory or self.sources))
        try:
            server.start()
            args = server.proc.args
            reply = server.request('scanSources', songs=[{}])
            return [item['src'] for item in reply['report'][0]['detail']], args
        finally:
            server.close()

    def direct(self, *extra):
        return subprocess.run([self.node, eng.URL_SERVER, '--api-dir', str(self.sources),
                               '--disabled-file', str(self.state), *extra],
                              cwd=self.work, input='', capture_output=True, encoding='utf-8',
                              timeout=15, env=eng.build_sandbox_env())

    def test_restart_restore_order_and_exact_read_permission(self):
        baseline, original = self.loaded()
        self.assertEqual(baseline, self.names)
        self.save(['first.js'])
        for _ in range(2):
            active, args = self.loaded()
            self.assertEqual(active, ['third.js', 'second.js'])
            self.assertEqual(args[args.index('--disabled-file') + 1], str(self.state))
            if '--permission' in original:
                self.assertIn('--permission', args)
                grants = lambda values: {arg for arg in values if arg.startswith('--allow-fs-')}
                self.assertEqual(grants(args) - grants(original), {f'--allow-fs-read={self.state}'})
        self.save([])
        self.assertEqual(self.loaded()[0], self.names)
        self.assertEqual(json.loads((self.sources / '.order.json').read_text(encoding='utf-8')), self.names)

    def test_full_disable_preflight_and_node_do_not_fall_back(self):
        self.save(self.names)
        self.assertRegex(eng.check_sources(None, str(self.sources)), '全部停用|均已停用')
        result = self.direct()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('恢复', result.stderr)
        self.assertNotIn('"ready":true', result.stdout)
        self.assertNotIn('请在 GUI「音源」页导入', result.stderr)
        self.assertIsNone(eng.check_sources(str(self.sources / 'first.js'), str(self.sources)))
        (self.sources / 'first.js').write_text("lx.on('request', () => 1);", encoding='utf-8')
        self.assertIsNone(eng.check_sources(None, str(self.sources)))
        self.assertEqual(self.loaded()[0], ['first.js'])

    def test_custom_directory_single_file_and_update_only_are_independent(self):
        self.save(self.names)
        other = self.work / 'other'
        shutil.copytree(self.sources, other)
        for directory, single, expected in [(other, None, self.names),
                                            (self.sources, str(self.sources / 'first.js'), ['first.js'])]:
            self.assertIsNone(eng.check_sources(single, str(directory)))
            actual, args = self.loaded(directory, single)
            self.assertEqual(actual, expected)
            self.assertNotIn('--disabled-file', args)
            self.assertNotIn(f'--allow-fs-read={self.state}', args)
        self.state.write_text('{', encoding='utf-8')
        self.assertEqual(self.direct('--update-only').returncode, 0)

    def test_disabled_top_level_code_never_runs_even_for_json_bundle(self):
        marker = 'SYNTHETIC_INIT_MARKER'
        script = f"throw new Error('{marker}');"
        (self.sources / 'first.js').write_text(script, encoding='utf-8')
        bundle = {'userApis': [{'name': 'fixture', 'script': script}]}
        (self.sources / 'bundle.json').write_text(json.dumps(bundle), encoding='utf-8')
        self.save(['first.js', 'bundle.json'])
        blocked = self.direct()
        self.assertEqual(blocked.returncode, 0)
        self.assertIn('"ready":true', blocked.stdout)
        self.assertNotIn(marker, blocked.stderr)
        self.save([])
        self.assertGreaterEqual(self.direct().stderr.count(marker), 2)

    def test_corrupt_state_and_wrong_binding_never_silently_enable(self):
        data = self.save(self.names)
        for invalid in ['{', json.dumps(dict(data, version=2)),
                        json.dumps(dict(data, directory=str(self.work / 'elsewhere'))),
                        json.dumps(dict(data, disabled={'../item.js': 'a' * 64})),
                        json.dumps(dict(data, disabled={'first.js': 'A' * 64}))]:
            with self.subTest(invalid=invalid[:12]):
                self.state.write_text(invalid, encoding='utf-8')
                self.assertIn('停用名单', eng.check_sources(None, str(self.sources)))
                result = self.direct()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('停用名单', result.stderr)
                self.assertNotIn('"ready":true', result.stdout)
        self.state.unlink()
        self.state.mkdir()
        with self.assertRaisesRegex(RuntimeError, '停用名单'):
            self.loaded()

    @unittest.skipUnless(os.name == 'nt', 'Windows 路径归一化')
    def test_directory_binding_accepts_windows_case_and_slashes(self):
        data = self.save(['first.js'])
        data['directory'] = str(self.sources).upper().replace('\\', '/')
        self.state.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(self.loaded()[0], ['third.js', 'second.js'])

    def test_metadata_only_is_empty_not_all_disabled(self):
        for name in self.names:
            (self.sources / name).unlink()
        self.save([])
        self.assertIn('为空', eng.check_sources(None, str(self.sources)))
